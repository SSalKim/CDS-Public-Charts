"""One-off look at KMA APIHUB's KIM services before a KIM collector is written.

On 12-13 our general-user key got 403 on apihub.kma.go.kr and only file-name lists (no data) for
ECMWF on apihub-pub.kma.go.kr. This asks both hosts for the help pages of the KIM NetCDF
point-series and area services named in the plan, plus one small point request, so the variable
names, cycles and access level can be read off the log.

Only the HTTP status, byte count and the first lines of each response are printed; the key is
scrubbed from the text and never part of a log line (no raise_for_status, no request URL).
"""
from datetime import datetime, timedelta, timezone
import json
import time

from .stations import decode_text

HOSTS = (("pub", "https://apihub-pub.kma.go.kr/api/typ06/url"), ("main", "https://apihub.kma.go.kr/api/typ06/url"))
SERVICES = ("nwp_nc_tser_down.php", "nwp_nc_vars_down.php", "nwp_vars_down.php", "nwp_file_down.php")
MAX_LINES = 60


def requests_to_try(now):
    yesterday = (now - timedelta(days=1)).strftime("%Y%m%d")
    for host, base in HOSTS:
        for service in SERVICES:
            yield f"{host}_{service.split('.')[0]}_help", f"{base}/{service}", {"help": "1"}
        # One point (Seoul), 2 m temperature, first 12 h of yesterday's 12 UTC run.
        yield f"{host}_tser_sample", f"{base}/nwp_nc_tser_down.php", {
            "group": "KIMG", "data": "U", "vars": "T2m", "tmfc": f"{yesterday}12", "hf1": "0", "hf2": "12",
            "hf_int": "3", "lat": "37.5714", "lon": "126.9658", "help": "0"}


def probe(session, auth_key, *, now=None, emit=print, sleep=time.sleep):
    now = now or datetime.now(timezone.utc)
    for label, url, params in requests_to_try(now):
        try:
            response = session.get(url, params={**params, "authKey": auth_key}, timeout=(10, 60))
        except Exception as error:
            emit(json.dumps({"event": "kma_kim_probe", "request": label, "error": type(error).__name__}))
            continue
        text = decode_text(response.content).replace(auth_key, "***")
        lines = text.splitlines()
        emit(json.dumps({"event": "kma_kim_probe", "request": label, "status": response.status_code,
                         "bytes": len(response.content), "lines": len(lines)}))
        for line in lines[:MAX_LINES]:
            emit("  " + line[:200])
        sleep(1)
