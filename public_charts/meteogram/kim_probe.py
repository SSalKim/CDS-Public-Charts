"""One-off look at KMA APIHUB's KIM grid files before a KIM collector is written.

The user found the KIM global East Asia grid download (12-17):
``nwp_file_down.php?nwp=kimgr&sub={pres|unis}&tmfc=YYYYMMDDHH&ef=HH``. This probe

1. asks for the 00 h single-level file of the last few cycles and reads only the first bytes, to see
   which cycles are published (and so the delay after the cycle time);
2. if none is, samples older dates (the user's example was 2026011900) to find what the archive holds;
3. downloads the 24 h ``unis`` and ``pres`` files of the newest published cycle and lists their
   contents (NetCDF variables with dims, attributes and a Seoul value; or GRIB messages).

12-17 first run: every cycle of the last 36 h answered "file not exist" with the file name
``g576_v091_easia_unis.2byte.ft000.{tmfc}.nc`` (NetCDF, 2-byte packed).

Only HTTP status, byte counts, timings and GRIB metadata are printed; the key is scrubbed from any
text and never part of a log line (no raise_for_status, no request URL).
"""
from datetime import datetime, timedelta, timezone
import json
import os
import tempfile
import time

from .stations import decode_text

BASE = "https://apihub-pub.kma.go.kr/api/typ06/url/nwp_file_down.php"
NWP = "kimgr"
SUBS = ("unis", "prs")
SINGLE_CANDIDATES = ("etc", "unis", "uni", "sfc", "sfcs", "srf", "surf", "surface", "single", "sgl", "slv", "2d", "unis2d",
                     "UNIS", "Unis", "us", "ns", "nsfc")[:1]  # 12-17: the user found sub=etc
HEAD_BYTES = 65536
SEOUL = (37.5714, 126.9658)
MAX_MESSAGES = 400


def recent_cycles(now, count=6):
    current = now.replace(minute=0, second=0, microsecond=0)
    current -= timedelta(hours=current.hour % 6)
    return [(current - timedelta(hours=6 * index)).strftime("%Y%m%d%H") for index in range(count)]


def older_samples(now):
    """The user's example cycle, then the 1st and 15th of each month back to it, newest first."""
    result = []
    day = now.replace(day=15 if now.day >= 15 else 1, hour=0, minute=0, second=0, microsecond=0)
    while day.strftime("%Y%m%d") > "20260119":
        result.append(day.strftime("%Y%m%d00"))
        day = day.replace(day=1) if day.day == 15 else (day - timedelta(days=1)).replace(day=15)
    return result + ["2026011900"]


def _request(session, auth_key, sub, tmfc, ef, *, stream):
    params = {"nwp": NWP, "sub": sub, "tmfc": tmfc, "ef": str(ef), "authKey": auth_key}
    return session.get(BASE, params=params, timeout=(10, 300), stream=stream)


def head(session, auth_key, sub, tmfc, ef, emit):
    """Status and the first bytes only; True when the answer is a GRIB file."""
    started = time.monotonic()
    try:
        response = _request(session, auth_key, sub, tmfc, ef, stream=True)
    except Exception as error:
        emit(json.dumps({"event": "kma_kim_probe", "request": f"head_{sub}_{tmfc}_f{ef:03}", "error": type(error).__name__}))
        return False
    try:
        chunk = next(response.iter_content(HEAD_BYTES), b"")
    finally:
        response.close()
    grib = chunk[:4] == b"GRIB" or chunk[:4] == b"\x89HDF" or chunk[:3] == b"CDF"
    emit(json.dumps({"event": "kma_kim_probe", "request": f"head_{sub}_{tmfc}_f{ef:03}", "status": response.status_code,
                     "grib": grib, "content_length": response.headers.get("Content-Length"),
                     "content_type": response.headers.get("Content-Type"),
                     "disposition": (response.headers.get("Content-Disposition") or "").replace(auth_key, "***")[:160],
                     "seconds": round(time.monotonic() - started, 2)}))
    if not grib:
        for line in decode_text(chunk).replace(auth_key, "***").splitlines()[:15]:
            emit("  " + line[:200])
    return grib


def download(session, auth_key, sub, tmfc, ef, path, emit):
    started = time.monotonic()
    try:
        response = _request(session, auth_key, sub, tmfc, ef, stream=True)
    except Exception as error:
        emit(json.dumps({"event": "kma_kim_probe", "request": f"get_{sub}_{tmfc}_f{ef:03}", "error": type(error).__name__}))
        return False
    size = 0
    with response, open(path, "wb") as stream:
        for chunk in response.iter_content(1 << 20):
            stream.write(chunk)
            size += len(chunk)
    emit(json.dumps({"event": "kma_kim_probe", "request": f"get_{sub}_{tmfc}_f{ef:03}", "status": response.status_code,
                     "bytes": size, "seconds": round(time.monotonic() - started, 1)}))
    return response.status_code == 200 and size > 0


def inventory(path, emit, label):
    import eccodes as ec
    import numpy as np
    count = 0
    with open(path, "rb") as stream:
        while True:
            handle = ec.codes_grib_new_from_file(stream)
            if handle is None:
                break
            try:
                count += 1
                if count > MAX_MESSAGES:
                    continue

                def get(key):
                    try:
                        return ec.codes_get(handle, key)
                    except Exception:
                        return None
                record = {key: get(key) for key in (
                    "shortName", "name", "units", "typeOfLevel", "level", "stepType", "startStep", "endStep",
                    "discipline", "parameterCategory", "parameterNumber", "gridType", "Ni", "Nj",
                    "latitudeOfFirstGridPointInDegrees", "longitudeOfFirstGridPointInDegrees",
                    "latitudeOfLastGridPointInDegrees", "longitudeOfLastGridPointInDegrees",
                    "iDirectionIncrementInDegrees", "jDirectionIncrementInDegrees", "packingType")}
                if record["typeOfLevel"] in ("surface", "heightAboveGround", "meanSea") or count <= 3:
                    try:
                        lats, lons, values = (ec.codes_get_array(handle, key) for key in ("latitudes", "longitudes", "values"))
                        nearest = int(np.argmin((lats - SEOUL[0]) ** 2 + (lons - SEOUL[1]) ** 2))
                        record["seoul"] = [round(float(lats[nearest]), 3), round(float(lons[nearest]), 3),
                                           round(float(values[nearest]), 3)]
                        record["min_max"] = [round(float(values.min()), 3), round(float(values.max()), 3)]
                    except Exception as error:
                        record["values_error"] = type(error).__name__
                emit(json.dumps({"event": "kma_kim_grib", "file": label, "n": count, **record}, default=str))
            finally:
                ec.codes_release(handle)
    emit(json.dumps({"event": "kma_kim_grib_total", "file": label, "messages": count}))


def netcdf_inventory(path, emit, label):
    import h5py
    import numpy as np
    with h5py.File(path, "r") as data:
        attrs = {key: _plain(value) for key, value in data.attrs.items()}
        for start in range(0, 6000, 1400):
            chunk = json.dumps(attrs, default=str)[start:start + 1400]
            if chunk:
                emit(json.dumps({"event": "kma_kim_nc_global", "file": label, "part": chunk}))
        axes = {}
        for name in ("lat", "lats", "latitude", "lon", "lons", "longitude", "time", "lev", "levs", "level", "pres"):
            if name in data and data[name].ndim == 1:
                values = data[name][()]
                axes[name] = values
                emit(json.dumps({"event": "kma_kim_nc_axis", "file": label, "name": name, "size": len(values),
                                 "first": _plain(values[:3]), "last": _plain(values[-3:])}, default=str))
        lat = next((axes[name] for name in ("lat", "lats", "latitude") if name in axes), None)
        lon = next((axes[name] for name in ("lon", "lons", "longitude") if name in axes), None)
        for name, variable in data.items():
            if not isinstance(variable, h5py.Dataset) or name in axes:
                continue
            attrs = {key: _plain(value) for key, value in variable.attrs.items()
                     if key not in ("DIMENSION_LIST", "REFERENCE_LIST")}
            record = {"event": "kma_kim_nc_var", "file": label, "name": name, "shape": list(variable.shape),
                      "dtype": str(variable.dtype), "attrs": attrs}
            if lat is not None and lon is not None and variable.ndim >= 2 and variable.shape[-2:] == (len(lat), len(lon)):
                j, i = int(np.abs(lat - SEOUL[0]).argmin()), int(np.abs(lon - SEOUL[1]).argmin())
                raw = variable[(0,) * (variable.ndim - 2) + (j, i)]
                scale, offset = attrs.get("scale_factor", 1), attrs.get("add_offset", 0)
                record["seoul_raw"] = _plain(raw)
                try:
                    record["seoul"] = round(float(raw) * float(np.ravel(scale)[0]) + float(np.ravel(offset)[0]), 3)
                except (TypeError, ValueError):
                    pass
            emit(json.dumps(record, default=str)[:1500])


def _plain(value):
    import numpy as np
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    if isinstance(value, np.ndarray):
        return value.tolist() if value.size <= 8 else f"array{list(value.shape)}"
    if isinstance(value, np.generic):
        return value.item()
    return value


def accumulation_check(session, auth_key, tmfc, emit, work):
    """Precipitation window: time_bnds and box-max of the precipitation amounts at a few leads."""
    import h5py
    import numpy as np
    for ef in (3, 6, 9, 24):
        path = os.path.join(work, f"acc{ef}.nc")
        if not download(session, auth_key, "etc", tmfc, ef, path, emit):
            continue
        with h5py.File(path, "r") as data:
            lat, lon = data["lats"][()], data["lons"][()]
            rows = np.flatnonzero((lat >= 33) & (lat <= 38.7))
            cols = np.flatnonzero((lon >= 124.5) & (lon <= 132))
            record = {"event": "kma_kim_acc", "ef": ef}
            for name in ("time", "time_bnds", "time_ini", "time_ini_bnds"):
                if name in data:
                    record[name] = _plain(data[name][()])
                    record[name + "_attrs"] = {k: _plain(v) for k, v in data[name].attrs.items()
                                               if k not in ("DIMENSION_LIST", "REFERENCE_LIST", "CLASS", "NAME")}
            for name in ("prec_acc", "precl", "precc", "rainl_acc", "pr"):
                variable = data[name]
                raw = variable[()].reshape(variable.shape[-2:])[np.ix_(rows, cols)].astype(np.float64)
                value = raw * float(np.ravel(variable.attrs["scale_factor"])[0]) + float(np.ravel(variable.attrs["add_offset"])[0])
                record[name] = [round(float(value.max()), 3), round(float(value.mean()), 4)]
                record[name + "_cell_methods"] = _plain(variable.attrs.get("cell_methods"))
        emit(json.dumps(record, default=str)[:1500])
        os.remove(path)


def probe(session, auth_key, *, now=None, emit=print, sleep=time.sleep, mode="leads"):
    if mode == "leads":
        return probe_leads(session, auth_key, now=now, emit=emit, sleep=sleep)
    return probe_files(session, auth_key, now=now, emit=emit, sleep=sleep)


def probe_leads(session, auth_key, *, now=None, emit=print, sleep=time.sleep):
    """12-17 third look: lead range per cycle hour and the precipitation accumulation window."""
    now = now or datetime.now(timezone.utc)
    emit(json.dumps({"event": "kma_kim_probe_start", "utc": now.isoformat(timespec="seconds")}))
    cycles = recent_cycles(now, 8)
    for tmfc in cycles:
        heads = {}
        for ef in (0, 1, 2, 3, 78, 81, 87, 135, 138, 141, 144, 147, 150, 153, 156, 240, 243, 246, 252, 288, 291, 294, 300, 336, 360):
            heads[ef] = head(session, auth_key, "etc", tmfc, ef, lambda line: None)
        emit(json.dumps({"event": "kma_kim_leads", "tmfc": tmfc, "present": [ef for ef, ok in heads.items() if ok]}))
    newest = next((tmfc for tmfc in cycles if head(session, auth_key, "etc", tmfc, 24, lambda line: None)), None)
    if newest:
        with tempfile.TemporaryDirectory() as work:
            accumulation_check(session, auth_key, newest, emit, work)


def probe_files(session, auth_key, *, now=None, emit=print, sleep=time.sleep):
    now = now or datetime.now(timezone.utc)
    emit(json.dumps({"event": "kma_kim_probe_start", "utc": now.isoformat(timespec="seconds")}))
    published = []
    # The user's working link (12-17) is sub=prs, ef=24; ft000 may not be published at all.
    for tmfc in recent_cycles(now):
        if head(session, auth_key, "prs", tmfc, 24, emit):
            published.append(tmfc)
        sleep(1)
    if not published:
        for tmfc in older_samples(now):
            if head(session, auth_key, "unis", tmfc, 0, emit):
                published.append(tmfc)
                break
            sleep(1)
    if not published:
        return
    newest = published[0]
    # Last lead of the newest cycle (to see how far it runs) and a 3 h step (to see the interval).
    # 12-17: "unis" answered "file not exist" for every lead; look for the single-level name.
    single = None
    for sub in SINGLE_CANDIDATES:
        if head(session, auth_key, sub, newest, 24, emit) and single is None:
            single = sub
        sleep(0.5)
    for ef in (3, 6, 12, 87, 90, 135, 138, 240, 288, 384):
        head(session, auth_key, single or "prs", newest, ef, emit)
        sleep(0.5)
    if single is None:
        return
    with tempfile.TemporaryDirectory() as work:
        for sub in (single,):
            path = os.path.join(work, f"{sub}.grb")
            if download(session, auth_key, sub, newest, 24, path, emit):
                try:
                    with open(path, "rb") as stream:
                        magic = stream.read(4)
                    (inventory if magic == b"GRIB" else netcdf_inventory)(path, emit, f"{sub}_{newest}_f024")
                except Exception as error:
                    emit(json.dumps({"event": "kma_kim_grib_failed", "file": sub, "error": type(error).__name__,
                                     "detail": str(error)[:160]}))
            sleep(1)
