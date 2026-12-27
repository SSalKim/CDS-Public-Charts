"""ECMWF IFS 00/12 UTC chart inputs from KMA APIHUB files (user decision 12-18).

The files are the ECMWF open data at the same resolution (checked 12-17 at +66 h and +360 h) but are
published earlier and progressively: on 2026121800 h252 arrived 16:00 KST and h360 16:36 KST, while
the open data mirror posts the whole run at once (~16:34 KST for 0.25 deg).

    nwp_file_down.php?file=/ARCV/GRIB/MODL/ECMW/T127/{YYYYMM}/{DDHH}/{stem}_h{HHH}.{cycle}00.{gb1|gb2}

* ``nhem``  e025_v025_hfp_nhem (0.25 deg, 0-90N, GRIB1, ~165 MB): the base grid of every drawn lead
  (252-360 h, both maps), and the window rainfall's earlier step.
* ``asia``  e010_v025_hfp_asia (0.1 deg, 20-55N 95-155E, GRIB1, ~67 MB): the Korea-only cumulative
  diagnostics (total rain, winter snow steps), kept only over ``KOREA``.
* ext ``..._hfp_ext_{nhem|asia}`` (GRIB2, 1.5-4 MB): precipitation type, used only without ``sf``.

Leads are hourly to 90 h, 3-hourly to 144 h and 6-hourly to 360 h. There is no HTTP Range, so a file
is downloaded whole. One download at a time per machine (``_serial``): on 12-18 three parallel streams
dropped to 0.1-0.5 MB/s each and broke (ChunkedEncodingError, 504) while one alone ran at 5-16 MB/s.

Differences from the open data handled here:
* ``tp``/``sf`` are run totals (m) encoded as GRIB1 instant fields: returned as accumulations from 0 h.
* No specific humidity: q from ``r`` with the IFS mixed-phase saturation (``specific_humidity``).
* No orography or land-sea mask: both from open data step 0 of this or an earlier cycle (invariant).

The auth key never reaches a log, a record, an exception or a cache name.

The order of sources (user decision 12-23). ``use(model, cycle, root)`` decides the base grid of a lead
and ``korea(model, cycle, root)`` its Korea map:

* Base (0.25 deg, Asia map): APIHUB nhem, then the open data's 0.25 deg. A hard failure, or no file
  ``FALLBACK_AFTER`` the cycle, marks the lead (``fallback``) so its retries use open data under their own
  cache names (``tag``).
* ``policy.ECMWF_OPEN_CYCLES`` never ask APIHUB: the base is the open data's 0.25 deg, and so is
  the Korea map of the leads only we draw until its 0.1 deg is out (``FINE_AFTER``); then they are drawn again.
* Korea map (0.1 deg): APIHUB asia (staged by the ingest, else downloaded), then from ``FINE_AFTER`` on the
  open data's 0.1 deg, and only after ``FINE_UNTIL`` the 0.25 deg base (``coarse``). Leads KMA draws too
  (policy.korea_staged) never go down to 0.25 deg. The two 0.1 deg sources hold the same grid and values
  (12-23: +48 h and +252 h equal within GRIB packing), so the steps of one chain may come from either.
"""
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from statistics import median
import tempfile
import threading
import time

import numpy as np
import requests

from . import apihub_aux, policy

BASE = "https://apihub-pub.kma.go.kr/api/typ06/url/nwp_file_down.php"
STEMS = {"nhem": ("e025_v025_hfp_nhem", "e025_v025_hfp_ext_nhem"),
         "asia": ("e010_v025_hfp_asia", "e010_v025_hfp_ext_asia")}
# (south, north, west, east, step) of the returned grids; nhem is cropped like every chart source
# (sources.BOUNDS), asia only around Korea (extended_sources.regional is 29-45N, 115-138E).
AXES = {"nhem": (0., 85., 20., 220., .25), "asia": (28., 46., 114., 139., .1)}
KOREA = AXES["asia"][:4]
ENV_SWITCH = "ECMWF_APIHUB"
DIRECTORY = "apihub-ecmwf"
TAG = "ecmwf-kma"
ATTEMPTS = 4
MAX_BYTES = 400 * 1024 * 1024
# A transfer that trickles is cut and started again (12-21 00Z: nhem h240 took 42 min in two attempts that
# each ended in ChunkedEncodingError, h300 15 min; a fresh request usually takes 10-30 s). There is no HTTP
# Range, so a cut gives up what has arrived: after SLOW_AFTER_SECONDS below MIN_BYTES_PER_SECOND every attempt
# but the last (the ingest cuts that one too and takes other files first) is cut only when the rest, at its own
# rate, would take RESTART_GAIN times as long as the whole file at the usual rate, the median of this process's
# last transfers (12-24 12Z: APIHUB was slow for everyone and cuts threw away files that were nearly there), and
# more than RESTART_SECONDS, since a new request is not always a fast one. READ_TIMEOUT bounds a silent connection.
# 12-23/24, 480 files: 457 took under 60 s, usually ~10, and those cut once at 60 s were complete at 72-91 s.
# "Its own rate" is that of the last RECENT_SECONDS: by the average since the start, a transfer that began fast
# and then trickled always looked nearly done (12-25 00Z: nhem h336 ran 258 s uncut).
SLOW_AFTER_SECONDS = 25.0
MIN_BYTES_PER_SECOND = 2 * 1024 * 1024
RESTART_GAIN = 2.0
RESTART_SECONDS = 30.0
RECENT_SECONDS = 15.0
FILE_BYTES = {"asia": 68_000_000, "nhem": 166_000_000}   # measured 12-23/24; an unknown size counts as the largest
RATE_SAMPLE_BYTES = 1 << 20      # "not exist" answers are no transfers
RATE_SAMPLES = 3                 # before that MIN_BYTES_PER_SECOND counts as the usual rate
_rates = deque(maxlen=5)         # bytes/s of the last complete transfers
READ_TIMEOUT = 30
CHUNK_BYTES = 1 << 16            # small, so that a trickle reaches check_rate every few seconds
STAGE_CHECK_SECONDS = 10.0       # a download, or the wait for one, looks this often whether the ingest has the file
# Without the file this long after the cycle (open data 0.25 is out ~7.5 h after it), use open data.
FALLBACK_AFTER = timedelta(hours=9)
# The open data's 0.1 deg files are out ~9 h 34 min after the cycle (12-22 00Z). Without them either by
# FINE_UNTIL, the Korea map of a lead only we draw is cut from the 0.25 deg base.
FINE_AFTER = timedelta(hours=9, minutes=30)
FINE_UNTIL = timedelta(hours=11)
STATIC_LOOKBACK = 5
SURFACE = {"msl": "pressure_msl", "sp": "surface_pressure", "2t": "temperature_2m", "2d": "dewpoint_2m",
           "10u": "wind_u_10m", "10v": "wind_v_10m", "tcwv": "precipitable_water"}
TOTALS = {"tp": "precipitation", "sf": "snowfall_water_equivalent"}
UPPER = {"gh": "geopotential", "t": "temperature", "u": "wind_u", "v": "wind_v", "r": "relative_humidity"}
# 1000 hPa height/temperature are read by the winter thickness charts (extended_sources).
LEVELS = (200, 300, 500, 700, 850, 925, 1000)
HUMIDITY_LEVELS = (700, 850, 925)
STATIC = frozenset({"terrain_height", "land_mask"})

_thread_lock = threading.Lock()


class ApihubError(RuntimeError):
    """A hard APIHUB failure; the message never holds the request URL or key."""


class SlowTransfer(requests.ConnectionError):
    """The transfer fell below MIN_BYTES_PER_SECOND for SLOW_AFTER_SECONDS: cut it and ask again."""


class Staged(Exception):
    """The ingest staged the file while it was being downloaded here, or waited for: ``fields``."""

    def __init__(self, fields):
        super().__init__("staged by the ingest")
        self.fields = fields


def note_rate(size, started):
    """Remember how fast a transfer went, for ``check_rate``."""
    elapsed = time.monotonic() - started
    if size >= RATE_SAMPLE_BYTES and elapsed > 0:
        _rates.append(size / elapsed)


def check_rate(size, started, *, guard=True, total=None, after=None, marks=None):
    """Raise SlowTransfer when an attempt that may be cut (``guard``) is trickling and asking again for its
    ``total`` bytes is clearly the faster way to the whole file. ``after``: seconds before it is judged, instead
    of SLOW_AFTER_SECONDS. ``marks``: the attempt's own list, kept here to measure its recent rate."""
    now = time.monotonic()
    elapsed = now - started
    rate = size / elapsed if elapsed > 0 else float("inf")
    if marks is not None:
        if not marks or now - marks[-1][0] >= 1:
            marks.append((now, size))
        while len(marks) > 1 and now - marks[1][0] >= RECENT_SECONDS:
            del marks[0]
        if now - marks[0][0] >= RECENT_SECONDS:
            rate = (size - marks[0][1]) / (now - marks[0][0])
    if not guard or elapsed < (after or SLOW_AFTER_SECONDS) or rate >= MIN_BYTES_PER_SECOND:
        return
    total = total or max(FILE_BYTES.values())
    usual = median(_rates) if len(_rates) >= RATE_SAMPLES else MIN_BYTES_PER_SECOND
    if total - size <= rate * max(RESTART_GAIN * total / usual, RESTART_SECONDS):
        return
    raise SlowTransfer(f"{size / 1048576:.0f} MB in {elapsed:.0f} s")


def auth_key():
    """The key to use first, or None."""
    return next(iter(apihub_aux.pub_keys()), None)


def enabled():
    return (os.environ.get(ENV_SWITCH) or "").strip().lower() in {"1", "true", "on", "yes"}


def _directory(root):
    return Path(root) / DIRECTORY


# The decoded files are shared by every lead on this machine (12-22): each lead's 12 h window needs the
# file of the lead 12 h earlier, which the previous lead had already downloaded into its own workspace
# (12-21 12Z: 23 nhem downloads for 11 leads). The chart workers set SHARED_ENV to one directory under the
# run's work area; without it each client keeps its own cache, as before. The download lock lives there
# too, so "one APIHUB download at a time" holds across the machine's leads, as intended (12-18).
SHARED_ENV = "APIHUB_ECMWF_CACHE"
STAGE_ONLY = "stage-only"
SHARED_MAX_BYTES = 3 * 1024 ** 3


def cache_directory(client):
    shared = (os.environ.get(SHARED_ENV) or "").strip()
    return Path(shared) if shared else _directory(client.root)


def _trim(directory, keep, max_bytes=None):
    """Drop the oldest decoded files of a shared cache above ``max_bytes`` (never ``keep``)."""
    if not (os.environ.get(SHARED_ENV) or "").strip():
        return
    limit = SHARED_MAX_BYTES if max_bytes is None else max_bytes
    entries = []
    for path in Path(directory).glob("*/*.npz"):
        try:
            entries.append((path.stat().st_mtime, path.stat().st_size, path))
        except OSError:
            continue
    total = sum(size for _, size, _ in entries)
    for _, size, path in sorted(entries):
        if total <= limit:
            break
        if path == keep:
            continue
        path.with_suffix(".json").unlink(missing_ok=True)   # unreadable first, so no reader sees half a pair
        path.unlink(missing_ok=True)
        total -= size


def covers(model, cycle):
    """An ECMWF 00/12 UTC cycle with the switch on and the key set."""
    return model == "ecmwf" and cycle[8:] in ("00", "12") and enabled() and bool(auth_key())


def use(model, cycle, root=None):
    """True when this lead's base comes from APIHUB (``covers``, no fallback, not left to the open data)."""
    return (covers(model, cycle) and cycle not in policy.ECMWF_OPEN_CYCLES
            and (root is None or not (_directory(root) / f"fallback-{cycle}").exists()))


def korea(model, cycle, root=None):
    """True when this lead's Korea map is drawn from 0.1 deg fields, whichever source has them. A cycle left to the
    open data starts with the 0.25 deg ones, which are out 2 h earlier (policy.finer_korea_is_out)."""
    if cycle in policy.ECMWF_OPEN_CYCLES and age(cycle) < FINE_AFTER:
        return False
    return covers(model, cycle) and (root is None or not (_directory(root) / f"coarse-{cycle}").exists())


def age(cycle, now=None):
    return (now or datetime.now(timezone.utc)) - datetime.strptime(cycle, "%Y%m%d%H").replace(tzinfo=timezone.utc)


def is_stage_only(root):
    return (_directory(root) / STAGE_ONLY).exists()


def stage_only(root):
    """Mark a lead workspace: its fields come from the ingest's staged files, never from an APIHUB download here.
    The Korea-only leads (policy.korea_staged) repeat what KMA already shows, so they are not worth 68 MB each."""
    directory = _directory(Path(root) / "grib-cache")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / STAGE_ONLY).touch()


def tag(model, cycle, root=None):
    """Cache name of a lead's base fields, so the two ECMWF sources never mix."""
    return TAG if use(model, cycle, root) else model


def korea_tag(model, cycle, root=None):
    """Cache name of the Korea map's fields and checkpoints: 0.1 deg ones never mix with 0.25 deg ones."""
    return TAG if korea(model, cycle, root) else model


def fallback(root, cycle, reason):
    _mark(root, f"fallback-{cycle}", reason)
    print(json.dumps({"event": "apihub_ecmwf_fallback", "cycle": cycle, "reason": reason}), flush=True)


def _mark(root, name, reason):
    directory = _directory(root)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(reason, encoding="utf-8")


def file_path(grid, cycle, hour, *, ext=False):
    stem = STEMS[grid][1 if ext else 0]
    return (f"/ARCV/GRIB/MODL/ECMW/T127/{cycle[:6]}/{cycle[6:10]}/"
            f"{stem}_h{hour:03}.{cycle}00.{'gb2' if ext else 'gb1'}")


def axes(grid):
    south, north, west, east, step = AXES[grid]
    count = lambda low, high: int(round((high - low) / step)) + 1
    return (np.round(south + step * np.arange(count(south, north)), 6),
            np.round(west + step * np.arange(count(west, east)), 6))


def _indices(values, wanted):
    """Positions of ``wanted`` coordinates in ``values`` (to 0.001 deg)."""
    keys = np.rint(np.asarray(values, dtype=np.float64) * 1000).astype(np.int64)
    targets = np.rint(np.asarray(wanted, dtype=np.float64) * 1000).astype(np.int64)
    order = np.argsort(keys)
    found = order[np.searchsorted(keys, targets, sorter=order).clip(0, len(keys) - 1)]
    if not np.array_equal(keys[found], targets):
        raise ApihubError("Source grid does not hold the expected APIHUB grid points")
    return found


def on_grid(field, grid):
    """``field`` on the canonical ``axes(grid)`` (exact arrays, so every source compares equal)."""
    from .sources import Decoded
    lat, lon = axes(grid)
    rows, columns = _indices(field.latitude, lat), _indices(field.longitude, lon)
    return Decoded(np.ascontiguousarray(field.values[np.ix_(rows, columns)]), lat, lon, dict(field.metadata))


def saturation_pressure(temperature):
    """IFS saturation vapour pressure (Pa): water above 0 C, ice below -23 C, quadratic mix between."""
    t = np.asarray(temperature, dtype=np.float64)
    water = 611.21 * np.exp(17.502 * (t - 273.16) / (t - 32.19))
    ice = 611.21 * np.exp(22.587 * (t - 273.16) / (t + .7))
    alpha = np.clip((t - 250.16) / (273.16 - 250.16), 0, 1) ** 2
    return alpha * water + (1 - alpha) * ice


def specific_humidity(relative_humidity, temperature, pressure_pa):
    """q (kg/kg) from IFS relative humidity (%), the inverse of the IFS post-processing definition."""
    epsilon = 287.0597 / 461.5250
    vapour = np.clip(np.asarray(relative_humidity, dtype=np.float64), 0, None) / 100 * saturation_pressure(temperature)
    vapour = np.minimum(vapour, .5 * pressure_pa)
    return (epsilon * vapour / (pressure_pa - (1 - epsilon) * vapour)).astype(np.float32)


@contextmanager
def _serial(directory, deadline, waiting=None):
    """One APIHUB download at a time across this machine's processes and threads. ``waiting`` is called while
    another one runs and may raise."""
    directory.mkdir(parents=True, exist_ok=True)
    with _thread_lock, (directory / ".download.lock").open("a+b") as handle:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if deadline is not None and time.monotonic() >= deadline:
                    from .sources import SourceDeferred
                    raise SourceDeferred("apihub_download_queue") from None
                if waiting is not None:
                    waiting()
                time.sleep(.5)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_UN)


class Files:
    """Downloads, decodes once and caches (as small npz) the fields of one APIHUB file."""

    def __init__(self, client, *, sleep=None, now=lambda: datetime.now(timezone.utc)):
        self.client, self.now = client, now
        self.sleep = sleep or (lambda seconds: time.sleep(seconds))
        self.directory = cache_directory(client)
        self._look_at = 0.0     # monotonic time of the next look at the stage (``_leave_if_staged``)

    def _cache(self, grid, cycle, hour, ext):
        return self.directory / cycle / f"{grid}{'-ext' if ext else ''}-{hour:03}.npz"

    def fields(self, grid, cycle, hour, *, ext=False):
        path = self._cache(grid, cycle, hour, ext)
        cached = self._load(path)
        if cached is not None:
            self.client.hits += 1
            return cached
        staged = self._staged(grid, cycle, hour, ext)
        if staged is not None:
            self._save(path, staged)
            _trim(self.directory, path)
            return staged
        if is_stage_only(self.client.root):
            from .sources import NotReady
            raise NotReady(f"ECMWF {grid} {cycle} +{hour}h is not staged; this lead does not download it")
        look = lambda: self._leave_if_staged(grid, cycle, hour, ext)
        try:
            with _serial(self.directory, self.client.deadline, look):
                cached = self._load(path)
                if cached is not None:
                    return cached
                raw = self._download(grid, cycle, hour, ext)
                try:
                    fields = (decode_ext if ext else decode)(raw, grid, cycle, hour)
                finally:
                    raw.unlink(missing_ok=True)
                self._save(path, fields)
        except Staged as staged:
            fields = staged.fields
            print(json.dumps({"event": "ecmwf_stage_hit", "cycle": cycle, "hour": hour, "grid": grid,
                              "instead_of_download": True}), flush=True)
            self._save(path, fields)
        _trim(self.directory, path)
        return fields

    def _leave_if_staged(self, grid, cycle, hour, ext=False):
        """Raise ``Staged`` once the ingest has this file: it may get it after this run stopped waiting for it
        (12-25 00Z: nhem h288 was staged 3 min after this download began, which then took 14 min more)."""
        reader = getattr(self.client, "_stage_reader", None)
        now = time.monotonic()
        if ext or reader is None or now < self._look_at:
            return
        self._look_at = now + STAGE_CHECK_SECONDS
        try:
            fields = reader.fields(grid, cycle, hour) if reader.staged(grid, cycle, hour) else None
        except Exception:   # listed but not readable: this download goes on
            return
        if fields is not None:
            raise Staged(fields)

    def _staged(self, grid, cycle, hour, ext):
        """The fields the ECMWF ingest job already decoded (ecmwf_stage), if staged. A lead the ingest is
        still fetching raises NotReady; any other miss means download it here."""
        from . import ecmwf_stage
        staged = ecmwf_stage.chart_lead(hour) if grid == "asia" else hour in ecmwf_stage.NHEM_LEADS
        if ext or not staged or os.environ.get("ECMWF_STAGE") == "off":
            return None
        try:
            from . import r2
            reader = getattr(self.client, "_stage_reader", None)
            if reader is None:
                reader = self.client._stage_reader = ecmwf_stage.StageReader(
                    ecmwf_stage.public_get(r2.PUBLIC_BASE), stall_seconds=ecmwf_stage.STALL_SECONDS)
            fields = reader.fields(grid, cycle, hour)
        except Exception as error:
            from .sources import NotReady
            if isinstance(error, NotReady):
                raise
            return None
        if fields is not None:
            print(json.dumps({"event": "ecmwf_stage_hit", "cycle": cycle, "hour": hour, "grid": grid}), flush=True)
        return fields

    @staticmethod
    def _load(path):
        from .sources import Decoded
        meta_path = path.with_suffix(".json")
        if not path.exists() or not meta_path.exists():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if hashlib.sha256(path.read_bytes()).hexdigest() != meta["sha256"]:
                return None
            with np.load(path, allow_pickle=False) as archive:
                lat, lon = archive["latitude"], archive["longitude"]
                return {key: Decoded(archive[key], lat, lon, meta["fields"][key]) for key in meta["fields"]}
        except (OSError, ValueError, KeyError):
            return None

    @staticmethod
    def _save(path, fields):
        from . import npz
        from .sources import atomic_json
        path.parent.mkdir(parents=True, exist_ok=True)
        reference = next(iter(fields.values()))
        # Leads share the directory: own temporary names, and a reader checks the hash of the pair.
        temporary = path.with_suffix(f".{os.getpid()}-{threading.get_ident()}.tmp")
        with temporary.open("wb") as stream:
            npz.save(stream, latitude=reference.latitude, longitude=reference.longitude,
                     **{key: field.values for key, field in fields.items()})
        temporary.replace(path)
        atomic_json(path.with_suffix(".json"), {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                                "fields": {key: field.metadata for key, field in fields.items()}})


    def _download(self, grid, cycle, hour, ext):
        from .sources import NotReady, SourceDeferred
        keys = apihub_aux.pub_keys()
        if not keys:
            raise ApihubError("KMA_APIHUB_AUTH_KEY is not set")
        get = lambda key: self.client.session.get(BASE, params={"file": path, "authKey": key}, stream=True,
                                                  timeout=(10, READ_TIMEOUT))
        down = self.directory / f"down-{cycle}"
        if down.exists():
            raise SourceDeferred("apihub_down")   # another lead of this run waited for it in vain
        path = file_path(grid, cycle, hour, ext=ext)
        handle, name = tempfile.mkstemp(suffix=".grb", dir=self.directory)
        os.close(handle)
        target = Path(name)
        context = {**self.client.context, "source_host": "apihub-pub.kma.go.kr", "grid": grid, "ext": ext}
        started = time.monotonic()
        try:
            for attempt in range(ATTEMPTS):
                self._leave_if_staged(grid, cycle, hour, ext)
                try:
                    attempt_started, marks = time.monotonic(), []
                    with apihub_aux.ask(get, keys) as response:
                        self.client.requests += 1
                        status = response.status_code
                        if status in (429, 500, 502, 503, 504):
                            raise requests.ConnectionError(f"HTTP {status}")
                        if status != 200:
                            raise ApihubError(f"APIHUB HTTP {status}")
                        size, head = 0, b""
                        with target.open("wb") as stream:
                            for chunk in response.iter_content(CHUNK_BYTES):
                                if len(head) < 200:
                                    head += chunk[:200 - len(head)]
                                size += len(chunk)
                                if size > MAX_BYTES:
                                    raise ApihubError("APIHUB file larger than expected")
                                stream.write(chunk)
                                check_rate(size, attempt_started, guard=attempt < ATTEMPTS - 1,
                                           total=None if ext else FILE_BYTES.get(grid), marks=marks)
                                self._leave_if_staged(grid, cycle, hour, ext)
                    note_rate(size, attempt_started)
                    break
                except requests.RequestException as error:
                    print(json.dumps({"event": "apihub_ecmwf_retry", **context, "attempt": attempt + 1,
                                      "error": type(error).__name__}), flush=True)
                    if attempt == ATTEMPTS - 1:
                        if age(cycle, self.now()) > FALLBACK_AFTER:
                            down.touch()   # the other sources are out: ask APIHUB no more in this run
                        raise SourceDeferred(f"apihub_{type(error).__name__}") from None
                    self.sleep(5 * (attempt + 1))
            if head[:4] != b"GRIB":
                text = apihub_aux.hide(head.decode("euc-kr", errors="replace"), apihub_aux.pub_keys())
                if "not exist" in text:
                    if grid == "nhem" and age(cycle, self.now()) > FALLBACK_AFTER:
                        fallback(self.client.root, cycle, f"{grid} +{hour}h not published after {FALLBACK_AFTER}")
                    raise NotReady(f"APIHUB ECMWF {grid} {cycle} +{hour}h is not published yet")
                raise ApihubError(f"APIHUB answered text: {' '.join(text.split())[:120]}")
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        self.client.bytes += size
        observed = datetime.now(timezone.utc).isoformat()
        self.client.records.append({"source": "kma-apihub", "file": path, "bytes": size, "observed_at": observed})
        print(json.dumps({"event": "source_received", **context, "kind": "apihub_file", "observed_at": observed,
                          "bytes": size, "seconds": round(time.monotonic() - started, 3)}), flush=True)
        return target


def _messages(path):
    import eccodes as ec
    with open(path, "rb") as stream:
        while True:
            handle = ec.codes_grib_new_from_file(stream)
            if handle is None:
                return
            try:
                level_type = ec.codes_get(handle, "typeOfLevel")
                level = int(ec.codes_get(handle, "level"))
                yield ec.codes_get(handle, "shortName"), level_type, level, ec.codes_get_message(handle)
            finally:
                ec.codes_release(handle)


def decode(path, grid, cycle, hour):
    """{chart key: Decoded} of one gb1 file, in the open-data conventions ``sources.decode`` returns."""
    from .sources import decode as decode_message
    fields, humidity = {}, {}
    for short, level_type, level, message in _messages(path):
        if level_type == "isobaricInhPa":
            if short not in UPPER or level not in LEVELS or (short == "r" and level not in HUMIDITY_LEVELS):
                continue
            key = f"{UPPER[short]}_{level}"
        elif level_type == "surface" and short in SURFACE:
            key = SURFACE[short]
        elif level_type == "surface" and short in TOTALS:
            key = TOTALS[short]
        else:
            continue
        if key in fields or key in humidity:
            continue
        if short in TOTALS:
            # A run total encoded as an instant field: decode raw, then label it like the open data.
            raw = decode_message(message, cycle, hour, "apihub_total")
            unit = str(raw.metadata.get("units"))
            if unit not in ("m", "m of water equivalent"):
                raise ApihubError(f"Unexpected {short} unit {unit}")
            meta = {**raw.metadata, "startStep": 0, "endStep": hour, "stepType": "accum", "units": "mm",
                    "packing_error": float(raw.metadata.get("packingError") or 0) * 1000,
                    "source_note": "APIHUB run total (instant-coded)"}
            field = type(raw)(np.maximum(raw.values * 1000, 0).astype(np.float32), raw.latitude, raw.longitude, meta)
        else:
            field = decode_message(message, cycle, hour, key)
        field = on_grid(field, grid)
        field.metadata["source"] = "kma-apihub"
        (humidity if short == "r" else fields)[key] = field
    for level in HUMIDITY_LEVELS:
        rh, temperature = humidity.get(f"relative_humidity_{level}"), fields.get(f"temperature_{level}")
        if rh is not None and temperature is not None:
            fields[f"specific_humidity_{level}"] = type(rh)(
                specific_humidity(rh.values, temperature.values, level * 100.), rh.latitude, rh.longitude,
                {**rh.metadata, "derived_from": "IFS relative humidity (mixed phase)", "units": "kg kg**-1"})
    if not fields:
        raise ApihubError("APIHUB file held no chart fields")
    return fields


def decode_ext(path, grid, cycle, hour):
    from .sources import decode as decode_message
    for short, _, _, message in _messages(path):
        if short == "ptype":
            field = on_grid(decode_message(message, cycle, hour, "precipitation_type"), grid)
            field.metadata["source"] = "kma-apihub ext"
            return {"precipitation_type": field}
    raise ApihubError("APIHUB ext file has no ptype")


def static_fields(client, cycle, wanted, grid):
    """Orography and land-sea mask from open data step 0 (0.25 deg for nhem, 0.1 deg sfc for asia),
    of this cycle or up to ``STATIC_LOOKBACK`` earlier 6-hourly cycles, on ``axes(grid)``."""
    from .sources import ECMWF_BASES, NotReady, Provider
    files = Files(client)
    cache = files.directory / f"static-{grid}.npz"
    cached = files._load(cache)
    if cached is not None and wanted <= cached.keys():
        return {key: cached[key] for key in wanted}
    provider = Provider("ecmwf", client, apihub=False)
    start = datetime.strptime(cycle, "%Y%m%d%H")
    error = None
    for back in range(STATIC_LOOKBACK):
        source = (start - timedelta(hours=6 * back)).strftime("%Y%m%d%H")
        folder = "0p25" if grid == "nhem" else "0p1"
        suffix = "" if grid == "nhem" else "-sfc"
        relative = f"{source[:8]}/{source[8:]}z/ifs/{folder}/oper/{source}0000-0h-oper-fc{suffix}.grib2"
        try:
            fields = provider._mirrors([f"{base}/{relative}" for base in ECMWF_BASES],
                                       lambda url: provider._ecmwf_file(url, source, 0, set(STATIC)))
        except NotReady as missing:
            error = missing
            continue
        fields = {key: on_grid(field, grid) for key, field in fields.items()}
        for field in fields.values():
            field.metadata["static_cycle"] = source
        files._save(cache, fields)
        return {key: fields[key] for key in wanted}
    raise error


def fetch(client, cycle, hour, wanted, grid):
    """``Provider.fetch`` for an APIHUB cycle: the open-data keys ``wanted`` on ``axes(grid)``."""
    wanted = set(wanted)
    if grid == "nhem":
        return base_fields(client, cycle, hour, wanted)
    result = static_fields(client, cycle, wanted & STATIC, grid) if wanted & STATIC else {}
    if wanted - STATIC:
        result.update(korea_fields(client, cycle, hour, wanted - STATIC))
    return result


def base_fields(client, cycle, hour, wanted):
    from .sources import NotReady, SourceDeferred
    try:
        result = static_fields(client, cycle, wanted & STATIC, "nhem") if wanted & STATIC else {}
        return {**result, **file_fields(client, cycle, hour, wanted - STATIC, "nhem")}
    except SourceDeferred as error:
        if age(cycle) > FALLBACK_AFTER and error.reason.startswith("apihub_") and error.reason != "apihub_download_queue":
            fallback(client.root, cycle, f"nhem +{hour}h: {error.reason}")
        raise
    except NotReady:
        raise
    except Exception as error:
        # A hard failure (bad file, decode, permission): this cycle's retries use open data instead.
        fallback(client.root, cycle, f"{type(error).__name__}: {str(error)[:160]}")
        raise NotReady("APIHUB ECMWF failed; this cycle falls back to open data") from None


def korea_fields(client, cycle, hour, wanted):
    """0.1 deg fields over Korea: APIHUB's asia file, then the open data, then none (``coarse``)."""
    from .sources import NotReady, Provider, SnowfallUnavailable, SourceDeferred
    # Later fields of this lead take the same way without asking for the file again.
    skip = _directory(client.root) / f"asia-skip-{cycle}-{hour:03}"
    try:
        if skip.exists() or cycle in policy.ECMWF_OPEN_CYCLES:
            raise NotReady("APIHUB ECMWF asia file is not used for this lead")
        return file_fields(client, cycle, hour, wanted, "asia")
    except SnowfallUnavailable:
        raise
    except (NotReady, SourceDeferred) as error:
        missing = error
    except Exception as error:
        print(json.dumps({"event": "apihub_ecmwf_korea_failed", "cycle": cycle, "hour": hour,
                          "error": type(error).__name__, "message": str(error)[:160]}), flush=True)
        _mark(client.root, skip.name, type(error).__name__)
        missing = NotReady("APIHUB ECMWF asia file failed; waiting for the 0.1 deg open data")
    if age(cycle) < FINE_AFTER:
        raise missing
    try:
        fields = Provider("ecmwf", client, apihub=False).ecmwf_fine(cycle, hour, wanted)
        fields = {key: on_grid(field, "asia") for key, field in fields.items()}
    except SnowfallUnavailable:
        raise
    except Exception as error:
        # A lead that only ran out of its work budget goes on from its checkpoints: the files are there.
        if (age(cycle) >= FINE_UNTIL and not is_stage_only(client.root)
                and getattr(error, "reason", None) != "source_transfer_budget"):
            _mark(client.root, f"coarse-{cycle}", type(error).__name__)
            print(json.dumps({"event": "ecmwf_korea_coarse", "cycle": cycle, "hour": hour,
                              "error": type(error).__name__}), flush=True)
            raise NotReady("No 0.1 deg ECMWF source; this lead's Korea map uses 0.25 deg") from None
        raise
    if not skip.exists():
        _mark(client.root, skip.name, "open data")
        print(json.dumps({"event": "ecmwf_korea_open_data", "cycle": cycle, "hour": hour,
                          "apihub": getattr(missing, "reason", None) or str(missing)[:120]}), flush=True)
    return fields


def file_fields(client, cycle, hour, wanted, grid):
    """``wanted`` from one APIHUB file (staged by the ingest, else downloaded) and its precipitation type."""
    from .sources import SnowfallUnavailable
    result, files = {}, Files(client)
    plain = wanted - {"precipitation_type"}
    if plain:
        fields = files.fields(grid, cycle, hour)
        missing = plain - fields.keys()
        if missing == {"snowfall_water_equivalent"}:
            raise SnowfallUnavailable("APIHUB ECMWF file has no snowfall (sf)")
        if missing:
            raise ApihubError(f"APIHUB ECMWF file lacks {sorted(missing)}")
        result.update({key: fields[key] for key in plain})
    if "precipitation_type" in wanted:
        result.update(files.fields(grid, cycle, hour, ext=True))
    return result


def probe(session, cycle, hour, *, timeout=(3, 8)):
    """True when the nhem file of this lead is served (reads the first bytes only); None on errors."""
    get = lambda key: session.get(BASE, params={"file": file_path("nhem", cycle, hour), "authKey": key},
                                  stream=True, timeout=timeout)
    try:
        with apihub_aux.ask(get, apihub_aux.pub_keys() or [None]) as response:
            if response.status_code != 200:
                return None
            return next(response.iter_content(64), b"")[:4] == b"GRIB"
    except requests.RequestException:
        return None
