"""ECMWF IFS 0.1 deg Asia files from KMA APIHUB for the 00/12 UTC meteogram (user 12-17/12-18).

Source: ``nwp_file_down.php?file=/ARCV/GRIB/MODL/ECMW/T127/{YYYYMM}/{DDHH}/
e010_v025_hfp_asia_h{HHH}.{tmfc}00.gb1``. Same fields as the ECMWF open data, published earlier and
without the 0.1 deg open data's ~2 h lag. Hourly to 90 h, 3-hourly to 144 h, 6-hourly to 360 h.

Probe 12-17 (Actions): GRIB1 (table 128), regular_ll 601 x 351, 95-155E, 55-20N (north first),
~68 MB and ~60 s per lead, no HTTP Range. ``tp`` is the run total in m (stepType instant,
startStep = endStep = lead), so the interval amount is the difference with the previous lead.
The file has no land-sea mask or orography: both come from the 0.1 deg open data ``-sfc`` file of
this cycle or, if that is not out yet, of an earlier cycle (both are invariant).

Every lead's boxed fields are memoised per (cycle, lead) under a per-key lock, so the collector's
parallel workers never download a file twice (the next lead needs this lead's run total).

2 m max/min temperature (user 12-18): the file's ``mx2t3``/``mn2t3`` (3 h, at leads divisible by 3 to
144 h) and ``mx2t6``/``mn2t6`` (6 h, every 6 h to 360 h), checked 12-18 on h063/h066/h360. The window
starting at the previous lead wins, else the shortest; GRIB step ranges give the window.

The key never reaches a log: no raise_for_status, and request errors are re-raised without the URL.
"""
from datetime import datetime, timedelta, timezone
import json
import os
import tempfile
import threading
import time

import numpy as np
import requests

from .. import apihub_aux, policy, sources as base

BASE = "https://apihub-pub.kma.go.kr/api/typ06/url/nwp_file_down.php"
SHORT_NAMES = {"2t": "temperature_2m", "2d": "dewpoint_2m", "10u": "wind_u_10m", "10v": "wind_v_10m",
               "msl": "pressure_msl", "tp": "total_precipitation"}
# Pressure-level fields kept for radiosonde verification (verify.upper) at its 12-hourly leads:
# the gb1 file is downloaded whole for the surface anyway, so the upper air costs no extra transfer.
UPPER_NAMES = {("t", 850): "temperature_850", ("t", 700): "temperature_700", ("r", 700): "relative_humidity_700",
               ("gh", 500): "geopotential_height_500", ("u", 850): "wind_u_850", ("v", 850): "wind_v_850"}
# Pressure-level fields of the meteogram itself (user 12-19), read at every lead from the same file.
METEOGRAM_UPPER = {("t", 925): "temperature_925", ("u", 925): "wind_u_925", ("v", 925): "wind_v_925",
                   ("t", 850): "temperature_850", ("u", 850): "wind_u_850", ("v", 850): "wind_v_850",
                   ("t", 700): "temperature_700", ("gh", 500): "geopotential_height_500"}
MAX_BYTES = 160 * 1024 * 1024
NHEM_MAX_BYTES = 400 * 1024 * 1024   # the 0.25 deg hemisphere file is ~166 MB
ATTEMPTS = 3
STATIC_LOOKBACK_CYCLES = 5
QUOTA_RESET_HOUR_UTC = 15  # 00:00 KST: the APIHUB daily quota (50 GB) resets (user, 12-19)


def upper_names(cycle):
    """``UPPER_NAMES`` and the top chart's wind of that season (12-26, user)."""
    top = policy.top_level(cycle)
    return {**UPPER_NAMES, ("u", top): f"wind_u_{top}", ("v", top): f"wind_v_{top}"}


def next_quota_reset(now):
    """The next 00:00 KST (plus a minute) after ``now``."""
    reset = now.astimezone(timezone.utc).replace(hour=QUOTA_RESET_HOUR_UTC, minute=1, second=0, microsecond=0)
    return reset if reset > now else reset + timedelta(days=1)


class KmaEcmwfError(RuntimeError):
    """A request or decode failed; the message never holds the request URL."""


def file_path(cycle, lead):
    return (f"/ARCV/GRIB/MODL/ECMW/T127/{cycle[:6]}/{cycle[6:10]}/"
            f"e010_v025_hfp_asia_h{lead:03}.{cycle}00.gb1")


class KmaEcmwfFiles:
    """Downloads one gb1 file per lead to a temporary file and returns its path. ``auth_key``: one key, or
    several in the order they are used (``apihub_aux.pub_keys``)."""

    def __init__(self, session, auth_key, work, *, sleep=None, emit=None, reach=None):
        """``reach``: an ``apihub_aux.Reach``, for a caller that has other work while the hub cannot be reached."""
        import time
        self.fetch = session.get if reach is None else lambda url, **request: reach.get(session, url, **request)
        self.session, self.work = session, work
        self.all_keys = [key for key in ([auth_key] if isinstance(auth_key, str) else auth_key) if key]
        self.keys = list(self.all_keys)     # those APIHUB has not refused since the last reset
        self.keys_reset = None              # when the refused ones are asked again
        self.emit = emit or (lambda event: print(json.dumps(event), flush=True))
        # True: the last attempt runs on however slow it is (the Meteogram, which has nobody else to ask). The
        # ingest cuts that one too and takes other files first (``Ingest.download``).
        self.patient = True
        # Seconds a transfer may trickle before it is cut, instead of SLOW_AFTER_SECONDS; the first cut then
        # ends the download. The ingest sets it for a file that was too slow several times.
        self.patience = None
        self.tick = None    # called before each attempt and as bytes arrive: the ingest's heartbeat
        self._one = threading.Lock()
        self.sleep = sleep or time.sleep
        self.bytes = self.requests = 0
        # After an HTTP 403 (daily quota spent) for every key no request is sent until the reset instead of one
        # a minute.
        self.blocked_until = None
        self.now = lambda: datetime.now(timezone.utc)

    def get(self, cycle, lead, grid="asia"):
        """``grid``: "asia" (0.1 deg, the default) or "nhem" (0.25 deg, the charts' hemisphere file).
        One file at a time: the collector's parallel workers queue here (three transfers at once fell to
        0.1-0.5 MB/s, 12-18)."""
        if not self.all_keys:
            raise KmaEcmwfError("KMA_APIHUB_AUTH_KEY is not set")
        with self._one:
            return self._get(cycle, lead, grid)

    def _get(self, cycle, lead, grid):
        if self.blocked_until is not None:
            if self.now() < self.blocked_until:
                raise base.SourceDeferred("kma_ecmwf_quota_wait")
            self.blocked_until = None
        if self.keys_reset is not None and self.now() >= self.keys_reset:
            self.keys, self.keys_reset = list(self.all_keys), None
        if grid == "nhem":
            from ..apihub_ecmwf import file_path as chart_path
            path, limit = chart_path("nhem", cycle, lead), NHEM_MAX_BYTES
        else:
            path, limit = file_path(cycle, lead), MAX_BYTES
        handle, target = tempfile.mkstemp(suffix=".gb1", dir=self.work)
        os.close(handle)
        try:
            size, head = self._download(path, target, limit, grid, {"cycle": cycle, "lead": lead})
        except BaseException:
            os.unlink(target)
            raise
        if head[:4] != b"GRIB":
            os.unlink(target)
            text = apihub_aux.hide(head[:200].decode("euc-kr", errors="replace"), self.all_keys)
            if "not exist" in text:
                raise base.NotReady(f"KMA ECMWF {cycle} +{lead}h not published")
            raise KmaEcmwfError(f"KMA ECMWF answered text: {text.strip()[:120]}")
        self.bytes += size
        return target

    def _ask(self, path, timeout):
        """The answer to the first key that is not refused; a refused one rests until the reset."""
        usable = len(self.keys)
        try:
            return apihub_aux.ask(lambda key: self.fetch(BASE, params={"file": path, "authKey": key},
                                                         timeout=timeout, stream=True), self.keys, self.emit)
        finally:
            if len(self.keys) < usable:
                self.keys_reset = next_quota_reset(self.now())

    def _download(self, path, target, limit=MAX_BYTES, grid="asia", context=None):
        from ..apihub_ecmwf import CHUNK_BYTES, FILE_BYTES, READ_TIMEOUT, SlowTransfer, check_rate, note_rate
        for attempt in range(ATTEMPTS):
            if self.tick is not None:
                self.tick()
            started, size, marks = time.monotonic(), 0, []
            try:
                response = self._ask(path, (10, READ_TIMEOUT))
                with response:
                    status = response.status_code
                    if status in (429, 500, 502, 503, 504):
                        raise base.SourceDeferred(f"kma_ecmwf_http_{status}")
                    if status == 403 or status in apihub_aux.REFUSED and len(self.all_keys) > 1:
                        # The daily APIHUB quota (50 GB, 12-19) answers 403 until it resets: not a
                        # lead failure, so callers wait instead of giving the lead up. Nor is a backup
                        # key that does not work.
                        self.blocked_until = next_quota_reset(self.now())
                        raise base.SourceDeferred("kma_ecmwf_http_403")
                    if status != 200:
                        raise KmaEcmwfError(f"KMA ECMWF HTTP {status}")
                    head = b""
                    with open(target, "wb") as stream:
                        for chunk in response.iter_content(CHUNK_BYTES):
                            if len(head) < 200:
                                head += chunk[:200 - len(head)]
                            size += len(chunk)
                            if size > limit:
                                raise KmaEcmwfError("KMA ECMWF file larger than expected")
                            stream.write(chunk)
                            # A trickling transfer is cut and asked again (apihub_ecmwf.SLOW_AFTER_SECONDS).
                            check_rate(size, started, guard=not self.patient or attempt < ATTEMPTS - 1,
                                       total=FILE_BYTES.get(grid), after=self.patience, marks=marks)
                            if self.tick is not None:
                                self.tick()
                note_rate(size, started)
                self.requests += 1
                return size, head
            except requests.RequestException as error:
                # The error's text can hold the request URL, so only its type is logged.
                self.emit({"event": "kma_ecmwf_retry", **(context or {}), "grid": grid, "attempt": attempt + 1,
                           "error": type(error).__name__, "bytes": size,
                           "seconds": round(time.monotonic() - started, 1)})
                if attempt == ATTEMPTS - 1 or self.patience and isinstance(error, SlowTransfer):
                    raise base.SourceDeferred(f"kma_ecmwf_{type(error).__name__}") from None
                self.sleep(1 if isinstance(error, SlowTransfer) else 5 * (attempt + 1))


def decode(path, lead, previous=None, *, upper=None, meteogram_upper=False):
    """{source key: Decoded} for ``SHORT_NAMES`` with ascending axes; with ``upper``
    (``upper_names`` of the cycle) also those pressure-level fields when the file has them (checked 12-18: gh, t, r, u, v, w on
    25 levels, 1-1000 hPa); plus ``temperature_max_2m`` and ``temperature_min_2m`` (metadata
    ``startStep``) when the file has a max/min pair ending at ``lead``. With ``meteogram_upper`` also
    the ``METEOGRAM_UPPER`` fields that are there (the caller checks they are all present)."""
    import eccodes as ec
    from .sources import ECMWF_EXTREME, extreme_pair
    fields, extremes = {}, {}
    levels = {**(METEOGRAM_UPPER if meteogram_upper else {}), **(upper or {})}
    with open(path, "rb") as stream:
        while True:
            handle = ec.codes_grib_new_from_file(stream)
            if handle is None:
                break
            try:
                short = ec.codes_get(handle, "shortName")
                key = SHORT_NAMES.get(short)
                match = ECMWF_EXTREME.fullmatch(short)
                if match and ec.codes_get(handle, "endStep") == lead:
                    kind = "max" if match[1] == "mx2t" else "min"
                    start = int(ec.codes_get(handle, "startStep"))
                    key = f"{kind}:{start}"
                    if 0 <= start < lead and key not in extremes:
                        extremes[key] = (kind, start)
                    else:
                        continue
                else:
                    if key is None and levels and ec.codes_get(handle, "typeOfLevel") == "isobaricInhPa":
                        key = levels.get((short, int(ec.codes_get(handle, "level"))))
                    if key is None or key in fields:
                        continue
                if ec.codes_get(handle, "endStep") != lead:
                    raise KmaEcmwfError(f"KMA ECMWF message is for +{ec.codes_get(handle, 'endStep')}h, not +{lead}h")
                ni, nj = ec.codes_get(handle, "Ni"), ec.codes_get(handle, "Nj")
                values = np.asarray(ec.codes_get_values(handle), dtype=np.float64).reshape(nj, ni)
                lat0 = ec.codes_get(handle, "latitudeOfFirstGridPointInDegrees")
                lat1 = ec.codes_get(handle, "latitudeOfLastGridPointInDegrees")
                lon0 = ec.codes_get(handle, "longitudeOfFirstGridPointInDegrees")
                lon1 = ec.codes_get(handle, "longitudeOfLastGridPointInDegrees")
            finally:
                ec.codes_release(handle)
            lat, lon = np.linspace(lat0, lat1, nj), np.linspace(lon0, lon1, ni)
            if lat[0] > lat[-1]:
                lat, values = lat[::-1], values[::-1]
            fields[key] = base.Decoded(values, np.round(lat, 4), np.round(lon, 4), {})
    missing = set(SHORT_NAMES.values()) - set(fields)
    if upper and not set(upper.values()) <= set(fields):
        keep = set(METEOGRAM_UPPER.values()) if meteogram_upper else set()
        for key in set(upper.values()) - keep:
            fields.pop(key, None)
    if missing:
        raise KmaEcmwfError(f"KMA ECMWF file lacks {sorted(missing)}")
    found = {}
    for key, (kind, start) in extremes.items():
        found.setdefault(kind, []).append((start, fields.pop(key)))
    pair = extreme_pair(found, previous)
    if pair is not None:
        start, high, low = pair
        fields["temperature_max_2m"] = base.Decoded(high.values, high.latitude, high.longitude, {"startStep": start})
        fields["temperature_min_2m"] = base.Decoded(low.values, low.latitude, low.longitude, {"startStep": start})
    return fields


def _match(axis, wanted):
    """Indices of ``wanted`` values in ``axis`` (to 0.01 deg)."""
    keys = np.rint(np.asarray(axis) * 100).astype(np.int64)
    targets = np.rint(np.asarray(wanted) * 100).astype(np.int64)
    order = np.argsort(keys)
    found = np.searchsorted(keys, targets, sorter=order).clip(0, len(keys) - 1)
    indices = order[found]
    if not np.array_equal(keys[indices], targets):
        raise KmaEcmwfError("KMA ECMWF grid does not hold the open-data static grid points")
    return indices


class KmaEcmwfSource:
    """Meteogram source for ECMWF 00/12 UTC: ``static`` and ``lead`` like ``sources.MeteogramSource``."""

    model = "ecmwf"

    def __init__(self, files, static_source, stage=None):
        # ``stage``: an ecmwf_stage.StageReader; leads the ECMWF ingest job staged are not downloaded here.
        self.files, self.static_source, self.stage = files, static_source, stage
        self._boxed, self._locks, self._guard = {}, {}, threading.Lock()
        self._starts = {}
        self._axes = None
        # Leads whose upper-air box is kept in ``upper`` {(cycle, lead): (lat, lon, pack fields)}.
        self.upper_leads = set()
        self.upper = {}
        from .sources import upper_models
        self.meteogram_upper = "ecmwf" in upper_models()

    def static(self, cycle):
        start = datetime.strptime(cycle, "%Y%m%d%H")
        error = None
        for back in range(STATIC_LOOKBACK_CYCLES):
            try:
                lat, lon, terrain, land, _ = self.static_source.static((start - timedelta(hours=6 * back)).strftime("%Y%m%d%H"))
            except base.NotReady as missing:
                error = missing
                continue
            self._axes = (lat, lon)
            return lat, lon, terrain, land, "ecmwf lsm (open data 0.1 deg)"
        raise error

    def axes(self, cycle):
        """The open-data static axes the grid file was built on (fetched once per source)."""
        with self._guard:
            if self._axes is None:
                self.static(cycle)
            return self._axes

    def boxed(self, cycle, lead):
        lat_box, lon_box = self.axes(cycle)
        with self._guard:
            lock = self._locks.setdefault((cycle, lead), threading.Lock())
        with lock:
            if (cycle, lead) not in self._boxed:
                from .sources import previous_lead
                fields = self.stage.fields("mg", cycle, lead) if self.stage is not None else None
                names = upper_names(cycle)
                if fields is None:
                    path = self.files.get(cycle, lead)
                    try:
                        fields = decode(path, lead, previous_lead("ecmwf", cycle, lead),
                                        upper=names if lead in self.upper_leads else None,
                                        meteogram_upper=self.meteogram_upper)
                    finally:
                        os.unlink(path)
                upper_fields = {key: fields[key] for key in names.values() if key in fields}
                for key in set(names.values()) - set(METEOGRAM_UPPER.values()):
                    fields.pop(key, None)
                if len(upper_fields) == len(names):
                    from ..verify.upper import from_kma_ecmwf
                    try:
                        self.upper[cycle, lead] = from_kma_ecmwf(upper_fields, cycle)
                    except ValueError:  # a file that does not cover the sonde box: surface only
                        pass
                # Pick the static grid's rows/columns by value (0.01 deg): the two files' axes differ
                # by float noise, so slicing each by the box edges can keep a different edge row.
                levels = {key: fields.pop(key) for key in METEOGRAM_UPPER.values() if key in fields}
                reference = next(iter(fields.values()))
                rows, columns = _match(reference.latitude, lat_box), _match(reference.longitude, lon_box)
                self._boxed[cycle, lead] = {key: np.asarray(field.values, dtype=np.float64)[np.ix_(rows, columns)]
                                            for key, field in fields.items()}
                for key, field in levels.items():  # optional: a different grid only drops them
                    try:
                        cut = np.ix_(_match(field.latitude, lat_box), _match(field.longitude, lon_box))
                    except KmaEcmwfError:
                        continue
                    self._boxed[cycle, lead][key] = np.asarray(field.values, dtype=np.float64)[cut]
                if "temperature_max_2m" in fields:
                    self._starts[cycle, lead] = fields["temperature_max_2m"].metadata["startStep"]
            return self._boxed[cycle, lead]

    def lead(self, cycle, lead):
        from .sources import physical, previous_lead
        fields = dict(self.boxed(cycle, lead))
        previous = previous_lead("ecmwf", cycle, lead)
        total = fields.pop("total_precipitation")
        if previous is None:
            rain = np.zeros_like(total)
        else:
            rain = (total - self.boxed(cycle, previous)["total_precipitation"]) * 1000.0
        fields["precipitation"] = np.maximum(rain, 0.0)
        upper = {key: fields.pop(key) for key in METEOGRAM_UPPER.values() if key in fields}
        result = physical(fields, self._starts.get((cycle, lead)))
        if self.meteogram_upper:
            from .sources import optional_upper, upper_physical

            def convert():
                if len(upper) != len(METEOGRAM_UPPER):
                    raise ValueError(f"KMA ECMWF file lacks {sorted(set(METEOGRAM_UPPER.values()) - set(upper))}")
                values = dict(upper)
                values["geopotential_500"] = values.pop("geopotential_height_500") * base.GRAVITY
                return upper_physical(values)
            converted = optional_upper(convert, "ecmwf", cycle, lead)
            if converted is not None:
                result.update(converted)
        return result
