"""Charts -> weekly guidance -> verification: one download per GRIB message (12-21, user).

The chart runner already downloads and decodes the GRIB messages the weekly guidance (Meteogram) and the
radiosonde verification need for the leads it draws. ``Recorder`` keeps the Korea part of every such
decoded field (``BOX``: the verification sonde box plus a margin, which holds the meteogram box) and
uploads it after the lead, off the chart's path, to R2 ``stage/grib/{model}/{cycle}/f{hour:03}.npz``.
The meteogram collector (``Reader``) looks a message up there before downloading it; a field it finds
is used as decoded, everything else is downloaded as before.

A message is identified by its path below the mirror root, its byte range and the chart key it is
decoded as, so both pipelines name it the same way whatever mirror served it. Only GRIB messages read
through ``sources.decode_message`` take part (ECMWF/AIFS open data, GFS pgrb2 and sflux, AIGFS, CMC);
ICON (remapped, ``icon_record``/``icon_lookup``) and UKMO (NetCDF regions, ``ukmo_record``/``ukmo_lookup``)
take part through their own hooks (12-21).

In the meteogram process ``sources.DECODE_BOX`` cuts every decoded field to the same ``BOX``, so a
staged field and a downloaded one always share their axes.

Uploads merge with what is already staged (another chart process may have staged other messages of
the same hour) and never raise: staging is best effort and the meteogram falls back to downloading.
Switched off with ``GRIB_STAGE=off`` (both sides).

A lead also reads one or two fields of earlier hours (the rain at the start of its window). Each such
scrap used to be an upload of its own, and the lead of that hour then uploaded the same field again
(161 of 1,619 uploads in the night of 12-22). A scrap now waits ``SCRAP_HOLD_SECONDS`` for that lead.

The compute helper cannot write to R2 (12-30): its processes keep the same fields on disk (``Spool``), they go
to the coordinator with the lead's images, and the coordinator stages them after a check (``read_bundle``).
"""
import hashlib
import io
import json
import os
import queue
import threading
import time
import uuid
from pathlib import Path

import numpy as np

from . import r2_keys

# Verification sonde box (verify.upper.BOX 31.5-40.5N, 122.5-134E) plus half a degree.
BOX = (31.0, 41.0, 122.0, 134.5)
FRESH = "no-cache"
MAX_BYTES = 16 * 1024 * 1024
SCRAP_FIELDS = 2             # the meteogram cannot use so few fields without downloading the rest
SCRAP_HOLD_SECONDS = 60.0
# Keys the meteogram or the verification reads; the charts' other fields (ptype ...) are
# not staged. Pressure levels: 1000/925/850 (AIGFS humidity estimate), 925/850/700/500 (meteogram),
# 850/700/500 and the wind of the top chart's 300 or 200 (verification, 12-26).
SURFACE_KEYS = frozenset({"temperature_2m", "dewpoint_2m", "relative_humidity_2m", "specific_humidity_2m",
                          "surface_pressure", "pressure_msl", "wind_u_10m", "wind_v_10m", "precipitation",
                          "precipitation_rate", "terrain_height", "land_mask", "temperature_max_2m",
                          "temperature_min_2m"})
LEVELS = frozenset({1000, 925, 850, 700, 500})
TOP_LEVELS = frozenset({300, 200})   # wind only
# Mirror roots, so the staged name does not depend on the mirror that served the message.
ROOTS = ("https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com", "https://storage.googleapis.com/ecmwf-open-data",
         "https://data.ecmwf.int/forecasts", "https://noaa-gfs-bdp-pds.s3.amazonaws.com",
         "https://nomads.ncep.noaa.gov/pub/data/nccf/com/gfs/prod",
         "https://nomads.ncep.noaa.gov/pub/data/nccf/com/aigfs/prod",
         "https://dd.weather.gc.ca", "https://hpfx.collab.science.gc.ca", "https://opendata.dwd.de/weather/nwp",
         "https://met-office-atmospheric-model-data.s3.eu-west-2.amazonaws.com")
# ICON (12-21): the chart's remapped 0.125 deg field, cut to BOX. Both remaps use the same lattice and
# the same four neighbours per point, so the cut equals the meteogram's own remap of its smaller box.
ICON_KEY = "icon_remap"
ICON_PARAMETERS = frozenset({"PMSL", "PS", "HSURF", "FR_LAND", "T_2M", "TD_2M", "RELHUM_2M", "U_10M", "V_10M",
                             "TOT_PREC", "SNOW_GSP", "SNOW_CON", "TMAX_2M", "TMIN_2M"})
ICON_PRESSURE = frozenset({"T", "U", "V", "FI", "RELHUM"})
# UKMO (12-21): the chart's NetCDF region arrays (value[_level], flag_level), cut to BOX; the meteogram
# reads them only through readers on BOX itself, so every UKMO field of a reader shares one grid.
UKMO_KEY = "ukmo_region"


def enabled(env=None):
    env = os.environ if env is None else env
    return (env.get("GRIB_STAGE") or "on").strip().lower() != "off"


def wanted(key):
    if key in SURFACE_KEYS or key == ICON_KEY or key.startswith(UKMO_KEY + ":"):
        return True
    head, _, level = key.rpartition("_")
    return bool(head) and level.isdigit() and (int(level) in LEVELS or int(level) in TOP_LEVELS and head in ("wind_u", "wind_v"))


def relative(url):
    """The path below a known mirror root, or None (not a shared source)."""
    for root in ROOTS:
        if url.startswith(root + "/"):
            return url[len(root):]
    return None


def model_of(path):
    """Chart model of a relative source path, or None."""
    name = path.rsplit("/", 1)[-1]
    if path.startswith("/gfs."):
        return "gfs"
    if path.startswith("/aigfs."):
        return "aigfs"
    if "/06z/ifs/0p1/" in path or "/18z/ifs/0p1/" in path:
        return "ecmwf"  # the guidance has 00/12Z from the ingest; nothing reads the 0.25 deg files' fields any more (12-22), so they are not staged
    if "/aifs-single/" in path:
        return "aifs"
    if "_MSC_GDPS_" in name:
        return "cmc"
    if path.startswith("/v1/m/icon/"):
        return "icon"
    if path.startswith("/global-deterministic-10km/") or path.startswith("/global/"):
        return "ukmo"
    return None


def entry_id(path, byte_range, key):
    span = "" if byte_range is None else f"{int(byte_range[0])}-{int(byte_range[1])}"
    return f"{path}|{span}|{key}"


def object_key(model, cycle, hour):
    return r2_keys.STAGE_GRIB(model, cycle, hour)


def crop(decoded, box=BOX):
    """Decoded cut to ``box`` by coordinate value (ascending axes, as ``sources.decode`` returns)."""
    from .sources import Decoded
    south, north, west, east = box
    lat, lon = np.asarray(decoded.latitude), np.asarray(decoded.longitude)
    rows = np.flatnonzero((lat >= south - 1e-3) & (lat <= north + 1e-3))
    cols = np.flatnonzero((lon >= west - 1e-3) & (lon <= east + 1e-3))
    if not len(rows) or not len(cols):
        raise ValueError("Field does not reach the staging box")
    return Decoded(np.asarray(decoded.values)[np.ix_(rows, cols)], lat[rows], lon[cols], dict(decoded.metadata))


def encode(entries):
    """{entry id: Decoded} -> npz bytes."""
    arrays, index = {}, []
    for n, (name, field) in enumerate(sorted(entries.items())):
        arrays[f"v{n}"] = np.asarray(field.values, dtype=np.float32)
        arrays[f"y{n}"] = np.asarray(field.latitude, dtype=np.float64)
        arrays[f"x{n}"] = np.asarray(field.longitude, dtype=np.float64)
        index.append({"id": name, "metadata": {key: _plain(value) for key, value in field.metadata.items()}})
    arrays["index"] = np.frombuffer(json.dumps(index).encode(), dtype=np.uint8)
    buffer = io.BytesIO()
    np.savez_compressed(buffer, **arrays)
    return buffer.getvalue()


def decode(blob):
    from .sources import Decoded
    with np.load(io.BytesIO(blob), allow_pickle=False) as data:
        index = json.loads(bytes(data["index"]).decode())
        return {item["id"]: Decoded(data[f"v{n}"], data[f"y{n}"], data[f"x{n}"], item["metadata"])
                for n, item in enumerate(index)}


def _plain(value):
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def staged_part(url, byte_range, key, decoded):
    """(model, entry id, the field cut to BOX) of a decoded message the stage takes, else None."""
    path = relative(url) if wanted(key) else None
    model = path and model_of(path)
    if not model:
        return None
    try:
        return model, entry_id(path, byte_range, key), crop(decoded)
    except ValueError:
        return None


class Recorder:
    """Chart side: keep the staged part of each decoded message; ``flush`` uploads in the background."""

    def __init__(self, storage, *, emit=None, hold_seconds=SCRAP_HOLD_SECONDS):
        self.storage, self.hold_seconds = storage, hold_seconds
        self.held = {}  # upload thread only: (model, cycle, hour) -> (due, fields)
        self.emit = emit or (lambda event: print(json.dumps(event), flush=True))
        self.pending, self.lock = {}, threading.Lock()
        self.queue = queue.Queue()
        self.thread = None

    def add(self, url, byte_range, cycle, hour, key, decoded):
        part = staged_part(url, byte_range, key, decoded)
        if part is None:
            return
        model, name, field = part
        with self.lock:
            self.pending.setdefault((model, cycle, int(hour)), {})[name] = field

    def keep(self, model, cycle, hour, fields):
        """Stage fields made here ({entry id: Decoded}, already cut), not a message of the source: ai3h."""
        with self.lock:
            self.pending.setdefault((model, cycle, int(hour)), {}).update(fields)

    def flush(self):
        """Hand everything recorded so far to the upload thread (returns at once)."""
        with self.lock:
            batches, self.pending = self.pending, {}
        if not batches:
            return
        for item in batches.items():
            self.queue.put(item)
        if self.thread is None or not self.thread.is_alive():
            self._start()

    def _start(self):
        self.thread = threading.Thread(target=self._run, name="grib-stage", daemon=True)
        self.thread.start()

    def wait(self, timeout=30.0):
        """Tests and process ends: wait until the queue is uploaded, held scraps included."""
        self.hold_seconds = 0
        self.queue.put((None, None))
        if self.thread is None or not self.thread.is_alive():
            self._start()
        deadline = time.monotonic() + timeout
        while self.queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.05)

    def _run(self):
        while True:
            due = min((at for at, _ in self.held.values()), default=None)
            try:
                key, fields = self.queue.get(timeout=30 if due is None else max(0, due - time.monotonic()))
            except queue.Empty:
                if due is None:
                    return
                self._release()
                continue
            try:
                if key is None:  # wait()
                    self._release(everything=True)
                elif len(fields) <= SCRAP_FIELDS and self.hold_seconds and key not in self.held:
                    self.held[key] = (time.monotonic() + self.hold_seconds, fields)
                else:
                    self._upload(key, {**self.held.pop(key, (None, {}))[1], **fields})
            finally:
                self.queue.task_done()

    def _release(self, everything=False):
        """Upload the scraps whose lead did not come in time; one that did leaves nothing to add."""
        now = time.monotonic()
        for key in [key for key, (due, _) in self.held.items() if everything or due <= now]:
            self._upload(key, self.held.pop(key)[1])

    def _upload(self, key, fields):
        model, cycle, hour = key
        try:
            self.upload(model, cycle, hour, fields)
        except Exception as error:  # best effort: the meteogram downloads what is missing
            self.emit({"event": "grib_stage_failed", "model": model, "cycle": cycle, "hour": hour,
                       "error": type(error).__name__})

    def upload(self, model, cycle, hour, fields):
        key = object_key(model, cycle, hour)
        merged = {}
        existing = self.storage.get(key)
        if existing:
            try:
                merged = decode(existing)
            except Exception:
                merged = {}
        if set(fields) <= set(merged):
            return
        merged.update(fields)
        blob = encode(merged)
        self.storage.put(key, blob, cache_control=FRESH, content_type="application/octet-stream", max_bytes=MAX_BYTES)
        self.emit({"event": "grib_stage_put", "model": model, "cycle": cycle, "hour": hour,
                   "fields": len(merged), "added": len(fields), "bytes": len(blob)})


class Spool:
    """The compute helper's side: every field in a file of its own as soon as it is decoded, by the hour it is
    valid at, so that it does not matter which process or lead read it first. ``take`` packs a lead's hours."""

    def __init__(self, root, *, emit=None):
        self.root = Path(root)
        self.emit = emit or (lambda event: print(json.dumps(event), flush=True))

    def _directory(self, model, cycle, hour):
        return self.root/model/cycle/f"{int(hour):03}"

    def add(self, url, byte_range, cycle, hour, key, decoded):
        try:
            part = staged_part(url, byte_range, key, decoded)
            if part is None:
                return
            model, name, field = part
            path = self._directory(model, cycle, hour)/(hashlib.sha256(name.encode()).hexdigest()[:32]+".npz")
            if path.exists():
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f"{uuid.uuid4().hex}.tmp")
            temporary.write_bytes(encode({name: field}))
            temporary.replace(path)
        except Exception as error:  # best effort: the meteogram downloads what is missing
            self.emit({"event": "grib_spool_failed", "cycle": cycle, "hour": hour, "error": type(error).__name__})

    def take(self, model, cycle, hour, directory):
        """The file with everything kept so far for a lead, or None. A later try of the lead sends it all again:
        the coordinator adds only what is new. The name follows the content, so no file changes once made."""
        try:
            entries = {}
            for valid in bundle_hours(model, cycle, hour):
                for path in sorted(self._directory(model, cycle, valid).glob("*.npz")):
                    entries.update({f"{valid:03}|{name}": field for name, field in decode(path.read_bytes()).items()})
            if not entries:
                return None
            blob = encode(entries)
            path = Path(directory)/f"fields-{hashlib.sha256(blob).hexdigest()[:16]}.npz"
            path.write_bytes(blob)
            return {"path": str(path), "count": len(entries)}
        except Exception as error:
            self.emit({"event": "grib_spool_failed", "model": model, "cycle": cycle, "hour": hour,
                       "error": type(error).__name__})
            return None


def bundle_hours(model, cycle, hour):
    """The hours a lead hands over: its own and those after the lead before it (the ECMWF rain and snow steps)."""
    from .sources import forecast_hours
    earlier = [lead for lead in forecast_hours(model, cycle) if lead < hour]
    return range(max(earlier)+1 if earlier else hour, hour+1)


def read_bundle(blob, model, cycle, hour):
    """{hour: {entry id: Decoded}} of a helper's file, checked: nothing but this lead's fields reaches the stage."""
    hours, result = bundle_hours(model, cycle, hour), {}
    south, north, west, east = BOX
    for name, field in decode(blob).items():
        valid, _, entry = name.partition("|")
        path, key = entry.partition("|")[0], entry.rpartition("|")[2]
        latitude, longitude = field.latitude, field.longitude
        if (not valid.isdigit() or int(valid) not in hours or entry.count("|") != 2 or model_of(path) != model
                or not wanted(key) or field.values.dtype != np.float32 or not latitude.size or not longitude.size
                or field.values.shape != (latitude.size, longitude.size)
                or not (np.diff(latitude) > 0).all() or not (np.diff(longitude) > 0).all()
                or latitude[0] < south-.01 or latitude[-1] > north+.01
                or longitude[0] < west-.01 or longitude[-1] > east+.01):
            raise ValueError("Unexpected field from the helper")
        result.setdefault(int(valid), {})[entry] = field
    return result


class Reader:
    """Meteogram side: ``lookup`` returns a staged Decoded or None; objects are read once per process
    (a missing one is asked again after ``retry_seconds``)."""

    def __init__(self, get, *, clock=time.monotonic, retry_seconds=60.0):
        self.get, self.clock, self.retry_seconds = get, clock, retry_seconds
        self.objects, self.lock = {}, threading.Lock()
        self.hits = self.misses = 0

    def load(self, model, cycle, hour):
        key = (model, cycle, int(hour))
        with self.lock:
            cached = self.objects.get(key)
            if cached is not None and (cached[1] is not None or self.clock() - cached[0] < self.retry_seconds):
                return cached[1]
        try:
            blob = self.get(object_key(model, cycle, hour))
            entries = decode(blob) if blob else None
        except Exception:
            entries = None
        with self.lock:
            self.objects[key] = (self.clock(), entries)
        return entries

    def staged(self, model, cycle, hour):
        """True when the charts have staged anything for this hour."""
        return bool(self.load(model, cycle, hour))

    def lookup(self, url, byte_range, cycle, hour, key, count=True):
        path = relative(url)
        model = path and model_of(path)
        if not model or not wanted(key):
            return None
        entries = self.load(model, cycle, hour)
        field = entries.get(entry_id(path, byte_range, key)) if entries else None
        with self.lock:
            if not count:
                pass
            elif field is None:
                self.misses += 1
            else:
                self.hits += 1
        return field

    def forget(self, model, cycle, hour):
        with self.lock:
            self.objects.pop((model, cycle, int(hour)), None)


RECORDER = None
READER = None
SPOOL = None
SPOOL_ENV = "PUBLIC_CHARTS_GRIB_SPOOL"     # set by the compute helper: the directory of its Spool


def spool_from_env(env=None):
    """The helper's worker processes: keep the fields on disk when there is no recorder."""
    global SPOOL
    env = os.environ if env is None else env
    SPOOL = Spool(env[SPOOL_ENV]) if env.get(SPOOL_ENV) and enabled(env) else None
    return SPOOL


def sink():
    """Where the charts put what they decode: the recorder, the helper's spool, or None."""
    return RECORDER if RECORDER is not None else SPOOL


def held(url, byte_range, cycle, hour, key):
    """True when ``decode_message`` will take this field from the stage, not from its source."""
    return READER is not None and READER.lookup(url, byte_range, cycle, hour, key, count=False) is not None


def _inside(bounds, box=BOX):
    south, north, west, east = bounds
    return box[0] <= south and north <= box[1] and box[2] <= west and east <= box[3]


def icon_wanted(parameter, level):
    if level is None:
        return parameter in ICON_PARAMETERS
    return parameter in ICON_PRESSURE and int(level) in LEVELS or parameter in ("U", "V") and int(level) in TOP_LEVELS


def icon_record(url, cycle, hour, parameter, level, decoded):
    """Chart side: keep the BOX part of a remapped ICON field (only chart-domain remaps cover BOX)."""
    target = sink()
    if target is None or not icon_wanted(parameter, level):
        return
    target.add(url, None, cycle, hour, ICON_KEY, decoded)


def icon_lookup(url, cycle, hour, parameter, level, bounds):
    """Meteogram/verification side: the staged field cut to ``bounds``, or None."""
    if READER is None or not icon_wanted(parameter, level) or not _inside(bounds):
        return None
    field = READER.lookup(url, None, cycle, hour, ICON_KEY)
    if field is None:
        return None
    try:
        return crop(field, bounds)
    except ValueError:
        return None


def recorder_from_env(env=None):
    """The chart processes' recorder, when R2 is configured and staging is on (else None)."""
    global RECORDER
    if RECORDER is None:
        RECORDER = new_recorder(env)
    return RECORDER


def new_recorder(env=None):
    """A recorder of its own (the coordinator stages what the helper sends), or None as above."""
    env = os.environ if env is None else env
    if not enabled(env):
        return None
    if not all(env.get("PUBLIC_CHARTS_R2_" + name) for name in ("ACCOUNT_ID", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "BUCKET")):
        return None
    from . import r2
    from .meteogram.collector import R2Storage
    return Recorder(R2Storage(r2.client_from_env(env)))


def flush():
    if RECORDER is not None:
        RECORDER.flush()


def ukmo_record(url, cycle, hour, arrays, meta):
    """Chart side: keep the BOX part of a UKMO region read (every value and flag array of the file)."""
    target = sink()
    if target is None:
        return
    from .sources import Decoded
    latitude, longitude = arrays["latitude"], arrays["longitude"]
    info = {key: meta.get(key) for key in ("url", "variable", "attrs", "bounds_seconds")}
    for name, values in arrays.items():
        if name in ("latitude", "longitude"):
            continue
        target.add(url, None, cycle, hour, f"{UKMO_KEY}:{name}",
                   Decoded(values, latitude, longitude, {"ukmo_meta": json.dumps(info)}))


def ukmo_lookup(url, cycle, hour, token, levels, bounds):
    """Meteogram side: (arrays, meta) as ``ukmo.NativeReader.download`` returns them, or None."""
    if READER is None or tuple(bounds) != BOX:
        return None
    names = [f"value_{level}" for level in levels] + [f"flag_{level}" for level in levels] if levels else ["value"]
    fields = [READER.lookup(url, None, cycle, hour, f"{UKMO_KEY}:{name}") for name in names]
    if any(field is None for field in fields):
        return None
    try:
        fields = [crop(field, BOX) for field in fields]
    except ValueError:
        return None
    first = fields[0]
    if any(not (np.array_equal(field.latitude, first.latitude) and np.array_equal(field.longitude, first.longitude))
           for field in fields):
        return None
    arrays = {"latitude": np.asarray(first.latitude, dtype=np.float64),
              "longitude": np.asarray(first.longitude, dtype=np.float64)}
    for name, field in zip(names, fields):
        arrays[name] = np.asarray(field.values, dtype=np.int8 if name.startswith("flag") else np.float64)
    info = json.loads(first.metadata["ukmo_meta"])
    meta = {**info, "cycle": cycle, "hour": hour, "token": token, "levels": list(levels), "bounds": list(BOX),
            "longitude_version": 1, "staged": True}
    return arrays, meta
