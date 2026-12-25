"""One-off look at the KMA APIHUB ECMWF 0.1 deg Asia files the user found (12-17):

  nwp_file_down.php?file=/ARCV/GRIB/MODL/ECMW/T127/{YYYYMM}/{DDHH}/e010_v025_hfp_asia_h{HHH}.{tmfc}00.gb1
  (and e010_v025_hfp_ext_asia_h{HHH}.{tmfc}00.gb2)

Logs, per lead, whether the file exists, its size, headers (Range support), the download time and
the GRIB message list (param, level, grid, area, step) of one gb1 file. Key never printed.
"""
from datetime import datetime, timedelta, timezone
import json
import os
import tempfile
import time

from .stations import decode_text

BASE = "https://apihub-pub.kma.go.kr/api/typ06/url/nwp_file_down.php"


def path(tmfc, lead, ext=False):
    kind = "hfp_ext_asia" if ext else "hfp_asia"
    return (f"/ARCV/GRIB/MODL/ECMW/T127/{tmfc[:6]}/{tmfc[6:10]}/"
            f"e010_v025_{kind}_h{lead:03}.{tmfc}00.{'gb2' if ext else 'gb1'}")


def head(session, key, tmfc, lead, emit, ext=False, label=None):
    started = time.monotonic()
    try:
        response = session.get(BASE, params={"file": path(tmfc, lead, ext), "authKey": key}, timeout=(10, 120),
                               stream=True, headers={"Range": "bytes=0-1023"})
    except Exception as error:
        emit(json.dumps({"event": "kma_ecmwf_head", "tmfc": tmfc, "lead": lead, "error": type(error).__name__}))
        return None
    with response:
        chunk = next(response.iter_content(1024), b"")
    ok = chunk[:4] == b"GRIB"
    record = {"event": "kma_ecmwf_head", "tmfc": tmfc, "lead": lead, "ext": ext, "status": response.status_code,
              "grib": ok, "length": response.headers.get("Content-Length"),
              "accept_ranges": response.headers.get("Accept-Ranges"),
              "content_range": response.headers.get("Content-Range"),
              "last_modified": response.headers.get("Last-Modified"), "seconds": round(time.monotonic() - started, 2)}
    if not ok:
        record["text"] = decode_text(chunk).replace(key, "***")[:120]
    if label is not False:
        emit(json.dumps(record))
    return ok


KEY_CHECK_TRIES = 6


def check_keys(session, keys, emit, now=None, sleep=time.sleep):
    """Whether each key may read the ECMWF files: the first bytes of +0h of a cycle that is long out. The hub
    often takes no connection for a while, which says nothing about the key: ``ok`` is then null."""
    now = now or datetime.now(timezone.utc)
    cycle = now - timedelta(hours=14)
    tmfc = cycle.replace(hour=cycle.hour // 12 * 12).strftime("%Y%m%d%H")
    good = 0
    for number, key in enumerate(keys, 1):
        for attempt in range(KEY_CHECK_TRIES):
            if attempt:
                sleep(5)
            ok = head(session, key, tmfc, 0, emit)
            if ok is not None:
                break
        good += bool(ok)
        emit(json.dumps({"event": "apihub_key_check", "key": number, "of": len(keys), "ok": ok}))
    return good == len(keys)


def inventory(session, key, tmfc, lead, emit, work, ext=False):
    import eccodes as ec
    import numpy as np
    target = os.path.join(work, "x.grb")
    started = time.monotonic()
    response = session.get(BASE, params={"file": path(tmfc, lead, ext), "authKey": key}, timeout=(10, 300), stream=True)
    size = 0
    with response, open(target, "wb") as stream:
        for chunk in response.iter_content(1 << 20):
            stream.write(chunk)
            size += len(chunk)
    emit(json.dumps({"event": "kma_ecmwf_get", "tmfc": tmfc, "lead": lead, "ext": ext, "bytes": size,
                     "seconds": round(time.monotonic() - started, 1)}))
    with open(target, "rb") as stream:
        count = 0
        while True:
            handle = ec.codes_grib_new_from_file(stream)
            if handle is None:
                break
            count += 1

            def get(name):
                try:
                    return ec.codes_get(handle, name)
                except Exception:
                    return None
            record = {name: get(name) for name in (
                "shortName", "paramId", "indicatorOfParameter", "table2Version", "name", "units", "typeOfLevel",
                "level", "stepType", "startStep", "endStep", "gridType", "Ni", "Nj",
                "latitudeOfFirstGridPointInDegrees", "longitudeOfFirstGridPointInDegrees",
                "latitudeOfLastGridPointInDegrees", "longitudeOfLastGridPointInDegrees",
                "iDirectionIncrementInDegrees", "jDirectionIncrementInDegrees", "offset", "totalLength")}
            if record["typeOfLevel"] != "isobaricInhPa" or count <= 2:
                values = ec.codes_get_values(handle)
                record["min_max"] = [round(float(np.min(values)), 3), round(float(np.max(values)), 3)]
            if record["typeOfLevel"] != "isobaricInhPa" or count <= 2:
                emit(json.dumps({"event": "kma_ecmwf_grib", "lead": lead, "ext": ext, "n": count, **record}, default=str))
            ec.codes_release(handle)
    emit(json.dumps({"event": "kma_ecmwf_grib_total", "lead": lead, "ext": ext, "messages": count}))


def probe(session, key, *, now=None, emit=print, sleep=time.sleep):
    now = now or datetime.now(timezone.utc)
    emit(json.dumps({"event": "kma_ecmwf_probe_start", "utc": now.isoformat(timespec="seconds")}))
    cycles = []
    current = now.replace(minute=0, second=0, microsecond=0)
    current -= timedelta(hours=current.hour % 12)
    for index in range(4):
        cycles.append((current - timedelta(hours=12 * index)).strftime("%Y%m%d%H"))
    newest = None
    for tmfc in cycles:
        present = [lead for lead in (0, 1, 2, 3, 24, 90, 91, 93, 144, 147, 150, 240, 360)
                   if head(session, key, tmfc, lead, emit, label=False)]
        emit(json.dumps({"event": "kma_ecmwf_leads", "tmfc": tmfc, "present": present}))
        if present and newest is None:
            newest = tmfc
    if newest is None:
        return
    for lead in (24, 25):
        head(session, key, newest, lead, emit)
        head(session, key, newest, lead, emit, ext=True)
    with tempfile.TemporaryDirectory() as work:
        for lead, ext in ((24, False), (25, False), (24, True)):
            try:
                inventory(session, key, newest, lead, emit, work, ext)
            except Exception as error:
                emit(json.dumps({"event": "kma_ecmwf_failed", "lead": lead, "error": type(error).__name__,
                                 "detail": str(error).replace(key, "***")[:150]}))
