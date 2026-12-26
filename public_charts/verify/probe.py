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
    try:
        text = obs.fetch_text(session, obs.ASOS_URL, {"tm": obs.kst_tm(valid), "stn": "0", "help": "1"}, auth_key,
                              label="asos") or ""
    except obs.ObsError as error:  # the sonde part still runs
        emit(json.dumps({"event": "probe_asos_failed", "error": str(error)}))
        text = ""
    show("asos", text, emit)
    rows = obs.parse_asos(text)
    emit(json.dumps({"event": "probe_asos_parsed", "rows": len(rows), "wd_degrees_per_unit": obs.wind_unit(text),
                     "sample": [{"utc": when.isoformat(), "stn": stn, **row} for (when, stn), row in list(rows.items())[:3]]},
                    ensure_ascii=False))
    day = (now - timedelta(days=1)).strftime("%Y%m%d")
    params = {"YY": day[:4], "MM": day[4:6], "DD1": day[6:8], "DD2": day[6:8], "help": "1"}
    response = session.get(obs.SONDE_URL, params={**params, "authKey": auth_key}, timeout=(10, 90))
    raw = response.content
    emit(json.dumps({"event": "probe_sonde_raw", "status": response.status_code, "bytes": len(raw),
                     "magic": raw[:16].hex(), "content_type": response.headers.get("Content-Type"),
                     "disposition": response.headers.get("Content-Disposition")}))
    text = obs.decode_text(raw).replace(auth_key, "***") if response.status_code == 200 else ""
    show("sonde", text, emit)
    lines = text.splitlines()
    starts = [n for n, line in enumerate(lines) if line.startswith("Date:")]
    emit(json.dumps({"event": "probe_sonde_layout", "files": len(starts),
                     "stations": [lines[n + 2].strip() for n in starts if n + 2 < len(lines)][:80],
                     "dates": [lines[n][:60] for n in starts][:80],
                     "head": lines[:70], "second_file_head": lines[starts[1]:starts[1] + 40] if len(starts) > 1 else []},
                    ensure_ascii=False))
    ascents = obs.parse_sonde_raw(text)
    temp_tm = (now - timedelta(hours=12)).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        temp = obs.fetch_text(session, obs.SONDE_URL.replace("upp_raw_down.php", "upp_temp.php"),
                              {"tm": temp_tm.strftime("%Y%m%d%H%M"), "stn": "0", "pa": "0", "help": "1"},
                              auth_key, label="upp_temp") or ""
        show("upp_temp", temp, emit)
    except obs.ObsError as error:
        emit(json.dumps({"event": "probe_upp_temp_failed", "error": str(error)}))
    emit(json.dumps({"event": "probe_sonde_parsed", "ascents": len(ascents),
                     "stations": sorted({stn for stn, _ in ascents}),
                     "launches": sorted({launch.isoformat() for _, launch in ascents})[:12],
                     "first": {f"{stn}@{launch.isoformat()}": obs.standard_levels(levels)
                               for (stn, launch), levels in list(ascents.items())[:2]}}, ensure_ascii=False))


def kim_file_opens(session, key, cycle):
    """Whether the key may read KIM's whole files (``nwp_file_down``, the API of the ECMWF files): the first bytes
    of one 30 MB file, or the refusal as an error."""
    from .. import apihub_aux, sources as base
    from ..meteogram import kim
    try:
        with session.get(kim.BASE, params={"nwp": kim.NWP, "sub": kim.SUB, "tmfc": cycle, "ef": "003", "authKey": key},
                         timeout=(10, 60), stream=True) as response:
            if response.status_code != 200:
                raise obs.ObsError(f"KIM file HTTP {response.status_code} {apihub_aux.message(response, [key])}".strip())
            head = next(response.iter_content(200), b"")
    except base.requests.RequestException as error:
        raise obs.NoAnswer(f"KIM file request failed: {type(error).__name__}") from None
    if head.startswith(b"\x89HDF"):
        return True
    raise obs.ObsError(f"KIM file answered: {apihub_aux.hide(' '.join(head.decode('euc-kr', 'replace').split()), [key])[:120]}")


def check_small_keys(session, keys, emit, now=None):
    """Whether each key may read what the small calls ask for: surface observations, daily extremes, soundings and
    KIM (each is a product of its own to apply for). True, false (refused or useless) or null (no answer)."""
    from .. import sources as base
    from ..meteogram.kim_api import KimApi
    day = ((now or datetime.now(timezone.utc)) - timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
    date, hour = day.strftime("%Y%m%d"), obs.kst_tm(day)
    reads = {
        "surface": lambda key: obs.parse_asos(obs.fetch_text(session, obs.ASOS_PERIOD_URL, {
            "tm1": hour, "tm2": hour, "stn": "", "help": "0"}, key, emit=emit, label="asos_period")),
        "surface_hour": lambda key: obs.parse_asos(obs.fetch_text(session, obs.ASOS_URL, {
            "tm": hour, "stn": "0", "help": "0"}, key, emit=emit, label="asos")),
        "extremes": lambda key: obs.ta_stats(session, key, date, date, emit=emit),
        "sonde": lambda key: obs.parse_sonde_raw(obs.fetch_text(session, obs.SONDE_URL, {
            "YY": date[:4], "MM": date[4:6], "DD1": date[6:], "DD2": date[6:], "help": "0"}, key, emit=emit,
            label="sonde")),
        "kim": lambda key: KimApi(session, key).get(date + "00", 3, "t2m"),
        "kim_file": lambda key: kim_file_opens(session, key, date + "00")}
    good = True
    for number, key in enumerate(keys, 1):
        found = {}
        for name, read in reads.items():
            try:
                found[name] = bool(read(key))
            except (obs.NoAnswer, base.SourceDeferred):
                found[name] = None
            except Exception as error:      # the messages of these readers never hold the key or the URL
                found[name] = False
                emit({"event": "apihub_small_key_error", "key": number, "read": name, "error": str(error)[:160]})
        emit({"event": "apihub_small_key_check", "key": number, "of": len(keys), **found})
        good = good and all(found.values())
    return good


def show(kind, text, emit):
    lines = text.splitlines()
    headers = [line for line in lines if line.lstrip().startswith("#")][:40]
    data = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
    emit(json.dumps({"event": "probe_obs_text", "kind": kind, "lines": len(lines), "chars": len(text),
                     "headers": headers, "first_rows": data[:6], "last_rows": data[-2:]}, ensure_ascii=False))


def probe_kim_upper(session, auth_key, *, emit=print, now=None):
    """probe-kma-kim-upper: the box API's pressure group (data=P): help text, then each candidate
    variable name for one lead, with the NetCDF layout (variables, shapes, pressure axis) or the text answer."""
    import io
    from ..meteogram.kim_api import BASE
    from .upper import KIM_AREA, KIM_NAMES
    now = now or datetime.now(timezone.utc)
    start = (now - timedelta(hours=12)).replace(minute=0, second=0, microsecond=0)
    cycle = start.replace(hour=12 if start.hour >= 12 else 0).strftime("%Y%m%d%H")
    base = {"group": "KIMG", "data": "P", "tmfc": cycle, "dataType": "NC", **KIM_AREA}

    def call(params, label):
        try:
            response = session.get(BASE, params={**params, "authKey": auth_key}, timeout=(10, 60))
        except Exception as error:
            emit(json.dumps({"event": "probe_kim_upper", "label": label, "error": type(error).__name__}))
            return None
        body = response.content
        record = {"event": "probe_kim_upper", "label": label, "status": response.status_code, "bytes": len(body)}
        if body.startswith(b"\x89HDF"):
            import h5py
            with h5py.File(io.BytesIO(body), "r") as data:
                layout = {}
                data.visititems(lambda name, item: layout.__setitem__(name, {
                    "shape": list(getattr(item, "shape", ()) or ()),
                    "dims": [dim.label for dim in getattr(item, "dims", [])] if hasattr(item, "dims") else None,
                    "attrs": {key: str(value)[:60] for key, value in list(item.attrs.items())[:8]}}))
                record["layout"] = layout
                for key in ("lev", "level", "plev", "pres", "pressure", "isobaric", "p"):
                    if key in data and data[key].ndim == 1:
                        record["levels"] = [float(value) for value in data[key][()]]
        else:
            record["text"] = body[:1500].decode("euc-kr", errors="replace").replace(auth_key, "***")
        emit(json.dumps(record, ensure_ascii=False))
        return body

    call({**base, "help": "1"}, "help")
    call({**base, "vars": "T", "hf": "12", "lvl_lst": "850,700"}, "T@850,700")
    for kind, names in KIM_NAMES.items():
        for name in names:
            body = call({**base, "vars": name, "hf": "12", "lvl_lst": "850"}, f"{kind}:{name}@850")
            if body and body.startswith(b"\x89HDF"):
                break


def probe_obs_v2(session, auth_key, *, emit=print, now=None):
    """probe-kma-obs-v2 (12-21, user): the period ASOS endpoint ``kma_sfctm3`` (stn empty = all stations)
    and the daily temperature statistics ``sts_ta`` (observed morning minimum / daytime maximum).
    Prints the help header and a few rows of each; the key is masked."""
    now = now or datetime.now(timezone.utc)
    end = (now + obs.KST - timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=3)
    import os
    import time as clock
    main = (os.environ.get("KMA_APIHUB_AUTH_KEY") or "").strip()
    period = {"tm1": start.strftime("%Y%m%d%H%M"), "tm2": end.strftime("%Y%m%d%H%M"), "stn": "", "help": "1"}
    for label, url, key, params in (("sfctm2_aux", obs.ASOS_URL, auth_key, {"tm": end.strftime("%Y%m%d%H%M"), "stn": "0", "help": "0"}),
                                    ("sfctm3_aux", obs.ASOS_PERIOD_URL, auth_key, period),
                                    ("sfctm3_aux_stn0", obs.ASOS_PERIOD_URL, auth_key, {**period, "stn": "0"}),
                                    ("sfctm3_main", obs.ASOS_PERIOD_URL, main, period)):
        if not key:
            continue
        began = clock.monotonic()
        try:
            text = obs.fetch_text(session, url, params, key, label=label) or ""
            lines = text.splitlines()
            emit(json.dumps({"event": "probe_obs_text", "kind": label, "seconds": round(clock.monotonic() - began, 1),
                             "lines": len(lines), "chars": len(text), "head": lines[:40], "last_rows": lines[-3:]},
                            ensure_ascii=False))
        except obs.ObsError as error:
            emit(json.dumps({"event": "probe_obs_v2_failed", "kind": label, "seconds": round(clock.monotonic() - began, 1),
                             "error": str(error)}))
    for label, url, params in (
            ("sfctm3", obs.ASOS_PERIOD_URL, {"tm1": start.strftime("%Y%m%d%H%M"), "tm2": end.strftime("%Y%m%d%H%M"),
                                             "stn": "", "help": "1"}),
            ("sts_ta", obs.STS_TA_URL, {"tm1": (end - timedelta(days=3)).strftime("%Y%m%d"),
                                        "tm2": end.strftime("%Y%m%d"), "stn_id": "0", "help": "1", "disp": "1"}),
            ("sts_ta_disp0", obs.STS_TA_URL, {"tm1": (end - timedelta(days=1)).strftime("%Y%m%d"),
                                              "tm2": end.strftime("%Y%m%d"), "stn_id": "0", "help": "1", "disp": "0"})):
        try:
            text = obs.fetch_text(session, url, params, auth_key, label=label) or ""
        except obs.ObsError as error:
            emit(json.dumps({"event": "probe_obs_v2_failed", "kind": label, "error": str(error)}))
            continue
        lines = text.splitlines()
        emit(json.dumps({"event": "probe_obs_text", "kind": label, "lines": len(lines), "chars": len(text),
                         "head": lines[:60], "last_rows": lines[-3:]}, ensure_ascii=False))
