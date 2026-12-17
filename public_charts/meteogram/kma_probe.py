"""Measure KMA APIHUB's ECMWF GRIB file service (nwp_file_down.php) from wherever this runs.

APIHUB carries the 00/12 UTC ECMWF runs only. For the newest of them this reports, per file and
lead: HTTP status, whether a byte Range is honoured, Content-Length and Last-Modified (publish
time), and for a few files the full download time. The key is scrubbed from every printed line and
is never part of a log line (no raise_for_status, no request URL in output).
"""
from datetime import datetime, timedelta, timezone
import json
import time

DOWN = "https://apihub-pub.kma.go.kr/api/typ06/url/nwp_file_down.php"
STEMS = ("e010_v025_hfp_asia", "e025_v025_hfp_nhem", "e010_v025_hfp_ext_asia", "e025_v025_hfp_ext_nhem")
LEADS = (0, 66, 144, 240, 252, 300, 360)
FULL = (("e010_v025_hfp_asia", 252), ("e025_v025_hfp_nhem", 252), ("e010_v025_hfp_ext_asia", 252))


def file_path(stem, cycle, lead):
    suffix = "gb2" if "_ext_" in stem else "gb1"
    return f"/ARCV/GRIB/MODL/ECMW/T127/{cycle[:6]}/{cycle[6:10]}/{stem}_h{lead:03}.{cycle}00.{suffix}"


def recent_cycles(now, count=2):
    """The newest 00/12 UTC cycles at or before now."""
    hour = now.replace(minute=0, second=0, microsecond=0)
    hour -= timedelta(hours=hour.hour % 12)
    return [(hour - timedelta(hours=12 * k)).strftime("%Y%m%d%H") for k in range(count)]


def _scrub(data, key):
    return data[:300].decode("utf-8", "replace").replace(key, "***").replace("\n", " ")


def _request(session, key, path, byte_range=None, stream=False):
    headers = {"Range": f"bytes={byte_range[0]}-{byte_range[1]}"} if byte_range else {}
    return session.get(DOWN, params={"file": path, "authKey": key}, headers=headers, timeout=(10, 300), stream=stream)


def probe(session, auth_key, *, now=None, emit=print, sleep=time.sleep):
    now = now or datetime.now(timezone.utc)
    emit(json.dumps({"event": "kma_ecmwf_probe_start", "utc": now.isoformat(timespec="seconds")}))
    complete = None
    for cycle in recent_cycles(now):
        for stem in STEMS:
            for lead in LEADS:
                label = f"{stem}_h{lead:03}.{cycle}"
                started = time.monotonic()
                try:
                    response = _request(session, auth_key, file_path(stem, cycle, lead), (0, 1023))
                    body = response.content
                except Exception as error:
                    emit(json.dumps({"event": "kma_ecmwf_head", "file": label, "error": type(error).__name__}))
                    continue
                grib = body[:4] == b"GRIB"
                emit(json.dumps({"event": "kma_ecmwf_head", "file": label, "status": response.status_code,
                                 "grib": grib, "bytes": len(body),
                                 "content_range": response.headers.get("Content-Range"),
                                 "content_length": response.headers.get("Content-Length"),
                                 "last_modified": response.headers.get("Last-Modified"),
                                 "seconds": round(time.monotonic() - started, 2),
                                 **({} if grib else {"text": _scrub(body, auth_key)})}))
                if grib and lead == FULL[0][1] and complete is None:
                    complete = cycle
                sleep(.5)
    if complete is None:
        emit(json.dumps({"event": "kma_ecmwf_full", "skipped": "no recent cycle has the timing lead yet"}))
        return
    for stem, lead in FULL:
        label = f"{stem}_h{lead:03}.{complete}"
        started, size, first, status = time.monotonic(), 0, None, None
        try:
            with _request(session, auth_key, file_path(stem, complete, lead), stream=True) as response:
                status = response.status_code
                for chunk in response.iter_content(1 << 20):
                    if first is None:
                        first = time.monotonic() - started
                    size += len(chunk)
        except Exception as error:
            emit(json.dumps({"event": "kma_ecmwf_full", "file": label, "error": type(error).__name__, "bytes": size}))
            continue
        seconds = time.monotonic() - started
        emit(json.dumps({"event": "kma_ecmwf_full", "file": label, "status": status, "bytes": size,
                         "seconds": round(seconds, 2), "first_byte_s": round(first or 0, 2),
                         "mb_per_s": round(size / 1e6 / max(seconds, 1e-3), 2)}))
