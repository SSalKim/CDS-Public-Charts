"""probe-kma-obs: log what the two observation endpoints answer (layout, columns, a few rows).

Prints only the HTTP status, size, header lines and the first data rows; the key is masked and the
request URL is never printed.
"""
from datetime import datetime, timedelta, timezone
import json

from . import obs


def probe(session, auth_key, *, emit=print, now=None):
    now = now or datetime.now(timezone.utc)
    valid = (now - timedelta(hours=3)).replace(minute=0, second=0, microsecond=0)
    text = obs.fetch_text(session, obs.ASOS_URL, {"tm": obs.kst_tm(valid), "stn": "0", "help": "1"}, auth_key,
                          label="asos") or ""
    show("asos", text, emit)
    rows = obs.parse_asos(text)
    emit(json.dumps({"event": "probe_asos_parsed", "rows": len(rows), "wd_degrees_per_unit": obs.wind_unit(text),
                     "sample": [{"utc": when.isoformat(), "stn": stn, **row} for (when, stn), row in list(rows.items())[:3]]},
                    ensure_ascii=False))
    day = (now - timedelta(days=1)).strftime("%Y%m%d")
    params = {"YY": day[:4], "MM": day[4:6], "DD1": day[6:8], "DD2": day[6:8], "help": "1"}
    text = obs.fetch_text(session, obs.SONDE_URL, params, auth_key, label="sonde") or ""
    show("sonde", text, emit)
    ascents = obs.parse_sonde_raw(text)
    emit(json.dumps({"event": "probe_sonde_parsed", "ascents": len(ascents),
                     "stations": sorted({stn for stn, _ in ascents}),
                     "launches": sorted({launch.isoformat() for _, launch in ascents})[:12],
                     "first": {f"{stn}@{launch.isoformat()}": obs.standard_levels(levels)
                               for (stn, launch), levels in list(ascents.items())[:2]}}, ensure_ascii=False))


def show(kind, text, emit):
    lines = text.splitlines()
    headers = [line for line in lines if line.lstrip().startswith("#")][:40]
    data = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
    emit(json.dumps({"event": "probe_obs_text", "kind": kind, "lines": len(lines), "chars": len(text),
                     "headers": headers, "first_rows": data[:6], "last_rows": data[-2:]}, ensure_ascii=False))
