"""KIM global (KIMG, ne57) through the APIHUB box API ``nwp_nc_vars_down.php`` (user applied 12-18).

The API cuts one variable of one lead out of the global 1 h files (``g576_v091_glob_etc.2byte.1hr``)
on the server and returns a small NetCDF-4 (91 x 68 points for the meteogram box, ~33 kB), so KIM
can be hourly without downloading 340 MB per lead. Probe 12-18 (Actions, ``probe-kma-kim``):

- Only ``apihub-pub.kma.go.kr`` takes our key (``apihub.kma.go.kr`` answers 403).
- 00/12 UTC: hourly 0-135 h, then 3-hourly to 288 h; 06/18 UTC: hourly 0-87 h.
- One variable per call (``vars`` takes a single name). Names as in the files: t2m, td2m, u10m,
  v10m, psl, topo, slmsk, prec_acc (run total, mm), precl/precc, rh2m, q2m, ps.
- 0.5-2 s per call, but about one call in five hangs and ends in a 504 after ~50 s: retried.
- Grid 1/12 deg, latitudes at 1/24 deg offsets (33.0417 ...), ascending axes.
- "파일 없음" (no file) for a lead not out yet; "변수 없음" for an unknown variable.

Per lead: t2m, td2m, u10m, v10m, psl and prec_acc (6 calls); precipitation is the prec_acc
difference with the previous lead. Static: topo and slmsk (1 = land) from lead 0.

2 m max/min temperature (user 12-18): ``tmax``/``tmin`` (2 more calls per lead). The global 1 h file
holds them as the max/min since the previous output (``time_bnds`` 133-134 h checked 12-18 on the
file); the box answer carries no bounds, so the window is taken as the interval since the previous
lead. Untested through the API: an unknown variable leaves the lead without them.

Pressure levels (12-21, user): the pressure group (``data=P``, one call per variable and level with
``lvl_lst``, as the verification found 12-18) gives T 925/850/700, u/v 925/850 and hgt 500 at every
lead (8 calls, ~33 kB each; 12-21, user: every lead). At the 12-hourly verification leads of 00/12 UTC the calls
use the verification area instead and add rh 700 and the top wind, so the verification job does not ask
the API for the same levels again (``upper``).

The key never reaches a log: no raise_for_status, errors are re-raised without the URL.
"""
import io
import threading

import numpy as np
import requests

from .. import apihub_aux, policy, sources as base

BASE = "https://apihub-pub.kma.go.kr/api/typ06/url/nwp_nc_vars_down.php"
# One grid row/column beyond the meteogram box on every side (box_slices keeps those).
AREA = {"lon1": "124.4", "lat1": "32.9", "lon2": "132.1", "lat2": "38.8"}
EXTREMES = {"temperature_max_2m": "tmax", "temperature_min_2m": "tmin"}
SURFACE = {"temperature_2m": "t2m", "dewpoint_2m": "td2m", "wind_u_10m": "u10m", "wind_v_10m": "v10m",
           "pressure_msl": "psl"}
ATTEMPTS = 4
MAX_BYTES = 4 * 1024 * 1024


class KimApiError(RuntimeError):
    """A KIM API request failed; the message never holds the request URL."""


class KimRefused(KimApiError):
    """HTTP 403 with every key: daily limits spent, or no right to the box API."""


class KimUnknownVariable(KimApiError):
    """The API answered "변수 없음" (no such variable)."""


def leads(cycle):
    if int(cycle[8:]) in (0, 12):
        return list(range(0, 136)) + list(range(138, 289, 3))
    return list(range(0, 88))


class KimApi:
    def __init__(self, session, auth_key, *, sleep=None, reach=None):
        """``auth_key``: one key, or several in the order they are used (``apihub_aux.small_keys``). ``reach``: an
        ``apihub_aux.Reach``, for a caller that has other work while the hub cannot be reached."""
        import time
        self.session, self.keys = session, apihub_aux.key_list(auth_key)
        self.sleep = sleep or time.sleep
        self.fetch = session.get if reach is None else lambda url, **request: reach.get(session, url, **request)
        self.requests = self.retries = 0

    def get(self, cycle, lead, name, *, data="U", area=AREA, reader=None, extra=None):
        """(lat, lon, values) of one variable on the box, ascending axes. ``data="P"`` is the pressure-level
        group (user 12-18); ``reader(body, name)`` then decodes its levels."""
        if not self.keys:
            raise KimApiError("KMA_APIHUB_AUTH_KEY is not set")
        params = {"group": "KIMG", "data": data, "vars": name, "tmfc": cycle, "hf": str(lead), "dataType": "NC",
                  **area, **(extra or {})}
        reader = reader or read
        ask = lambda key: self.fetch(apihub_aux.rehost(BASE, key), params={**params, "authKey": key},
                                     timeout=(10, 40))
        for attempt in range(ATTEMPTS):
            last = attempt == ATTEMPTS - 1
            try:
                response = apihub_aux.ask_small(ask, self.keys)
            except requests.RequestException as error:
                if last:
                    raise base.SourceDeferred(f"kim_api_{type(error).__name__}") from None
                self.retries += 1
                self.sleep(2 * (attempt + 1))
                continue
            self.requests += 1
            body, status = response.content, response.status_code
            response.close()
            if status in (429, 500, 502, 503, 504):
                if last:
                    raise base.SourceDeferred(f"kim_api_http_{status}")
                self.retries += 1
                self.sleep(2 * (attempt + 1))
                continue
            if status != 200:
                raise (KimRefused if status == 403 else KimApiError)(
                    f"KIM API HTTP {status} {apihub_aux.refusal(response, self.keys)}".strip())
            if len(body) > MAX_BYTES:
                raise KimApiError("KIM API answer larger than expected")
            if body.startswith(b"\x89HDF"):
                return reader(body, name)
            text = apihub_aux.hide(body[:300].decode("euc-kr", errors="replace"), self.keys)
            if "파일 없음" in text or "not exist" in text:
                raise base.NotReady(f"KIM {cycle} +{lead}h not published")
            if "변수 없음" in text:
                raise KimUnknownVariable(name)
            raise KimApiError(f"KIM API answered text: {' '.join(text.split())[:120]}")
        raise AssertionError("unreachable")


def read(body, name):
    import h5py
    from .kim import unpack
    with h5py.File(io.BytesIO(body), "r") as data:
        lat = np.asarray(data["lat"][()], dtype=np.float64)
        lon = np.asarray(data["lon"][()], dtype=np.float64)
        values = unpack(data[name])
    if lat[0] > lat[-1]:
        lat, values = lat[::-1], values[::-1]
    if np.any(np.diff(lat) <= 0) or np.any(np.diff(lon) <= 0):
        raise KimApiError("KIM API axes are not monotonic")
    return np.round(lat, 4), np.round(lon, 4), values


class KimApiSource:
    """Meteogram source: ``static`` and ``lead`` like ``sources.MeteogramSource``."""

    model = "kim"

    def __init__(self, api):
        self.api = api
        self._totals, self._locks, self._guard = {}, {}, threading.Lock()
        self._names = {}
        # Radiosonde verification boxes {(cycle, lead): (lat, lon, pack fields)} for the collector.
        self.upper = {}

    def _boxed(self, cycle, lead, names):
        from .sources import _box
        decoded = {}
        for key, name in names.items():
            lat, lon, values = self.api.get(cycle, lead, name)
            decoded[key] = base.Decoded(values, lat, lon, {})
        return _box(decoded)

    def static(self, cycle):
        lat, lon, boxed = self._boxed(cycle, 0, {"terrain_height": "topo", "land_mask": "slmsk"})
        land = (np.rint(boxed["land_mask"]) == 1).astype(np.float64)
        return lat, lon, boxed["terrain_height"], land, "kim slmsk"

    def total(self, cycle, lead):
        """Boxed run-total precipitation (mm), fetched once per (cycle, lead)."""
        with self._guard:
            lock = self._locks.setdefault((cycle, lead), threading.Lock())
        with lock:
            if (cycle, lead) not in self._totals:
                self._totals[cycle, lead] = self._boxed(cycle, lead, {"precipitation": "prec_acc"})[2]["precipitation"]
            return self._totals[cycle, lead]

    def extremes(self, cycle, lead):
        try:
            return self._boxed(cycle, lead, EXTREMES)[2]
        except KimUnknownVariable:
            raise base.NotReady("KIM API has no tmax/tmin") from None

    def lead(self, cycle, lead):
        from .kim import over_water
        from .sources import optional, physical, previous_lead
        _, _, fields = self._boxed(cycle, lead, SURFACE)
        previous = previous_lead("kim", cycle, lead)
        total = self.total(cycle, lead)
        if previous is None:
            rain = np.zeros_like(total)
        else:
            rain = total - self.total(cycle, previous)
        fields["precipitation"] = np.maximum(np.nan_to_num(rain), 0.0)
        start = None
        if previous is not None:
            extremes = optional(lambda: self.extremes(cycle, lead), "kim", cycle, lead)
            if extremes is not None:
                fields.update(extremes)
                start = previous
        result = over_water(cycle, physical(fields, start))
        from .sources import optional_upper, upper_wanted
        if upper_wanted("kim", lead):
            upper = optional_upper(lambda: self.levels(cycle, lead), "kim", cycle, lead)
            if upper is not None:
                result.update(upper)
        return result

    def upper_only(self, cycle, lead, latitude=None, longitude=None):
        """Pressure-level fields of a lead filled without them, {} or NotReady (see MeteogramSource.upper_only)."""
        from .sources import optional_upper, upper_wanted
        if not upper_wanted("kim", lead):
            return {}
        return optional_upper(lambda: self.levels(cycle, lead), "kim", cycle, lead, waiting=True) or {}

    def level(self, cycle, lead, kind, level, area):
        """Decoded of one pressure-group variable at one level; the name is the first the API knows."""
        from ..verify.upper import KIM_NAMES, read_levels
        names = [self._names[kind]] if kind in self._names else list(KIM_NAMES[kind])
        for name in names:
            try:
                lat, lon, values = self.api.get(cycle, lead, name, data="P", area=area, extra={"lvl_lst": str(level)},
                                                reader=lambda body, var: read_levels(body, var, (level,)))
            except KimUnknownVariable:
                continue
            self._names[kind] = name
            return base.Decoded(values[level], lat, lon, {})
        raise ValueError(f"KIM pressure group has none of {KIM_NAMES[kind]}")

    def levels(self, cycle, lead):
        """Meteogram pressure-level fields on the box (degC, m/s, gpm); at a verification lead also
        the verification pack in ``upper``."""
        from ..verify import upper as verify
        from .sources import _box, verify_lead
        check = verify_lead("kim", cycle, lead)
        area = verify.KIM_AREA if check else AREA
        wanted = [("t", 925), ("t", 850), ("t", 700), ("u", 925), ("v", 925), ("u", 850), ("v", 850), ("gh", 500)]
        if check:
            top = policy.top_level(cycle)
            wanted += [("rh", 700), ("u", top), ("v", top)]
        decoded = {f"{kind}{level}": self.level(cycle, lead, kind, level, area) for kind, level in wanted}
        if check:
            try:
                self.upper[cycle, lead] = verify.kim_pack({
                    **{key: decoded[key] for key in ("t850", "t700", "rh700", "gh500", "u850", "v850")},
                    "u_top": decoded[f"u{top}"], "v_top": decoded[f"v{top}"]})
            except ValueError:
                pass
        names = {"t925": "t925", "t850": "t850", "t700": "t700", "u925": "u925", "v925": "v925", "u850": "u850",
                 "v850": "v850", "gh500": "z500"}
        _, _, boxed = _box({key: decoded[key] for key in names})
        result = {}
        for key, name in names.items():
            values = boxed[key]
            if name.startswith("t") and np.nanmean(values) > 150:
                values = values - 273.15
            if name == "z500" and np.nanmean(values) > 20000:
                values = values / base.GRAVITY
            result[name] = values  # 925 hPa may be missing below ground: those points stay empty
        return result
