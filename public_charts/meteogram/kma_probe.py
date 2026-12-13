"""One-off look at KMA APIHUB's ECMWF GRIB service: what files exist and when they appear.

Only the HTTP status, byte count and the first lines of each response are printed; the key is
scrubbed from the text and never part of a log line (no raise_for_status, no request URL).
"""
from datetime import datetime, timedelta, timezone
import json
import time

from .stations import decode_text

BASE = "https://apihub.kma.go.kr/api/typ06/url/nwp_ecmw_lst.php"
MAX_LINES = 80


def requests_to_try(now):
    today = now.strftime("%Y%m%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y%m%d")
    yield "help", {"help": "1"}
    for nwp in ("e010", "e025", "egah"):
        for tmfc in (f"{today}00", f"{yesterday}12"):
            yield f"{nwp}_{tmfc}", {"group": "ECMW", "nwp": nwp, "data": nwp, "tmfc": tmfc, "help": "0"}


def probe(session, auth_key, *, now=None, emit=print, sleep=time.sleep):
    now = now or datetime.now(timezone.utc)
    for label, params in requests_to_try(now):
        try:
            response = session.get(BASE, params={**params, "authKey": auth_key}, timeout=(10, 60))
        except Exception as error:
            emit(json.dumps({"event": "kma_ecmwf_probe", "request": label, "error": type(error).__name__}))
            continue
        text = decode_text(response.content).replace(auth_key, "***")
        lines = text.splitlines()
        emit(json.dumps({"event": "kma_ecmwf_probe", "request": label, "status": response.status_code,
                         "bytes": len(response.content), "lines": len(lines)}))
        for line in lines[:MAX_LINES]:
            emit("  " + line[:200])
        sleep(1)
