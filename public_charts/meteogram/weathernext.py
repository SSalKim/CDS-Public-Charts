"""WeatherNext 3 surface forecasts for the weekly guidance and the verification (12-23, user).

Source: the ensemble means in Google's free statistics bucket, hourly to 360 h, complete about 7.5 h after
the init time and kept since 2026-01-01, so a cycle missed by one run is taken by the next. Every object is
one field and lead of the whole globe (20 MB zstd at 0.1 deg, 77 MB at 0.05) and cannot be read in part, but
rows run south to north, so a download stops behind the last row of the Korea box (71 %, ~65 GB a cycle).

2 m temperature and dewpoint are the 0.05 deg "station head", which Google trained on station observations;
the other fields exist at 0.1 deg only. At 97 ASOS stations (12-18 to 12-22, leads to 96 h, 8,910 cases) the
nearest station-head point had a mean absolute error of 1.02 degC, the 0.1 deg field 1.42 (1.20 with the
height correction); dewpoint 1.08 against 1.32. So a station takes the nearest point, uncorrected, and its
pack says so with ``terrain_m`` None, as Open-Meteo's packs did.

Everything goes to the *private* bucket (12-23, user: only people who sign in see these forecasts):
  state/verify/weathernext/{cycle}.json.gz    station pack, as the other models' (the verification's guest)
  state/meteogram/weathernext/{cycle}.bin     Korea-box grid, as meteogram/grid/ (kept KEEP_DAYS)
The statistics have no pressure levels. ``add_upper`` adds them to both files of a 00/12 UTC run once its member
averages exist (weathernext_daily.py, 12-24): the guidance's snow needs the 850 hPa temperature.
Actions logs and artifacts are public, so events carry no forecast value and a dry run writes nothing.

For the other fields the model publishes neither terrain nor land mask; its grid is that of the ECMWF 0.1 deg open data, whose
two fields are used. 10 m wind is the mean speed along the mean vector, as Open-Meteo gave it before.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import gzip
import json
import time

import numpy as np

from .. import gcs, r2_keys, sources as base
from ..gcs import GcsError
from . import collector, grid
from .sources import bilinear

MODEL = "weathernext"
SOURCE = "gcs"
BUCKET = "weathernext3_statistics_spatial"
BASE = "weathernext_3_0_0_statistics/zarr/2026_to_present/"
ATTRIBUTION = "Google WeatherNext 3 ensemble mean, experimental data, \u00a9 2024-6 Google LLC"
LEADS = tuple(range(1, 361))
FIELDS = {"station_head_temperature_2m_mean": ("K", "0p05"), "station_head_dewpoint_temperature_2m_mean": ("K", "0p05"),
          "mean_sea_level_pressure_mean": ("Pa", "0p1"), "total_precipitation_1hr_mean": ("m", "0p1"),
          "u_component_of_wind_10m_mean": ("m s**-1", "0p1"), "v_component_of_wind_10m_mean": ("m s**-1", "0p1"),
          "wind_speed_10m_mean": ("m s**-1", "0p1")}
HEAD_FIELDS = ("t2m", "td2m")
RAIN = "total_precipitation_1hr_mean"
FIRST_HOURS = 6.4            # a run's folder appears about 6.5 h after its init time
RECENT_HOURS = 30            # all four cycles this far back, for the guidance
BACKFILL_DAYS = 12           # 00/12 UTC this far back, for the scores (verify.job.SCORE_DAYS)
KEEP_DAYS = 14
WORKERS = 16
TRIES = 3
PRIVATE = "private, no-store"


class NotReady(RuntimeError):
    pass


def candidate_cycles(now):
    """Newest first: the recent cycles of all four hours, then the older 00/12 UTC ones."""
    newest = now - timedelta(hours=FIRST_HOURS)
    newest = newest.replace(hour=newest.hour // 6 * 6, minute=0, second=0, microsecond=0)
    cycles = [newest - timedelta(hours=6 * n) for n in range(BACKFILL_DAYS * 4)]
    return [at.strftime("%Y%m%d%H") for at in cycles
            if now - at <= timedelta(hours=RECENT_HOURS) or at.hour in (0, 12)]


def read_exactly(reader, count):
    parts = []
    while count:
        part = reader.read(min(count, 1 << 20))
        if not part:
            raise GcsError("the object ends early")
        parts.append(part)
        count -= len(part)
    return b"".join(parts)


class Box:
    """The Korea box on one of the store's global grids; axes come out south to north."""

    def __init__(self, latitude, longitude):
        # float32 axes: without rounding, 38.7 can fall short of the box edge and cost one more row.
        latitude, longitude = np.round(latitude, 4), np.round(longitude, 4)
        self.shape = (len(latitude), len(longitude))
        self.flip = latitude[0] > latitude[-1]
        rows, self.columns = grid.box_slices(latitude[::-1] if self.flip else latitude, longitude)
        self.rows = slice(self.shape[0] - rows.stop, self.shape[0] - rows.start) if self.flip else rows
        self.latitude = np.sort(latitude[self.rows])
        self.longitude = longitude[self.columns]


class Store:
    """One run's predictions.zarr: whole-globe chunks of one lead, cut to the box while they arrive."""

    def __init__(self, bucket, cycle, *, sleep=time.sleep):
        self.bucket, self.cycle, self.sleep = bucket, cycle, sleep
        self.bytes = 0
        folders = bucket.list(f"{BASE}{cycle[:8]}_{cycle[8:]}hr_")[0]
        if not folders:
            raise NotReady("no folder yet")
        self.root = sorted(folders)[-1] + "predictions.zarr/"
        try:
            meta = json.loads(self.retry(lambda: bucket.read(self.root + "zarr.json", 30_000_000)))
        except GcsError as error:
            if error.status == 404:
                raise NotReady("no metadata yet") from None
            raise
        self.arrays = meta["consolidated_metadata"]["metadata"]
        if tuple(int(lead) for lead in self.axis("lead_time")) != LEADS:
            raise ValueError("unexpected leads")
        self.boxes = {size: Box(self.axis("lat_" + size), self.axis("lon_" + size)) for size in ("0p1", "0p05")}
        for name, (unit, size) in FIELDS.items():
            array, shape = self.arrays[name], self.boxes[size].shape
            if (tuple(array["shape"]) != (len(LEADS), *shape) or self.chunk(array) != (1, *shape)
                    or array["attributes"].get("units") != unit):
                raise ValueError(f"{name}: unexpected layout or unit")
            self.dtype(array)

    @staticmethod
    def chunk(array):
        return tuple(array["chunk_grid"]["configuration"]["chunk_shape"])

    @staticmethod
    def dtype(array):
        codecs = [(codec["name"], codec.get("configuration") or {}) for codec in array["codecs"]]
        if [name for name, _ in codecs] != ["bytes", "zstd"] or codecs[0][1].get("endian") != "little":
            raise ValueError("unexpected codecs")
        return np.dtype(array["data_type"]).newbyteorder("<")

    def retry(self, fetch):
        for attempt in range(TRIES):
            try:
                return fetch()
            except Exception as error:
                known = isinstance(error, GcsError) and error.status is not None and error.status < 500 and error.status != 429
                if known or attempt == TRIES - 1:
                    raise error if isinstance(error, GcsError) else GcsError(type(error).__name__) from None
                self.sleep(2 * 4 ** attempt)

    def axis(self, name):
        array = self.arrays[name]
        return self.retry(lambda: self.rows_of(f"{self.root}{name}/c/0", self.dtype(array), 0, array["shape"][0])).astype(np.float64)

    def rows_of(self, name, dtype, start, stop):
        """Values ``start:stop`` of a C-ordered chunk, without downloading what lies behind them."""
        import zstandard
        response = self.bucket.open(name)
        try:
            with zstandard.ZstdDecompressor().stream_reader(response.raw, closefd=False) as reader:
                skip = start * dtype.itemsize
                while skip:
                    part = reader.read(min(skip, 1 << 20))
                    if not part:
                        raise GcsError("the object ends early")
                    skip -= len(part)
                body = read_exactly(reader, (stop - start) * dtype.itemsize)
            self.bytes += response.raw.tell()
        finally:
            response.close()
        return np.frombuffer(body, dtype=dtype)

    def field(self, name, lead):
        box = self.boxes[FIELDS[name][1]]
        width = box.shape[1]
        try:
            values = self.retry(lambda: self.rows_of(
                f"{self.root}{name}/c/{lead - 1}/0/0", self.dtype(self.arrays[name]),
                box.rows.start * width, box.rows.stop * width))
        except GcsError as error:
            if error.status == 404:
                raise NotReady(f"{name} +{lead}h is not there yet") from None
            raise
        values = values.reshape(-1, width)[:, box.columns].astype(np.float64)
        if not np.isfinite(values).all():
            raise ValueError(f"{name} +{lead}h has missing values in the box")
        return values[::-1] if box.flip else values

    def lead(self, lead, hours=1):
        """(t2m, td2m) in degC on the 0.05 deg box, and the other required fields on the 0.1 deg box; the
        precipitation is that of the last ``hours``."""
        t2m, td2m, mslp, rain, u, v, speed = (self.field(name, lead) for name in FIELDS)
        for earlier in range(lead - hours + 1, lead):
            rain = rain + self.field(RAIN, earlier)
        vector = np.hypot(u, v)
        scale = np.divide(speed, vector, out=np.zeros_like(speed), where=vector > 1e-6)
        heads = np.stack([t2m, np.minimum(td2m, t2m)]) - 273.15
        return heads, {"mslp": mslp / 100, "precip": np.maximum(rain, 0) * 1000, "u10": u * scale, "v10": v * scale}


def terrain_and_land(static, now, latitude, longitude):
    """ECMWF 0.1 deg open-data terrain and land mask on the box axes. They do not change with the cycle."""
    newest = now.replace(hour=now.hour // 6 * 6)
    error = None
    for back in range(1, 9):
        try:
            lat, lon, terrain, land, _ = static((newest - timedelta(hours=6 * back)).strftime("%Y%m%d%H"))
        except base.NotReady as missing:
            error = missing
            continue
        rows, columns = nearest(lat, latitude), nearest(lon, longitude)
        if not (np.allclose(lat[rows], latitude, atol=1e-3) and np.allclose(lon[columns], longitude, atol=1e-3)):
            raise ValueError("the ECMWF 0.1 deg grid is not the WeatherNext grid")
        return terrain[np.ix_(rows, columns)], land[np.ix_(rows, columns)]
    raise error


def collect(store, terrain, land, *, workers=WORKERS, leads=LEADS):
    """(GridSeries on the 0.1 deg box, station-head values [field, lead, lat, lon]), or NotReady: a run is
    stored whole or not at all. ``leads``: evenly spaced ones when not all are wanted (``verify.backfill``)."""
    for name in FIELDS:  # the last lead first: an unfinished run costs seven small answers, not a download
        if not store.bucket.list(f"{store.root}{name}/c/{LEADS[-1] - 1}/", None, 1)[1]:
            raise NotReady(f"{name} +{LEADS[-1]}h is not there yet")
    box, fine = store.boxes["0p1"], store.boxes["0p05"]
    at = np.ix_(*(nearest(axis, wanted) for axis, wanted in ((fine.latitude, box.latitude), (fine.longitude, box.longitude))))
    series = grid.GridSeries(MODEL, store.cycle, box.latitude, box.longitude, leads, terrain, land,
                             meta={"attribution": ATTRIBUTION, "source": SOURCE, "tie_tolerance_m": grid.TIE_TOLERANCE_M,
                                   "station_head": {"fields": list(HEAD_FIELDS), "lat": [round(float(v), 5) for v in fine.latitude],
                                                    "lon": [round(float(v), 5) for v in fine.longitude]},
                                   "grid_note": "0.1 deg ensemble mean; terrain and land mask of ECMWF 0.1 deg"})
    heads = np.empty((2, len(leads), len(fine.latitude), len(fine.longitude)), dtype=np.float32)
    pool = ThreadPoolExecutor(workers)
    try:
        for k, (own, fields) in enumerate(pool.map(lambda lead: store.lead(lead, leads[0]), leads)):
            heads[:, k] = own
            series.set_lead(leads[k], {"t2m": own[0][at], "td2m": own[1][at], **fields})
    finally:
        pool.shutdown(cancel_futures=True)
    return series, heads


def grid_file(series, heads):
    """The other models' grid file, followed by the 0.05 deg station-head values: int16[fields][leads] per point
    of the header's ``station_head`` axes. A reader of the plain format does not see them."""
    scales = {field["name"]: field["scale"] for field in grid.FIELDS}
    packed = np.stack([grid.quantize(values, scales[name]) for name, values in zip(HEAD_FIELDS, heads)])
    return series.encode() + np.ascontiguousarray(packed.transpose(2, 3, 0, 1)).astype("<i2").tobytes()


def nearest(axis, wanted):
    return np.abs(np.asarray(axis)[:, None] - np.atleast_1d(wanted)).argmin(axis=0)


def station_pack(series, heads, box, stations):
    """The other models' station pack with temperature and dewpoint of the nearest station-head point."""
    pack = {**collector.station_pack(series, stations, grid.TIE_TOLERANCE_M), "source": SOURCE}
    for station in stations:
        own = pack["stations"][station["id"]]
        j, i = nearest(box.latitude, station["lat"])[0], nearest(box.longitude, station["lon"])[0]
        own["grid_0p1"] = own["grid"]
        own["grid"] = {"lat": float(box.latitude[j]), "lon": float(box.longitude[i]), "terrain_m": None}
        own["t2m"], own["td2m"] = (collector.rounded(values[:, j, i], 0.01) for values in heads)
    return pack


def get_gz(storage, key):
    body = storage.get(key)
    return json.loads(gzip.decompress(body)) if body else None


def write(private, cycle, grid_blob, pack):
    """The pack last: it is what marks the cycle as done."""
    private.put(r2_keys.STATE_GUEST_GRID(MODEL, cycle), grid_blob, cache_control=PRIVATE,
                content_type="application/octet-stream")
    private.put(r2_keys.STATE_GUEST_FORECAST(MODEL, cycle),
                gzip.compress(json.dumps(pack, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0),
                cache_control=PRIVATE, content_type="application/gzip")


def add_upper(private, cycle, leads):
    """Adds pressure-level fields to a stored run. ``leads``: (lead, latitude, longitude, {grid.UPPER_NAMES: values})
    on any regular grid around the box, a subset of the names being enough. False while the run is not stored."""
    pack = get_gz(private, r2_keys.STATE_GUEST_FORECAST(MODEL, cycle))
    blob = private.get(r2_keys.STATE_GUEST_GRID(MODEL, cycle)) if pack and pack.get("source") == SOURCE else None
    if not blob:
        return False
    series = grid.GridSeries.decode(blob)
    head = series.meta["station_head"]
    heads = blob[-2 * len(head["fields"]) * len(series.leads) * len(head["lat"]) * len(head["lon"]):] \
        if isinstance(head, dict) else b""      # the first files (#180) name the two fields only and end with the grid
    for lead, latitude, longitude, fields in leads:
        series.set_upper(lead, {name: bilinear(base.Decoded(values, latitude, longitude, {}), series.latitude, series.longitude)
                                for name, values in fields.items()})
    stored = [grid.FIELDS[f] for f in series.stored()]
    pack["fields"] = [{"name": field["name"], "unit": field["unit"]} for field in stored]
    for own in pack["stations"].values():
        at = own.get("grid_0p1") or own["grid"]
        values = series.series(nearest(series.latitude, at["lat"])[0], nearest(series.longitude, at["lon"])[0])
        own.update({field["name"]: collector.rounded(values[field["name"]], field["scale"])
                    for field in stored if field["name"] in grid.UPPER_NAMES})
    write(private, cycle, series.encode() + heads, pack)
    return True


def difference(ours, other):
    """Mean absolute difference of two station packs by field: a check of units and times without a value."""
    result = {}
    for name in ("t2m", "td2m", "mslp", "precip", "u10", "v10"):
        pairs = [(a, b) for station, series in ours["stations"].items() if station in other["stations"]
                 for a, b in zip(series[name], other["stations"][station][name]) if a is not None and b is not None]
        if pairs:
            result[name] = round(sum(abs(a - b) for a, b in pairs) / len(pairs), 3)
    return result


def run(bucket, private, stations, static, *, now=None, deadline=None, dry_run=False, cycles=None, emit=print,
        clock=time.monotonic, workers=WORKERS):
    """Store every candidate cycle the private bucket does not hold yet. ``static``: cycle -> terrain and land
    (MeteogramSource.static). Returns the number of failed cycles."""
    now = now or datetime.now(timezone.utc)
    ground, stored, failed = None, 0, 0
    longest = 0.
    for cycle in cycles or candidate_cycles(now):
        pack_key = r2_keys.STATE_GUEST_FORECAST(MODEL, cycle)
        held = get_gz(private, pack_key)
        if held and held.get("source") == SOURCE and not dry_run:
            continue
        started = clock()
        if deadline is not None and started + longest >= deadline:
            emit({"event": "weathernext_out_of_time", "next": cycle})
            break
        try:
            store = Store(bucket, cycle)
            ground = ground or terrain_and_land(static, now, store.boxes["0p1"].latitude, store.boxes["0p1"].longitude)
            series, heads = collect(store, *ground, workers=workers)
        except NotReady as missing:
            emit({"event": "weathernext_waiting", "cycle": cycle, "detail": str(missing)})
            continue
        except Exception as error:
            failed += 1
            emit({"event": "weathernext_cycle_failed", "cycle": cycle, "error": type(error).__name__,
                  "detail": str(error)[:200] if isinstance(error, (GcsError, ValueError)) else ""})
            continue
        pack = station_pack(series, heads, store.boxes["0p05"], stations)
        longest = max(longest, clock() - started)
        event = {"event": "weathernext_cycle", "cycle": cycle, "leads": len(series.filled()), "stations": len(pack["stations"]),
                 "seconds": round(clock() - started), "gigabytes": round(store.bytes / 1e9, 1), "stored": not dry_run}
        if held:
            event["difference_to_" + (held.get("source") or "openmeteo")] = difference(pack, held)
        if not dry_run:
            write(private, cycle, grid_file(series, heads), pack)
            stored += 1
        emit(event)
    if stored:
        # Four days' worth, so that a few days without a run leave nothing behind.
        first = (now - timedelta(days=KEEP_DAYS)).replace(minute=0, second=0, microsecond=0)
        first = first.replace(hour=first.hour // 6 * 6)
        for back in range(16):
            private.delete(r2_keys.STATE_GUEST_GRID(MODEL, (first - timedelta(hours=6 * back)).strftime("%Y%m%d%H")))
    return failed
