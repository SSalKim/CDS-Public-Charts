"""Probe of the KMA APIHUB KIM "standardised data" APIs the user applied for (12-18):

  1.1 nwp_nc_vars_down.php   one variable, one lead, lon/lat box (TEXT/BIN/NC/GB2/CSV)
  1.2 nwp_nc_sfc2d_down.php  2-D surface variant of 1.1
  1.6 nwp_nc_tser_down.php   time series at one point (hf1..hf2 step hf_int, default 1 h)

For the meteogram KIM source we need: which host answers our key, the KIMG surface variable names
(help=1), whether hourly leads to 135 h exist, the grid the box comes back on (spacing, axes),
whether terrain and land mask can be had, the size and time per call, and whether several
variables fit in one call. Only status, headers, sizes, timings and a scrubbed text head are
printed; the key never is.
"""
from datetime import datetime, timedelta, timezone
import json
import time

HOSTS = ("https://apihub-pub.kma.go.kr", "https://apihub.kma.go.kr")  # 12-18: only -pub takes our key
PATH = "/api/typ06/url/"
BOX = {"lon1": "124.5", "lat1": "33.0", "lon2": "132.0", "lat2": "38.7"}
SEOUL = {"lon": "126.97", "lat": "37.57"}
NAMES = ("t2m", "td2m", "u10m", "v10m", "psl", "topo", "slmsk", "precl", "precc", "prec_acc", "rh2m", "q2m",
         "ps", "T2", "TD2", "U10", "V10", "PSL", "HGT", "LSM", "RAIN")


def call(session, key, endpoint, params, emit, label, *, host=None, keep=1200):
    """One request; returns (status, body) and logs a scrubbed summary."""
    started = time.monotonic()
    url = (host or HOSTS[0]) + PATH + endpoint
    try:
        response = session.get(url, params={**params, "authKey": key}, timeout=(10, 180))
    except Exception as error:
        emit(json.dumps({"event": "kim_api", "label": label, "endpoint": endpoint, "error": type(error).__name__}))
        return None, b""
    body = response.content
    status = response.status_code
    response.close()
    record = {"event": "kim_api", "label": label, "endpoint": endpoint, "host": (host or HOSTS[0]).split("//")[1],
              "params": params, "status": status, "bytes": len(body), "seconds": round(time.monotonic() - started, 2),
              "content_type": response.headers.get("Content-Type"), "magic": body[:8].hex()}
    if body[:4] in (b"GRIB", b"\x89HDF", b"CDF\x01", b"CDF\x02"):
        record["format"] = body[:4].decode("latin-1")
    else:
        record["text"] = body[:keep].decode("euc-kr", errors="replace").replace(key, "***")
    emit(json.dumps(record, ensure_ascii=False))
    return status, body


def describe_netcdf(body, emit, label):
    import io
    try:
        import h5py
        with h5py.File(io.BytesIO(body), "r") as data:
            items = {}
            for name, item in data.items():
                if hasattr(item, "shape"):
                    entry = {"shape": list(item.shape), "dtype": str(item.dtype)}
                    if item.ndim == 1 and item.size:
                        values = item[()]
                        entry["first_last"] = [float(values[0]), float(values[-1])]
                    items[name] = entry
            emit(json.dumps({"event": "kim_api_nc", "label": label, "variables": items}))
    except Exception as error:
        emit(json.dumps({"event": "kim_api_nc", "label": label, "error": type(error).__name__, "detail": str(error)[:120]}))


def latest_main_cycle(now):
    cycle = now - timedelta(hours=9)
    cycle = cycle.replace(minute=0, second=0, microsecond=0)
    return (cycle - timedelta(hours=cycle.hour % 12)).strftime("%Y%m%d%H")


def probe(session, key, *, now=None, emit=print, sleep=time.sleep):
    now = now or datetime.now(timezone.utc)
    tmfc = latest_main_cycle(now)
    emit(json.dumps({"event": "kim_api_probe_start", "tmfc": tmfc}))
    base = {"group": "KIMG", "tmfc": tmfc}

    # Which host takes our key, and the help text (variable names).
    for host in HOSTS:
        call(session, key, "nwp_nc_vars_down.php", {**base, "data": "U", "vars": "t2m", "hf": "1", **BOX}, emit,
             "host", host=host, keep=400)
    for endpoint in ("nwp_nc_vars_down.php", "nwp_nc_sfc2d_down.php", "nwp_nc_tser_down.php"):
        call(session, key, endpoint, {"help": "1"}, emit, "help", keep=6000)
        call(session, key, endpoint, {**base, "data": "U", "help": "1"}, emit, "help_kimg", keep=6000)

    # Variable names, single level, box, one lead (TEXT keeps it readable).
    for name in NAMES:
        call(session, key, "nwp_nc_vars_down.php", {**base, "data": "U", "vars": name, "hf": "1", **BOX}, emit,
             f"var_{name}", keep=300)
    # Several variables in one call?
    call(session, key, "nwp_nc_vars_down.php", {**base, "data": "U", "vars": "t2m,td2m", "hf": "1", **BOX}, emit,
         "two_vars", keep=300)

    # Formats and the returned grid for one lead.
    for data_type in ("TEXT", "CSV", "BIN", "NC", "GB2"):
        status, body = call(session, key, "nwp_nc_vars_down.php",
                            {**base, "data": "U", "vars": "t2m", "hf": "1", "dataType": data_type, **BOX}, emit,
                            f"format_{data_type}", keep=1500)
        if data_type == "NC" and body[:4] in (b"\x89HDF",):
            describe_netcdf(body, emit, "format_NC")
    call(session, key, "nwp_nc_sfc2d_down.php", {**base, "vars": "t2m", "hf": "1", "dataType": "CSV", **BOX}, emit,
         "sfc2d_csv", keep=1500)

    # Lead coverage: hourly to 135 h, then 3-hourly to 288 h.
    for hf in (0, 2, 134, 135, 136, 138, 288):
        call(session, key, "nwp_nc_vars_down.php", {**base, "data": "U", "vars": "t2m", "hf": str(hf), **BOX}, emit,
             f"lead_{hf}", keep=200)
    # Previous 06/18 cycle: hourly too?
    off = (datetime.strptime(tmfc, "%Y%m%d%H") - timedelta(hours=6)).strftime("%Y%m%d%H")
    for hf in (1, 87, 88):
        call(session, key, "nwp_nc_vars_down.php", {"group": "KIMG", "tmfc": off, "data": "U", "vars": "t2m",
                                                    "hf": str(hf), **BOX}, emit, f"off_{off}_{hf}", keep=200)

    # Point time series (1.6): hourly 0-135 h and the 3 h tail, one variable per call.
    call(session, key, "nwp_nc_tser_down.php", {**base, "data": "U", "vars": "t2m", "hf1": "0", "hf2": "135",
                                                "dataType": "CSV", **SEOUL}, emit, "tser_hourly", keep=4000)
    call(session, key, "nwp_nc_tser_down.php", {**base, "data": "U", "vars": "t2m", "hf1": "135", "hf2": "288",
                                                "hf_int": "3", "dataType": "CSV", **SEOUL}, emit, "tser_tail", keep=1500)
    call(session, key, "nwp_nc_tser_down.php", {**base, "data": "U", "vars": "t2m,td2m", "hf1": "0", "hf2": "6",
                                                "dataType": "CSV", **SEOUL}, emit, "tser_two_vars", keep=1500)

    # Timing of a run of box calls (what a collector would do per lead).
    started = time.monotonic()
    count = 0
    for hf in range(1, 7):
        for name in ("t2m", "td2m", "u10m", "v10m", "psl"):
            status, _ = call(session, key, "nwp_nc_vars_down.php",
                             {**base, "data": "U", "vars": name, "hf": str(hf), "dataType": "BIN", **BOX},
                             lambda _line: None, "timing")
            count += status == 200
    emit(json.dumps({"event": "kim_api_timing", "calls": 30, "ok": count,
                     "seconds": round(time.monotonic() - started, 1)}))
