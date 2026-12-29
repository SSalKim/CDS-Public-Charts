"""KIM (KMA) East Asia grid files from APIHUB for the meteogram (fallback; the collector uses the
hourly box API in ``kim_api`` since 12-18).

12-27 (user): the hub did not reset its daily limits, and the backup key may read these files but not the box
API. While ``KMA_KIM_FILES`` is on, a 00/12 UTC cycle (``policy.KIM_FILES_FROM`` on) the box API refuses is collected
from them (variant ``file3h``: 3-hourly to 240 h, no daily extremes, no pressure levels, ~2.3 GiB), one file at a time
and never next to the ECMWF ingest.

Source (user, 12-17): ``apihub-pub.kma.go.kr/api/typ06/url/nwp_file_down.php?nwp=kimgr&sub=etc``
gives one NetCDF-4 file per lead, ``g576_v091_easia_etc.2byte.ft{HHH}.{tmfc}.nc`` (~30 MB): a
1/12 deg regular lat/lon grid (77.75-174.17E, 11.79-61.54N), every variable int16 with its own
scale_factor/add_offset. ``sub=prs`` holds pressure levels only (~124 MB) and is not needed.

Probe 12-17: 00/12 UTC run 3-hourly to 288 h; 06/18 UTC to 87 h; no hourly files. The 12 UTC run
was complete about 7 h after the cycle. ``precl``/``precc`` are the amounts over ``time_bnds`` (the
last 3 h) at 0.01 mm resolution; ``prec_acc`` is the run total at 0.1 mm. ``slmsk`` is 0 sea, 1 land,
2 sea ice; ``topo`` is the model terrain.

The key never reaches a log: no raise_for_status, and request errors are re-raised without the
URL (which carries authKey).
"""
import io
import threading

import numpy as np
import requests

from .. import apihub_aux, policy, sources as base

BASE = "https://apihub-pub.kma.go.kr/api/typ06/url/nwp_file_down.php"
NWP, SUB = "kimgr", "etc"
SURFACE = {"temperature_2m": "t2m", "dewpoint_2m": "td2m", "wind_u_10m": "u10m", "wind_v_10m": "v10m",
           "pressure_msl": "psl"}
MAX_BYTES = 80 * 1024 * 1024
ATTEMPTS = 3


def over_water(cycle, fields):
    """``physical`` fields with the 2 m dewpoint over water (policy.KIM_DEWPOINT_CUTOVER)."""
    from ..verify.upper import dewpoint_again
    return fields if policy.kim_dewpoint_as_given(cycle) else {
        **fields, "td2m": dewpoint_again("kim", fields["t2m"], fields["td2m"])}


class KimError(RuntimeError):
    """A KIM request failed; the message never holds the request URL."""


def leads(cycle):
    """The files run to 288 h; 240 h is enough here (user, 12-27: 30.5 MB a file)."""
    return list(range(0, 241 if int(cycle[8:]) in (0, 12) else 88, 3))


def unpack(variable):
    """int16 values with this file's scale/offset -> float64 on (lat, lon)."""
    raw = np.asarray(variable[()]).reshape(variable.shape[-2:]).astype(np.float64)
    scale = float(np.ravel(variable.attrs.get("scale_factor", [1.0]))[0])
    offset = float(np.ravel(variable.attrs.get("add_offset", [0.0]))[0])
    values = raw * scale + offset
    fill = variable.attrs.get("_FillValue")
    if fill is not None:
        values[raw == float(np.ravel(fill)[0])] = np.nan
    return values


class KimFiles:
    """Downloads and opens one ``etc`` file per lead (kept for the next lead's run total)."""

    def __init__(self, session, auth_key, *, sleep=None, busy=None):
        """``auth_key``: one key, or several in the order they are used (``apihub_aux.pub_keys``).
        ``busy()``: true while the ECMWF ingest downloads; KIM waits for it."""
        import time
        self.session, self.keys, self.busy = session, apihub_aux.key_list(auth_key), busy
        self.sleep = sleep or time.sleep
        self.bytes = self.requests = 0

    def get(self, cycle, lead):
        if not self.keys:
            raise KimError("KMA_APIHUB_AUTH_KEY is not set")
        if self.busy is not None and self.busy():
            raise base.NotReady("KIM files wait for the ECMWF ingest")
        params = {"nwp": NWP, "sub": SUB, "tmfc": cycle, "ef": str(lead)}
        ask = lambda key: self.session.get(BASE, params={**params, "authKey": key}, timeout=(10, 120))
        # APIHUB dropped connections now and then on 12-17 (Actions dry run): retry in place.
        for attempt in range(ATTEMPTS):
            try:
                response = apihub_aux.ask_small(ask, self.keys)
                break
            except requests.RequestException as error:
                if attempt == ATTEMPTS - 1:
                    raise base.SourceDeferred(f"kim_{type(error).__name__}") from None
                self.sleep(2 * (attempt + 1))
        self.requests += 1
        body = response.content
        status = response.status_code
        response.close()
        if status in (429, 500, 502, 503, 504):
            raise base.SourceDeferred(f"kim_http_{status}")
        if status != 200:
            raise KimError(f"KIM HTTP {status} {apihub_aux.refusal(response, self.keys)}".strip())
        if not body.startswith(b"\x89HDF"):
            text = apihub_aux.hide(body[:200].decode("euc-kr", errors="replace"), self.keys)
            if "not exist" in text:
                raise base.NotReady(f"KIM {cycle} +{lead}h not published")
            raise KimError(f"KIM answered text: {text.strip()[:120]}")
        if len(body) > MAX_BYTES:
            raise KimError("KIM file larger than expected")
        self.bytes += len(body)
        return body


def read(body, names):
    import h5py
    with h5py.File(io.BytesIO(body), "r") as data:
        lat, lon = np.asarray(data["lats"][()], dtype=np.float64), np.asarray(data["lons"][()], dtype=np.float64)
        fields = {name: unpack(data[name]) for name in names}
        bounds = tuple(float(value) for value in np.ravel(data["time_bnds"][()])) if "time_bnds" in data else None
        hour = float(np.ravel(data["time"][()])[0]) if "time" in data else None
    if np.any(np.diff(lat) <= 0) or np.any(np.diff(lon) <= 0):
        raise KimError("KIM axes are not increasing")
    return lat, lon, fields, bounds, hour


class KimSource:
    """Meteogram source: ``static`` and ``lead`` like ``sources.MeteogramSource``."""

    model = "kim"

    def __init__(self, files):
        self.files = files
        self._totals = {}
        self._lock = threading.Lock()       # one file at a time, however many workers the collector has

    def static(self, cycle):
        from .sources import _box
        lat, lon, fields, _, _ = read(self.files.get(cycle, 0), ("topo", "slmsk"))
        land = (np.rint(fields["slmsk"]) == 1).astype(np.float64)
        decoded = {key: base.Decoded(values, lat, lon, {}) for key, values in
                   (("terrain_height", fields["topo"]), ("land_mask", land))}
        lat_box, lon_box, boxed = _box(decoded)
        return lat_box, lon_box, boxed["terrain_height"], boxed["land_mask"], "kim slmsk"

    def lead(self, cycle, lead):
        with self._lock:
            return self._lead(cycle, lead)

    def _lead(self, cycle, lead):
        from .sources import _box, physical
        names = tuple(SURFACE.values()) + ("precl", "precc", "prec_acc")
        lat, lon, fields, bounds, hour = read(self.files.get(cycle, lead), names)
        if hour is not None and abs(hour - lead) > 1e-3:
            raise KimError(f"KIM file is for +{hour:g}h, not +{lead}h")
        plan = leads(cycle)  # this file source is 3-hourly (the collector now uses kim_api, 12-18)
        position = plan.index(lead)
        previous = plan[position - 1] if position else None
        if previous is None:
            rain = np.zeros_like(fields["t2m"])
        elif bounds is not None and abs(bounds[0] - previous) < 1e-3 and abs(bounds[1] - lead) < 1e-3:
            rain = fields["precl"] + fields["precc"]
        else:
            # The window is not this lead interval: difference the run totals (0.1 mm steps).
            before = self._totals.get((cycle, previous))
            if before is None:
                _, _, earlier, _, _ = read(self.files.get(cycle, previous), ("prec_acc",))
                before = earlier["prec_acc"]
            rain = fields["prec_acc"] - before
        self._totals[(cycle, lead)] = fields["prec_acc"]
        self._totals = {key: value for key, value in self._totals.items() if key[1] >= lead - 6}
        decoded = {key: base.Decoded(fields[name], lat, lon, {}) for key, name in SURFACE.items()}
        decoded["precipitation"] = base.Decoded(np.maximum(rain, 0.0), lat, lon, {})
        _, _, boxed = _box(decoded)
        return over_water(cycle, physical(boxed))
