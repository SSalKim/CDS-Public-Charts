"""Station packs of past runs for the surface scores (12-26, user), as ``backfill`` does aloft.

A pack holds the 6-hourly leads to +168 h at the grid points the daily packs use (``grid.select_point``), with
6 h precipitation. ECMWF (0.1 deg open data), AIFS, GFS, CMC, UKMO: the meteogram's own readers on the
archives. KIM: the box API, 6 calls a lead and two for its terrain. ICON and AIGFS: Open-Meteo's single
runs at those same points; ICON is averaged from the four native cells of our 0.125 deg remapping, with its terrain.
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
from . import backfill, scores

STEP = 6
LEADS = tuple(lead for lead in scores.SURFACE_LEADS if lead <= backfill.LAST_LEAD)
OPEN_METEO_SURFACE = ("temperature_2m", "pressure_msl", "wind_speed_10m", "wind_direction_10m", "precipitation")
OPEN_METEO_FIELDS = {"t2m": "temperature_2m", "td2m": "dew_point_2m", "u10": "u10", "v10": "v10", "mslp": "pressure_msl",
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
def recent(fetch, now):
    """``fetch(cycle)`` of the newest run that has it: DWD keeps its constant files for a day only."""
    newest = now.replace(hour=now.hour // 6 * 6)
    for back in range(1, 9):
        try:
            return fetch((newest - timedelta(hours=6 * back)).strftime("%Y%m%d%H"))
        except base.NotReady as missing:
            error = missing
    raise error


def icon_cells(client, cycle):
    """(latitude, longitude) in degrees of ICON's native cells."""
    from ..icon import native
    axes = []
    for parameter in ("CLAT", "CLON"):
        values, metadata = native(client, cycle, 0, parameter, constant=True)
        values = np.asarray(values, dtype=np.float64)
        axes.append(np.rad2deg(values) if metadata["units"].startswith("rad") else values)
    return axes[0], (axes[1] + 180) % 360 - 180


def icon_mix(cells, points):
    """{point: [(place, weight)]}: the four native cells and weights of our 0.125 deg remapping (``icon.IconRemapper``)."""
    from scipy.spatial import cKDTree
    from ..icon import inverse_distance
    def vector(lat, lon):
        lat, lon = np.radians(lat), np.radians(lon)
        return np.stack([np.cos(lat) * np.cos(lon), np.cos(lat) * np.sin(lon), np.sin(lat)], axis=-1)
    box = grid.BOX
    near = np.flatnonzero((cells[0] > box["south"] - 1) & (cells[0] < box["north"] + 1)
                          & (cells[1] > box["west"] - 1) & (cells[1] < box["east"] + 1))
    chords, found = cKDTree(vector(cells[0][near], cells[1][near])).query(vector(*np.array(points).T), k=4)
    result = {}
    for point, chord, own in zip(points, chords, near[found]):
        weights = inverse_distance(2 * np.arcsin(chord / 2) * grid.EARTH_RADIUS_KM * 1000)
        result[point] = [((round(float(cells[0][cell]), 4), round(float(cells[1][cell]), 4)), weight)
                         for cell, weight in zip(own, weights / weights.sum())]
    return result


def names_for(model):
    if model != "aigfs":
        return (*OPEN_METEO_SURFACE, "dew_point_2m")
    return (*OPEN_METEO_SURFACE, *(f"temperature_{level}hPa" for level in (*AIGFS_LEVELS, 700)),
            *(f"relative_humidity_{level}hPa" for level in AIGFS_LEVELS), "wind_speed_925hPa")


def at_leads(hourly, cycle, names):
    """{name: values at ``LEADS``}, the precipitation as 6 h sums; only the ``LACKING`` one may be missing (NaN)."""
    start = int(scores.parse_cycle(cycle).timestamp())
    index = {when: k for k, when in enumerate(hourly["time"])}
    result = {}
    for name in names:
        back = range(STEP) if name == "precipitation" else (0,)
        cells = [[hourly[name][index[start + (lead - hour) * 3600]] for hour in back] for lead in LEADS]
        result[name] = np.array(cells, dtype=np.float64).sum(axis=1)   # None becomes NaN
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
                                 humidity, sea=land.values < .5, wind_925=filled("wind_speed_925hPa"))
        result[k] = (dewpoint_from_relative_humidity(t, rh) - 273.15)[at]
    return result


def open_meteo_pack(session, model, cycle, stations, ground, *, reference=None, cells=None, sleep=time.sleep):
    """``ground``: ``MeteogramSource(model).static``; ``reference``: AIGFS's GFS terrain and land mask;
    ``cells``: ``icon_cells``."""
    lat, lon, terrain, land, _ = ground
    series = as_stored(grid.GridSeries(model, cycle, lat, lon, LEADS, terrain, land, meta={"attribution": backfill.ATTRIBUTION}))
    lat, lon, terrain, land = series.latitude, series.longitude, series.terrain, series.land
    chosen = sorted({grid.select_point(lat, lon, terrain, land, station["lat"], station["lon"], station.get("elevation_m"))[:2]
                     for station in stations})
    points = [(round(float(lat[j]), 4), round(float(lon[i]), 4)) for j, i in chosen]
    mix = icon_mix(cells, points) if model == "icon" else {point: [(point, 1.0)] for point in points}
    places = sorted({place for parts in mix.values() for place, _ in parts})
    names = names_for(model)
    answers = backfill.open_meteo_answers(session, model, cycle, places, sleep, names=names)
    values = {place: at_leads(answers[place], cycle, names) for place in places}
    for own in values.values():
        speed, angle = own["wind_speed_10m"], np.radians(own["wind_direction_10m"])
        own["u10"], own["v10"] = -speed * np.sin(angle), -speed * np.cos(angle)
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
        if model not in backfill.OPEN_METEO:
            return archive_pack(source_for(model, base.HttpCache(root)), model, cycle, stations, sleep=sleep)
        if not kept:
            client = base.HttpCache(root)
            source = MeteogramSource(model, client)
            kept["ground"] = recent(source.static, now)
            kept["reference"] = source._reference
            kept["cells"] = recent(lambda cycle: icon_cells(client, cycle), now) if model == "icon" else None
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
                  "calls": counted.calls if counted else None})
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
    """Score the surface of ``days`` and write the summary; a day without every model's packs is left out. The
    upper-air scores a day has stay. The day is final afterwards: the daily job no longer has all its packs."""
    asos = backfill.load_observations(folder, "asos")

    def load(index):
        verifier.add_observations(index, "asos", asos)
        verifier.adopt_guests(index, [day + hour for day in days for hour in scores.CYCLES])
        for day in days:
            paths = {(model, day + hour): pack_path(folder, model, day + hour) for model in MODELS for hour in scores.CYCLES}
            lacking = sorted(f"{model} {cycle}" for (model, cycle), path in paths.items() if not path.exists())
            guest = [day + hour for hour in scores.CYCLES if day + hour not in index.get("guests", {}).get(weathernext.MODEL, {})]
            if guest:   # the page ranks a surface day only with the guest
                lacking += [f"{weathernext.MODEL} {cycle}" for cycle in guest]
            if lacking:
                verifier.emit({"event": "backfill_day_left_out", "day": day, "missing": lacking})
                continue
            packs = {key: json.loads(gzip.decompress(path.read_bytes())) for key, path in paths.items()}
            verifier.score_day(index, day, final=True, packs=packs, lacking=LACKING)
    return verifier.run(("summary",), before=load)
