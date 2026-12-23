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


# Leads whose arrival is timed; the chart range drawn from APIHUB is 252..360.
WATCH_LEADS = (0, 24, 48, 72, 90, 120, 144, 168, 192, 216, 240) + tuple(range(252, 361, 6))
WATCH_STEMS = ("e010_v025_hfp_asia", "e025_v025_hfp_nhem")
CHART_LEADS = tuple(range(252, 361, 6))


def exists(session, key, path):
    """True when the file is served as GRIB; reads only the first bytes, then drops the connection."""
    try:
        with _request(session, key, path, stream=True) as response:
            if response.status_code != 200:
                return False
            head = next(response.iter_content(64), b"")
            return head[:4] == b"GRIB"
    except Exception:
        return False


def download(session, key, path):
    started, size = time.monotonic(), 0
    with _request(session, key, path, stream=True) as response:
        if response.status_code != 200:
            return response.status_code, 0, time.monotonic() - started
        for chunk in response.iter_content(1 << 20):
            size += len(chunk)
    return 200, size, time.monotonic() - started


def watch(session_factory, auth_key, cycle, *, until, interval=60., workers=3, emit=print, clock=time.time,
          sleep=time.sleep):
    """Poll APIHUB once a minute for each stem's next missing lead, then download each chart lead
    (asia + nhem + ext) as soon as both main files exist, the way production would."""
    from concurrent.futures import ThreadPoolExecutor
    now = lambda: datetime.fromtimestamp(clock(), timezone.utc).isoformat(timespec="seconds")
    emit(json.dumps({"event": "kma_ecmwf_watch_start", "cycle": cycle, "utc": now()}))
    session = session_factory()
    pending = {stem: list(WATCH_LEADS) for stem in WATCH_STEMS}
    seen = {}
    started_downloads = set()
    calls = 0
    def fetch_lead(lead):
        local = session_factory()
        total, t0 = 0, time.monotonic()
        for stem in ("e025_v025_hfp_nhem", "e010_v025_hfp_asia", "e010_v025_hfp_ext_asia", "e025_v025_hfp_ext_nhem"):
            try:
                status, size, seconds = download(local, auth_key, file_path(stem, cycle, lead))
            except Exception as error:
                status, size, seconds = type(error).__name__, 0, 0
            total += size
            emit(json.dumps({"event": "kma_ecmwf_download", "lead": lead, "file": stem, "status": status,
                             "bytes": size, "seconds": round(seconds, 1),
                             "mb_per_s": round(size / 1e6 / max(seconds, 1e-3), 2)}))
        emit(json.dumps({"event": "kma_ecmwf_lead_ready", "lead": lead, "bytes": total,
                         "seconds": round(time.monotonic() - t0, 1), "utc": now()}))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = []
        while clock() < until and any(pending.values()):
            for stem, leads in pending.items():
                while leads:
                    calls += 1
                    if not exists(session, auth_key, file_path(stem, cycle, leads[0])):
                        break
                    lead = leads.pop(0)
                    seen[(stem, lead)] = now()
                    emit(json.dumps({"event": "kma_ecmwf_arrived", "file": stem, "lead": lead, "utc": seen[(stem, lead)]}))
            for lead in CHART_LEADS:
                if lead not in started_downloads and all((stem, lead) in seen for stem in WATCH_STEMS):
                    started_downloads.add(lead)
                    futures.append(pool.submit(fetch_lead, lead))
            if any(pending.values()):
                sleep(interval)
        for future in futures:
            future.result()
    emit(json.dumps({"event": "kma_ecmwf_watch_end", "utc": now(), "probe_calls": calls,
                     "missing": {stem: leads for stem, leads in pending.items() if leads}}))
