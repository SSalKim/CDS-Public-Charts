"""One-off look at KMA APIHUB's ECMWF GRIB service: what files exist, their grids, and point values.

Only the HTTP status, byte count and the first lines of each response are printed; the key is
scrubbed from the text and never part of a log line (no raise_for_status, no request URL).
"""
from datetime import datetime, timedelta, timezone
import json
import re
import struct
import time

from .stations import decode_text

# A general-user key gets 403 on apihub.kma.go.kr ("domain for general users"); use the pub host.
HOST = "https://apihub-pub.kma.go.kr/api/typ06"
LIST = f"{HOST}/url/nwp_ecmw_lst.php"
INFO = f"{HOST}/cgi-bin/url/nph-nwp_grb1_inf"
FIELD = f"{HOST}/cgi-bin/url/nph-nwp_grb1_xy_txt1"
POINT = f"{HOST}/cgi-bin/url/nph-nwp_grb1_pt_txt1"
SERIES = f"{HOST}/url/nwp_grb1_pt_tmfc.php"
MAX_LINES = 60
# nwp code -> file stem on the KMA server (from the APIHUB page)
PRODUCTS = ("eaph", "enph", "egnp", "eekp")
STATIONS = (("seoul", 37.5714, 126.9658), ("daegwallyeong", 37.6771, 128.7183), ("ulleungdo", 37.4813, 130.8986))
# ECMWF GRIB1 table 128: 2t, 2d, msl, 10u, 10v, tp, lsm, z (surface geopotential)
SURFACE_VARS = "167,168,151,165,166,228"
FNAME = re.compile(r"/DATA/NWP/ECMW/\S+?\.gb1")


def _get(session, url, params, auth_key, emit, label, *, binary=False, lines=MAX_LINES):
    try:
        response = session.get(url, params={**params, "authKey": auth_key}, timeout=(10, 120))
    except Exception as error:
        emit(json.dumps({"event": "kma_ecmwf_probe", "request": label, "error": type(error).__name__}))
        return None
    emit(json.dumps({"event": "kma_ecmwf_probe", "request": label, "status": response.status_code,
                     "bytes": len(response.content)}))
    if binary and response.status_code == 200 and not response.content[:200].lstrip().startswith((b"<", b"#")):
        return response.content
    text = decode_text(response.content).replace(auth_key, "***")
    rows = text.splitlines()
    shown = rows if len(rows) <= lines else rows[:lines // 2] + [f"... {len(rows) - lines} lines ..."] + rows[-lines // 2:]
    for line in shown:
        emit("  " + line[:220])
    return text


def describe_binary(blob, emit, label):
    """disp=B: grid size (ni, nj) as 4-byte integers, then 4-byte reals. Endianness is not documented."""
    for order in ("<", ">"):
        ni, nj = struct.unpack(order + "2i", blob[:8])
        if 0 < ni < 100000 and 0 < nj < 100000 and 8 + 4 * ni * nj <= len(blob) <= 16 + 4 * ni * nj:
            values = struct.unpack(f"{order}{ni * nj}f", blob[8:8 + 4 * ni * nj])
            finite = [v for v in values if abs(v) < 1e20]
            emit(json.dumps({"event": "kma_ecmwf_field", "request": label, "endian": order, "ni": ni, "nj": nj,
                             "bytes": len(blob), "min": min(finite) if finite else None,
                             "max": max(finite) if finite else None,
                             "first": [round(v, 3) for v in values[:4]], "last": [round(v, 3) for v in values[-4:]]}))
            return
    emit(json.dumps({"event": "kma_ecmwf_field", "request": label, "bytes": len(blob),
                     "head": blob[:300].decode("latin-1")}))


def probe(session, auth_key, *, now=None, emit=print, sleep=time.sleep):
    now = now or datetime.now(timezone.utc)
    emit(json.dumps({"event": "kma_ecmwf_probe_start", "utc": now.isoformat(timespec="seconds")}))
    today = now.strftime("%Y%m%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y%m%d")
    files = {}
    # 1. File lists: today's 00 UTC (latency) and yesterday's 00 UTC (complete run, matches open data)
    for nwp in PRODUCTS:
        for tmfc in (f"{today}0000", f"{yesterday}0000"):
            text = _get(session, LIST, {"tmfc": tmfc, "data": nwp, "nwp": nwp, "help": "0"}, auth_key, emit,
                        f"list_{nwp}_{tmfc}")
            names = FNAME.findall(text or "")
            files[(nwp, tmfc[:8])] = names
            hours = sorted({int(m) for m in re.findall(r"_h(\d{3})\.", " ".join(names))})
            emit(json.dumps({"event": "kma_ecmwf_files", "nwp": nwp, "tmfc": tmfc, "files": len(names),
                             "hours": len(hours), "first_h": hours[:3], "last_h": hours[-3:],
                             "steps": sorted({b - a for a, b in zip(hours, hours[1:])})}))
            sleep(1)
    # 2. GRIB headers (grid size, area, variables) of one +24 h file per product
    for nwp in PRODUCTS:
        names = files.get((nwp, yesterday)) or []
        name = next((n for n in names if "_h024." in n), names[0] if names else None)
        if name:
            _get(session, INFO, {"fname": name, "mode": "1"}, auth_key, emit, f"info_{nwp}_{name.rsplit('/', 1)[-1]}",
                 lines=160)
            sleep(1)
    # 3. Whole 2 m temperature field (binary) to read the grid size
    for nwp in ("eaph", "egnp"):
        blob = _get(session, FIELD, {"group": "ECMW", "nwp": nwp, "data": "F", "varn": "167", "level": "0",
                                      "tmfc": f"{yesterday}00", "hf": "24", "disp": "B"},
                    auth_key, emit, f"field_{nwp}_2t_h024", binary=True, lines=20)
        if isinstance(blob, bytes):
            describe_binary(blob, emit, f"field_{nwp}_2t_h024")
        sleep(1)
    # 4. Point values at three stations, +24 h of yesterday's 00 UTC run (compare with open data offline)
    for nwp in ("eaph", "egnp"):
        for name, lat, lon in STATIONS:
            _get(session, POINT, {"group": "ECMW", "nwp": nwp, "varn": SURFACE_VARS, "level": "0",
                                  "tmfc": f"{yesterday}00", "hf": "24", "lat": f"{lat}", "lon": f"{lon}",
                                  "disp": "A"}, auth_key, emit, f"point_{nwp}_{name}_h024", lines=30)
            sleep(1)
    # 5. One time series (Seoul 2 m temperature) to see the lead range and step of the series API
    _get(session, SERIES, {"group": "ECMW", "nwp": "eaph", "varn": "167", "level": "0", "tmfc": f"{yesterday}00",
                           "lat": "37.5714", "lon": "126.9658", "help": "0"}, auth_key, emit,
         "series_eaph_seoul_2t", lines=40)
