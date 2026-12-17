"""One-off look at KMA APIHUB's KIM grid files before a KIM collector is written.

The user found the KIM global East Asia grid download (12-17):
``nwp_file_down.php?nwp=kimgr&sub={pres|unis}&tmfc=YYYYMMDDHH&ef=HH``. This probe

1. asks for the 00 h single-level file of the last few cycles and reads only the first bytes, to see
   which cycles are published (and so the delay after the cycle time);
2. downloads the 24 h ``unis`` and ``pres`` files of the newest published cycle and lists every GRIB
   message (shortName, name, level, units, step, grid, area), so the collector can pick its fields;
3. prints a few values at Seoul for the surface fields a meteogram needs.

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
SUBS = ("unis", "pres")
HEAD_BYTES = 65536
SEOUL = (37.5714, 126.9658)
MAX_MESSAGES = 400


def recent_cycles(now, count=6):
    current = now.replace(minute=0, second=0, microsecond=0)
    current -= timedelta(hours=current.hour % 6)
    return [(current - timedelta(hours=6 * index)).strftime("%Y%m%d%H") for index in range(count)]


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
    grib = chunk[:4] == b"GRIB"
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


def probe(session, auth_key, *, now=None, emit=print, sleep=time.sleep):
    now = now or datetime.now(timezone.utc)
    emit(json.dumps({"event": "kma_kim_probe_start", "utc": now.isoformat(timespec="seconds")}))
    published = []
    for tmfc in recent_cycles(now):
        if head(session, auth_key, "unis", tmfc, 0, emit):
            published.append(tmfc)
        sleep(1)
    if not published:
        return
    newest = published[0]
    # Last lead of the newest cycle (to see how far it runs) and a 3 h step (to see the interval).
    for ef in (3, 6, 240, 288, 384):
        head(session, auth_key, "unis", newest, ef, emit)
        sleep(1)
    with tempfile.TemporaryDirectory() as work:
        for sub in SUBS:
            path = os.path.join(work, f"{sub}.grb")
            if download(session, auth_key, sub, newest, 24, path, emit):
                try:
                    inventory(path, emit, f"{sub}_{newest}_f024")
                except Exception as error:
                    emit(json.dumps({"event": "kma_kim_grib_failed", "file": sub, "error": type(error).__name__,
                                     "detail": str(error)[:160]}))
            sleep(1)
