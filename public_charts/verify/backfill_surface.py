"""Station packs of past runs for the surface scores (12-26, user), as ``backfill`` does aloft.

A pack holds the 6-hourly leads to +168 h at the grid points the daily packs use (``grid.select_point``), with
6 h precipitation. ECMWF (0.1 deg open data), AIFS, GFS, CMC, UKMO: the meteogram's own readers on the
archives. KIM: the box API, 6 calls a lead and two for its terrain. ICON and AIGFS: Open-Meteo's archive of single
runs (``om_archive``) at those same points; ICON is averaged from the four native cells of our 0.125 deg remapping, with its terrain.
On 2026-12-18 that gave our own packs back within the rounding (12-26). AIGFS has no 2 m
humidity anywhere, so its dew point is the estimate of ``extended_sources.aigfs_carried_rh`` in its present form.

WeatherNext 3 is the guest without which the page ranks no surface day. Its packs go straight to the private bucket,
never to an artifact, and only the hours needed are downloaded.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import shutil
import time

import numpy as np

from .. import apihub_aux, policy, r2_keys, sources as base
from ..meteogram import collector, grid, weathernext
from ..meteogram.kim_api import KimApi, KimApiSource, SURFACE as KIM_SURFACE
from ..meteogram.sources import MODELS, MeteogramSource, dewpoint_from_relative_humidity, physical
from . import backfill, om_archive, scores

STEP = 6
LEADS = tuple(lead for lead in scores.SURFACE_LEADS if lead <= backfill.LAST_LEAD)
OPEN_METEO_SURFACE = ("temperature_2m", "pressure_msl", "wind_u_component_10m", "wind_v_component_10m", "precipitation")
OPEN_METEO_FIELDS = {"t2m": "temperature_2m", "td2m": "dew_point_2m", "u10": "wind_u_component_10m", "v10": "wind_v_component_10m", "mslp": "pressure_msl",
                     "precip": "precipitation"}
AIGFS_LEVELS = (1000, 925, 850)
# Open-Meteo has no AIGFS precipitation of the first six hours. No model is scored on it then, and the day is
# ranked on the other 27 leads (``scores.complete_cycles``).
LACKING = {"precip6": [STEP]}


class SixHourly(MeteogramSource):
    """The meteogram's reader at 6-hourly leads, surface only."""

    def previous(self, cycle, lead):
        return lead - STEP

    def extremes(self, cycle, lead, previous):
        return None

    def ukmo_extremes(self, cycle, lead, previous):
        return None

    def with_upper(self, cycle, lead, latitude, longitude, result):
        return result


class SixHourlyKim(KimApiSource):
    def lead(self, cycle, lead):
        fields = self._boxed(cycle, lead, KIM_SURFACE)[2]
        total = self.total(cycle, lead)   # since the start of the run
        rain = total - self.total(cycle, lead - STEP) if lead > STEP else total
        fields["precipitation"] = np.maximum(np.nan_to_num(rain), 0.0)
        return physical(fields)


def source_for(model, client):
    return SixHourly(model, client, "0p1" if model == "ecmwf" else None)


def retried(fetch, sleep):
    for attempt in range(backfill.ATTEMPTS):
        try:
            return fetch()
        except backfill.BudgetSpent:
            raise
        except Exception:
            if attempt == backfill.ATTEMPTS - 1:
                raise
            sleep(10 * (attempt + 1))


def as_stored(series):
    """As the daily job reads it back from its grid file: whole metres of terrain decide a station's grid point."""
    return grid.GridSeries.decode(series.encode())


def archive_pack(source, model, cycle, stations, *, ground=None, workers=4, sleep=time.sleep):
    """``ground``: ``source.static(...)`` of another cycle of the same grid (KIM: saves two calls a cycle)."""
    lat, lon, terrain, land, _ = ground or retried(lambda: source.static(cycle), sleep)
    series = grid.GridSeries(model, cycle, lat, lon, LEADS, terrain, land, meta={"attribution": collector.ATTRIBUTION.get(model)})
    pool = ThreadPoolExecutor(workers)
    try:
        for lead, fields in zip(LEADS, pool.map(lambda lead: retried(lambda: source.lead(cycle, lead), sleep), LEADS)):
            series.set_lead(lead, fields)
    finally:
        pool.shutdown(cancel_futures=True)
    if series.filled() != list(LEADS):
        raise ValueError(f"{model} has leads with missing values")
    return collector.station_pack(as_stored(series), stations, grid.TIE_TOLERANCE_M)


# --- Open-Meteo ------------------------------------------------------------------------------
def dew_point(celsius, humidity):
    """degC, by the formula Open-Meteo made its humidity of DWD's 2 m dew point with."""
    gamma = np.log(np.clip(humidity, 0.1, 100) / 100) + 17.625 * celsius / (243.04 + celsius)
    return 243.04 * gamma / (17.625 - gamma)


def names_for(model):
    if model != "aigfs":
        return (*OPEN_METEO_SURFACE, "relative_humidity_2m")
    return (*OPEN_METEO_SURFACE, *(f"temperature_{level}hPa" for level in (*AIGFS_LEVELS, 700)),
            *(f"relative_humidity_{level}hPa" for level in AIGFS_LEVELS), "wind_u_component_925hPa", "wind_v_component_925hPa")


def at_leads(hourly, cycle, names):
    """{name: values at ``LEADS``}, the precipitation as 6 h sums of what the file gives for each step (ICON 1 h, from
    +78 h on 3 h; AIGFS 6 h). Only the ``LACKING`` one may be missing (NaN)."""
    start = int(scores.parse_cycle(cycle).timestamp())
    leads = [(when - start) / 3600 for when in hourly["time"]]
    at = {lead: k for k, lead in enumerate(leads)}
    result = {}
    for name in names:
        if name == "precipitation":
            if any(lead > STEP and lead - STEP not in at for lead in LEADS):
                raise ValueError("a step across a 6 h sum")
            result[name] = np.array([hourly[name][[k for k, own in enumerate(leads) if lead - STEP < own <= lead]].sum() for lead in LEADS])
        else:
            result[name] = np.array([hourly[name][at[lead]] for lead in LEADS])
        if not np.isfinite(result[name][name == "precipitation":]).all():
            raise ValueError(f"{name} has missing values")
    return result


def aigfs_dewpoint(values, points, ground):
    """[lead, point] dew point (degC) as ``MeteogramSource.aigfs_surface`` estimates it. ``ground``: the GFS terrain and
    land mask; the method's coast rule looks at the neighbours, so it runs on the grid with only the points filled."""
    from metpy.calc import specific_humidity_from_dewpoint
    from metpy.units import units
    from ..extended_sources import aigfs_carried_rh, regional
    terrain, land = (regional(field) for field in ground)
    lat, lon = terrain.latitude, terrain.longitude
    at = tuple(np.array([int(np.abs(axis - point[k]).argmin()) for point in points]) for k, axis in enumerate((lat, lon)))
    result = np.empty((len(LEADS), len(points)))
    for k in range(len(LEADS)):
        def filled(name, offset=0.0):
            field = np.full(terrain.values.shape, np.nan)
            field[at] = [values[point][name][k] + offset for point in points]
            return field
        temperature = {level: filled(f"temperature_{level}hPa", 273.15) for level in (*AIGFS_LEVELS, 700)}
        humidity = {}
        for level in AIGFS_LEVELS:
            dew = dewpoint_from_relative_humidity(temperature[level], filled(f"relative_humidity_{level}hPa"))
            humidity[level] = specific_humidity_from_dewpoint(level * units.hPa, dew * units.K).to("kg/kg").m
        t = filled("temperature_2m", 273.15)
        rh, _ = aigfs_carried_rh(policy.AIGFS_SEA_FULL_CUTOVER, t, filled("pressure_msl", 0) * 100, terrain.values, temperature,
                                 humidity, sea=land.values < .5, wind_925=np.hypot(filled("wind_u_component_925hPa"), filled("wind_v_component_925hPa")))
        result[k] = (dewpoint_from_relative_humidity(t, rh) - 273.15)[at]
    return result


def open_meteo_pack(session, model, cycle, stations, ground, *, reference=None, cells=None, sleep=time.sleep):
    """``ground``: ``MeteogramSource(model).static``; ``reference``: AIGFS's GFS terrain and land mask;
    ``cells``: ``icon_cells``."""
    lat, lon, terrain, land, _ = ground
    series = as_stored(grid.GridSeries(model, cycle, lat, lon, LEADS, terrain, land, meta={"attribution": om_archive.ATTRIBUTION}))
    lat, lon, terrain, land = series.latitude, series.longitude, series.terrain, series.land
    chosen = sorted({grid.select_point(lat, lon, terrain, land, station["lat"], station["lon"], station.get("elevation_m"))[:2]
                     for station in stations})
    points = [(round(float(lat[j]), 4), round(float(lon[i]), 4)) for j, i in chosen]
    mix = om_archive.icon_mix(cells, points) if model == "icon" else {point: [(point, 1.0)] for point in points}
    places = sorted({place for parts in mix.values() for place, _ in parts})
    names = names_for(model)
    answers = om_archive.fetch(session, model, cycle, places, names, cells=cells, sleep=sleep)
    values = {place: at_leads(answers[place], cycle, names) for place in places}
    if model == "icon":
        for own in values.values():
            own["dew_point_2m"] = dew_point(own["temperature_2m"], own["relative_humidity_2m"])
    if model == "aigfs":
        for point, dew in zip(points, aigfs_dewpoint(values, points, reference).T):
            values[point]["dew_point_2m"] = dew
    for (j, i), point in zip(chosen, points):
        for field, name in OPEN_METEO_FIELDS.items():
            series.data[grid.FIELD_NAMES.index(field), :, j, i] = sum(values[place][name] * weight for place, weight in mix[point])
    return collector.station_pack(series, stations, grid.TIE_TOLERANCE_M)


# --- packs -----------------------------------------------------------------------------------
def cut(model, cycles, folder, *, work, session, kim_calls=0, emit=print, sleep=time.sleep, now=None):
    """As ``backfill.cut``, for the station packs."""
    stations = backfill.load_stations(folder)
    counted = backfill.CountedSession(session, kim_calls) if model == "kim" else None
    now = now or datetime.now(timezone.utc)
    kept, written = {}, []

    def pack(cycle, root):
        if model == "kim":
            source = SixHourlyKim(KimApi(counted, apihub_aux.small_key(), sleep=sleep))
            kept["ground"] = kept.get("ground") or source.static(cycle)
            return archive_pack(source, model, cycle, stations, ground=kept["ground"], workers=1, sleep=sleep)
        if model not in om_archive.MODELS:
            return archive_pack(source_for(model, base.HttpCache(root)), model, cycle, stations, sleep=sleep)
        if not kept:
            client = base.HttpCache(root)
            source = MeteogramSource(model, client)
            kept["ground"] = om_archive.recent(source.static, now)
            kept["reference"] = source._reference
            kept["cells"] = om_archive.recent(lambda cycle: om_archive.icon_cells(client, cycle), now) if model == "icon" else None
        return open_meteo_pack(session, model, cycle, stations, kept["ground"], reference=kept["reference"],
                               cells=kept["cells"], sleep=sleep)

    for cycle in cycles:
        root = Path(work) / f"{model}-{cycle}"
        began = time.monotonic()
        try:
            found = pack(cycle, root)
        except backfill.BudgetSpent as error:
            emit({"event": "backfill_budget_spent", "model": model, "cycle": cycle, "calls": counted.calls, "reason": str(error)})
            break
        except Exception as error:
            emit({"event": "backfill_failed", "model": model, "cycle": cycle, "error": type(error).__name__,
                  "detail": str(error)[:120] if model in om_archive.MODELS else "", "calls": counted.calls if counted else None})
            continue
        finally:
            shutil.rmtree(root, ignore_errors=True)
        path = pack_path(folder, model, cycle)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(json.dumps(found, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0))
        written.append(cycle)
        emit({"event": "backfill_pack", "model": model, "cycle": cycle, "seconds": round(time.monotonic() - began),
              "calls": counted.calls if counted else None})
    return written


def pack_path(folder, model, cycle):
    return Path(folder) / "surface" / model / f"{cycle}.json.gz"


def cut_guest(bucket, private, cycles, folder, static, *, dry_run=True, emit=print, now=None):
    """WeatherNext 3's packs of the cycles the private bucket does not hold, straight into it. A dry run reads them
    all the same and logs only how far they are from the stored ones. Returns the number of failed cycles."""
    stations = backfill.load_stations(folder)
    now, ground, failed = now or datetime.now(timezone.utc), None, 0
    for cycle in cycles:
        key = r2_keys.STATE_GUEST_FORECAST(weathernext.MODEL, cycle)
        held = weathernext.get_gz(private, key)
        if held and not dry_run:
            emit({"event": "backfill_guest_held", "cycle": cycle, "source": held.get("source")})
            continue
        began = time.monotonic()
        try:
            store = weathernext.Store(bucket, cycle)
            fine = store.boxes["0p1"]
            ground = ground or weathernext.terrain_and_land(static, now, fine.latitude, fine.longitude)
            series, heads = weathernext.collect(store, *ground, leads=LEADS)
            pack = weathernext.station_pack(series, heads, store.boxes["0p05"], stations)
        except Exception as error:
            failed += 1
            emit({"event": "backfill_failed", "model": weathernext.MODEL, "cycle": cycle, "error": type(error).__name__})
            continue
        event = {"event": "backfill_pack", "model": weathernext.MODEL, "cycle": cycle, "seconds": round(time.monotonic() - began),
                 "gigabytes": round(store.bytes / 1e9, 2), "stored": not dry_run}
        if held:
            event["difference_to_" + (held.get("source") or "openmeteo")] = weathernext.difference(pack, six_hourly(held))
        if not dry_run:
            private.put(key, gzip.compress(json.dumps(pack, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0),
                        cache_control=weathernext.PRIVATE, content_type="application/gzip")
        emit(event)
    return failed


def six_hourly(pack):
    """A daily pack at ``LEADS`` with 6 h precipitation, to compare with ours."""
    leads = pack["leads"]
    at = [leads.index(lead) for lead in LEADS]
    stations = {}
    for name, series in pack["stations"].items():
        stations[name] = {field: [series[field][k] for k in at] for field in ("t2m", "td2m", "mslp", "u10", "v10")}
        stations[name]["precip"] = [scores._window_sum(series, leads, lead, STEP) for lead in LEADS]
    return {"stations": stations}


# --- scores ----------------------------------------------------------------------------------
def score(verifier, folder, days):
    """Score the surface of ``days`` and write the summary (``backfill.whole_cycles``). The
    upper-air scores a day has stay. The day is final afterwards: the daily job no longer has all its packs."""
    asos = backfill.load_observations(folder, "asos")

    def load(index):
        verifier.add_observations(index, "asos", asos)
        verifier.adopt_guests(index, [day + hour for day in days for hour in scores.CYCLES])
        for day in days:
            paths = backfill.whole_cycles(verifier, day, MODELS, lambda model, cycle: pack_path(folder, model, cycle))
            guest = index.get("guests", {}).get(weathernext.MODEL, {})
            if not paths or not all(cycle in guest for _, cycle in paths):   # the page ranks a surface day with the guest only
                verifier.emit({"event": "backfill_day_left_out", "day": day, "guest": sorted(guest.keys() & {cycle for _, cycle in paths})})
                continue
            packs = {key: json.loads(gzip.decompress(path.read_bytes())) for key, path in paths.items()}
            verifier.score_day(index, day, final=True, packs=packs, lacking=LACKING)
    return verifier.run(("summary",), before=load)
