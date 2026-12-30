"""KMA APIHUB observations for verification: ASOS hourly (kma_sfctm2) and raw radiosonde (upp_raw_down).

Endpoints chosen by the user 12-18. Their exact text layout is not yet confirmed from this side
(``probe-kma-obs`` prints it): the ASOS parser uses the documented kma_sfctm2 column order and
the 36-point wind-direction codes (``wind_unit``); the sonde parser finds its columns by name.

The key never reaches a log: no raise_for_status, no request URL in errors, only status and size.
ASOS times are KST in the request (``tm``) and in the answer; everything stored is UTC.
"""
from datetime import datetime, timedelta, timezone
import bz2
import io
import json
import math
import re
import tarfile
import time
import zipfile
import zlib

import requests

from .. import apihub_aux
from . import sonde_check

ASOS_URL = "https://apihub-pub.kma.go.kr/api/typ01/url/kma_sfctm2.php"
# Period query (12-21, user): tm1..tm2 with stn empty returns every station for every hour at once.
ASOS_PERIOD_URL = "https://apihub-pub.kma.go.kr/api/typ01/url/kma_sfctm3.php"
# Daily temperature statistics (12-21, user): observed morning minimum / daytime maximum.
STS_TA_URL = "https://apihub-pub.kma.go.kr/api/typ01/url/sts_ta.php"
SONDE_URL = "https://apihub-pub.kma.go.kr/api/typ01/url/upp_raw_down.php"
KST = timedelta(hours=9)
ATTEMPTS = 3
MAX_BYTES = 16 * 1024 * 1024
# kma_sfctm2/3 documented order: YYMMDDHHMI STN WD WS GST_WD GST_WS GST_TM PA PS PT PR TA TD HM PV RN
# RN_DAY RN_JUN RN_INT SD_HR3 SD_DAY SD_TOT ...; a "# YYMMDDHHMI STN ..." header row, when the answer has
# one, wins (``asos_columns``).
ASOS_COLUMNS = {"tm": 0, "stn": 1, "wd": 2, "ws": 3, "pa": 7, "ps": 8, "ta": 11, "td": 12, "hm": 13, "rn": 15,
                "rnd": 16, "sd3": 19, "sdt": 21}
ASOS_NAMES = {"wd": "WD", "ws": "WS", "pa": "PA", "ps": "PS", "ta": "TA", "td": "TD", "hm": "HM", "rn": "RN",
              "rnd": "RN_DAY", "sd3": "SD_HR3", "sdt": "SD_TOT"}
# sd3: 3-hour fresh snow (cm, at 3-hourly KST hours), sdt: snow depth (cm); 12-21, weekly guidance OBS snow.
# rnd: rain since 00:01 KST (mm), reported every hour in winter too, unlike rn (12-30, user). The 00 KST row still holds the
# whole day before; 01 KST starts again. The reader takes differences (viewer ``obsRain``).
# Of the stored days; a day of an older one is fetched again (2: wind direction in 36 points, 12-26; 3: rnd, 12-30).
ASOS_REV = 3
ASOS_FIELDS = ("ta", "td", "ps", "ws", "wd", "rn", "sd3", "sdt", "rnd")
ASOS_CHUNK_DAYS = 7  # days of one ``asos_days`` call
# Physical limits; outside them the value is dropped (missing flags are -9, -99, -999 ...).
LIMITS = {"ta": (-50.0, 50.0), "td": (-60.0, 40.0), "ps": (900.0, 1080.0), "ws": (0.0, 75.0),
          "wd": (0.0, 360.0), "rn": (0.0, 300.0), "rnd": (0.0, 1500.0), "sd3": (0.0, 200.0), "sdt": (0.0, 500.0)}
STANDARD_LEVELS = (850, 700, 500, 300, 200)
SONDE_HOURS = (0, 12)  # UTC
SONDE_REV = 2  # like ``ASOS_REV``, for the days the job still reads anyway (2: 300 and 200 hPa instead of 250, 12-26)
SONDE_FIELDS = ("t", "td", "z", "u", "v", "lat", "lon")
# Column name spellings accepted in the sonde header (upper-cased).
SONDE_ALIASES = {
    "stn": ("STN", "STN_ID", "STNID", "ID"),
    "tm": ("TM", "TM_LAUNCH", "TIME", "YYMMDDHHMI", "DATE"),
    "p": ("PA", "PRES", "PRS", "P", "PRESSURE"),
    "z": ("GH", "HGT", "HT", "Z", "GPH", "HEIGHT"),
    "t": ("TA", "TEMP", "T"),
    "td": ("TD", "DWPT", "DEWPT"),
    "rh": ("HM", "RH", "REH"),
    "wd": ("WD", "WDIR", "DRCT"),
    "ws": ("WS", "WSPD", "SPD"),
    "lat": ("LAT", "LATITUDE"),
    "lon": ("LON", "LONGITUDE"),
}
# Sonde launch time zone in the raw file: not yet confirmed (probe). UTC is the radiosonde norm.
SONDE_TIME_OFFSET = timedelta(0)


class ObsError(RuntimeError):
    """A request failed; the message never holds the request URL."""


class NoAnswer(ObsError):
    """No HTTP answer at all: a connect or read timeout, a dropped connection."""


def kst_tm(valid_utc):
    return (valid_utc + KST).strftime("%Y%m%d%H%M")


def _gunzip(body):
    """gzip members in a row; upp_raw_down appends newlines after the stream (probe 12-18), so
    anything after the last member that is not another member is ignored."""
    out = []
    while body[:2] == b"\x1f\x8b":
        inflater = zlib.decompressobj(wbits=31)
        out.append(inflater.decompress(body))
        out.append(inflater.flush())
        body = inflater.unused_data
    return b"".join(out)


def unpack(body):
    """Raw bytes of a possibly compressed answer (upp_raw_down came back compressed, probe 12-18):
    gzip / bzip2 / zip / tar members are joined in name order."""
    for _ in range(3):
        if body[:2] == b"\x1f\x8b":
            body = _gunzip(body)
        elif body[:3] == b"BZh":
            body = bz2.decompress(body)
        elif body[:4] == b"PK\x03\x04":
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                body = b"\n".join(archive.read(name) for name in sorted(archive.namelist()) if not name.endswith("/"))
        elif len(body) > 262 and body[257:262] == b"ustar":
            with tarfile.open(fileobj=io.BytesIO(body)) as archive:
                members = sorted((member for member in archive.getmembers() if member.isfile()), key=lambda m: m.name)
                body = b"\n".join(archive.extractfile(member).read() for member in members)
        else:
            break
    return body


def decode_text(body):
    body = unpack(body)
    for encoding in ("utf-8", "euc-kr"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


def fetch_text(session, url, params, auth_key, *, sleep=time.sleep, emit=None, label="obs"):
    """GET with the key (of several, ``apihub_aux.small_keys``, the next when a daily limit is spent); returns
    text or None when the answer is empty. Never logs the URL."""
    keys = apihub_aux.key_list(auth_key)
    ask = lambda key: session.get(apihub_aux.rehost(url, key), params={**params, "authKey": key}, timeout=(10, 90))
    if not keys:
        raise ObsError("KMA_APIHUB_AUTH_KEY is not set")
    for attempt in range(ATTEMPTS):
        try:
            response = apihub_aux.ask_small(ask, keys, emit)
        except requests.RequestException as error:
            if emit:
                emit({"event": "verify_obs_request", "kind": label, "error": type(error).__name__})
            if attempt == ATTEMPTS - 1:
                raise NoAnswer(f"{label} request failed: {type(error).__name__}") from None
            sleep(3 * (attempt + 1))
            continue
        body = response.content[:MAX_BYTES]
        if emit:
            emit({"event": "verify_obs_request", "kind": label, "status": response.status_code, "bytes": len(body)})
        if response.status_code == 200:
            return apihub_aux.hide(decode_text(body), keys)
        if response.status_code not in (429, 500, 502, 503, 504) or attempt == ATTEMPTS - 1:
            raise ObsError(f"{label} HTTP {response.status_code} {apihub_aux.refusal(response, keys)}".strip())
        sleep(3 * (attempt + 1))
    return None


def _number(text):
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _limited(name, value):
    low, high = LIMITS[name]
    return value if value is not None and low <= value <= high else None


def wind_unit(text):
    """Degrees per wind-direction code.

    The help block names the unit ("WD : 풍향 (36방위)", probe 12-18). An answer without it (help=0, as the period
    query asks) has the same codes 0-36, while the unit row under WD reads "16": that row is wrong and is not read.
    Until 12-26 it was, so every stored direction since 12-21 was code x 22.5 (``ASOS_REV``).
    """
    match = re.search(r"WD\s*:\s*풍향\s*\((\d+)\s*방위\)", text)
    if match:
        return {"16": 22.5, "36": 10.0}.get(match.group(1), 1.0)
    return 10.0


def asos_columns(text):
    """Column positions from the answer's "# YYMMDDHHMI STN ..." header row, else the documented order."""
    for line in text.splitlines():
        words = line.strip().lstrip("#").split()
        if len(words) > 10 and words[0] in ("YYMMDDHHMI", "TM") and words[1] == "STN":
            found = {"tm": 0, "stn": 1}
            for key, name in ASOS_NAMES.items():
                if name in words:
                    found[key] = words.index(name)
            if {"ta", "td", "ps", "ws", "wd", "rn"} <= found.keys():
                # The live header repeats short names ("RN RN RN RN SD SD SD", probe 12-21): names it does not
                # spell out keep the documented position.
                return {**ASOS_COLUMNS, **found}
    return dict(ASOS_COLUMNS)


def parse_asos(text):
    """{(utc datetime, stn): {ta, td, ps, ws, wd, rn, sd3, sdt, rnd}} from a kma_sfctm2 answer.

    RN is the hourly amount from April to October; from November to March it is the 3-hour amount at
    03, 06, ... 24 KST and -9 in between, so summing the hours of a 6 h (UTC 00/06/12/18) window gives
    the 6 h total either way. -9 (no rain recorded) counts as 0 when the station reported a
    temperature in the same row, otherwise as missing. RN_DAY (``rnd``) reads -9 the same way until the first rain of its day.
    """
    degrees = wind_unit(text)
    columns = asos_columns(text)
    result = {}
    for line in text.splitlines():
        parts = line.replace(",", " ").split()
        if len(parts) <= columns["rn"] or not re.fullmatch(r"\d{12}", parts[0]) or not parts[1].isdigit():
            continue
        valid = datetime.strptime(parts[0], "%Y%m%d%H%M").replace(tzinfo=timezone.utc) - KST
        row = {name: _number(parts[columns[name]]) if name in columns and columns[name] < len(parts) else None
               for name in ASOS_FIELDS}
        if row["wd"] is not None and row["wd"] >= 0:
            row["wd"] = (row["wd"] * degrees) % 360.0
        for name in ("ta", "td", "ps", "ws", "wd"):
            row[name] = _limited(name, row[name])
        for name in ("rn", "rnd"):
            rain = row[name]
            if rain is not None and rain < 0:
                rain = 0.0 if row["ta"] is not None else None
            row[name] = _limited(name, rain)
        # SD_HR3 is reported at 03, 06, ... 24 KST; -9 there with a temperature means no new snow.
        if row["sd3"] is not None and row["sd3"] < 0:
            row["sd3"] = 0.0 if row["ta"] is not None and (valid + KST).hour % 3 == 0 else None
        for name in ("sd3", "sdt"):  # other negatives (not observed) -> None
            row[name] = _limited(name, row[name])
        if row["td"] is not None and row["ta"] is not None and row["td"] > row["ta"] + 0.5:
            row["td"] = None
        result[valid, int(parts[1])] = row
    return result


# Consecutive failed hours after which a day fetch gives up. The host being unreachable otherwise costs
# 24 h x 3 attempts of connect timeouts (~20 min), which holds the verify concurrency group and with it
# the hourly obs runs behind it. The remaining hours are retried by the next run.
ASOS_GIVE_UP_AFTER = 3


def asos_period(session, auth_key, day, *, emit=None, sleep=time.sleep):
    """One UTC day of hourly ASOS obs in one kma_sfctm3 call (12-21, user: stn empty = every station,
    tm1..tm2 in KST). Returns the day record, or None when the call fails or holds no row (the caller
    then asks kma_sfctm2 hour by hour as before)."""
    start = datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc)
    params = {"tm1": kst_tm(start), "tm2": kst_tm(start + timedelta(hours=23)), "stn": "", "help": "0"}
    try:
        text = fetch_text(session, ASOS_PERIOD_URL, params, auth_key, sleep=sleep, emit=emit, label="asos_period")
    except ObsError:
        return None
    rows = {}
    for (when, stn), row in parse_asos(text or "").items():
        if start <= when < start + timedelta(days=1):
            rows.setdefault(f"{(when - start).seconds // 3600:02}", {})[str(stn)] = [row[name] for name in ASOS_FIELDS]
    if not rows:
        return None
    hours = {hour: dict(sorted(stations.items(), key=lambda item: int(item[0]))) for hour, stations in sorted(rows.items())}
    return {"format": 1, "date": day, "columns": list(ASOS_FIELDS), "hours": hours, "failed_hours": [],
            "source": "kma_sfctm3"}


def asos_days(session, auth_key, first, last, *, emit=None, sleep=time.sleep):
    """{day: record} of the UTC days ``first``..``last`` in one kma_sfctm3 call (12-26, user: do not ask day by day)."""
    start, end = (datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc) for day in (first, last))
    params = {"tm1": kst_tm(start), "tm2": kst_tm(end + timedelta(hours=23)), "stn": "", "help": "0"}
    text = fetch_text(session, ASOS_PERIOD_URL, params, auth_key, sleep=sleep, emit=emit, label="asos_period")
    days = {}
    for (when, stn), row in sorted(parse_asos(text or "").items()):
        if start <= when < end + timedelta(days=1):
            days.setdefault(when.strftime("%Y%m%d"), {}).setdefault(f"{when.hour:02}", {})[str(stn)] = [
                row[name] for name in ASOS_FIELDS]
    return {day: {"format": 1, "date": day, "columns": list(ASOS_FIELDS), "hours": hours, "failed_hours": [],
                  "source": "kma_sfctm3"} for day, hours in days.items()}


def asos_day(session, auth_key, day, *, emit=None, sleep=time.sleep):
    """One UTC day of hourly ASOS obs: {"format", "date", "columns", "hours": {"HH": {stn: [...]}}}.
    One period call (``asos_period``) first; hour by hour (kma_sfctm2) only when that fails.
    ``no_answer`` is set when no hour came back and every request failed without an HTTP answer."""
    record = asos_period(session, auth_key, day, emit=emit, sleep=sleep)
    if record is not None:
        return record
    start = datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc)
    hours, failed, streak, answered = {}, [], 0, False
    for hour in range(24):
        if streak >= ASOS_GIVE_UP_AFTER:
            failed.extend(range(hour, 24))
            if emit:
                emit({"event": "verify_obs_gave_up", "kind": "asos", "date": day, "from_hour": hour})
            break
        valid = start + timedelta(hours=hour)
        try:
            text = fetch_text(session, ASOS_URL, {"tm": kst_tm(valid), "stn": "0", "help": "0"}, auth_key,
                              sleep=sleep, emit=emit, label="asos")
        except ObsError as error:
            answered = answered or not isinstance(error, NoAnswer)
            failed.append(hour)
            streak += 1
            continue
        streak, answered = 0, True
        rows = {stn: row for (when, stn), row in parse_asos(text or "").items() if when == valid}
        if rows:
            hours[f"{hour:02}"] = {str(stn): [row[name] for name in ASOS_FIELDS] for stn, row in sorted(rows.items())}
    record = {"format": 1, "date": day, "columns": list(ASOS_FIELDS), "hours": hours, "failed_hours": failed}
    return record if answered else {**record, "no_answer": True}


# --- daily temperature statistics (sts_ta, 12-21 user) ----------------------------------------
# Observed morning minimum (03:01-09:00 KST) and daytime maximum (09:01-18:00 KST) for the weekly
# guidance OBS triangles; the API states the same windows as the viewer's model triangles. Probe
# 12-21: disp=0 is CSV with a "# YMD STN_ID ... =" header row, rows only for days that have ended (KST).
TA_STAT_COLUMNS = ("mrng_tmn", "mrng_time", "dytm_tmx", "dytm_time")
TA_STAT_NAMES = {"mrng_tmn": "MRNG_TMN", "mrng_time": "MRNG_TMN_OCUR_TMA", "dytm_tmx": "DYTM_TMX",
                 "dytm_time": "DYTM_TMX_OCUR_TMA"}


def parse_ta_stats(text):
    """{KST date "YYYYMMDD": {stn: [morning min, its time "HHMM", daytime max, its time]}} (missing -> None)."""
    columns = None
    result = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            words = stripped.lstrip("#").replace(",", " ").replace("=", " ").split()
            if words[:2] == ["YMD", "STN_ID"]:
                columns = {name: words.index(label) for name, label in TA_STAT_NAMES.items() if label in words}
            continue
        if columns is None or len(columns) < len(TA_STAT_NAMES):
            continue
        parts = stripped.rstrip("=").replace(",", " ").split()
        if len(parts) <= max(columns.values()) or not re.fullmatch(r"\d{8}", parts[0]) or not parts[1].isdigit():
            continue
        values = []
        for name in TA_STAT_COLUMNS:
            token = parts[columns[name]]
            if name.endswith("time"):
                values.append(token if re.fullmatch(r"\d{4}", token) else None)
            else:
                values.append(_limited("ta", _number(token)))
        if values[0] is None:
            values[1] = None
        if values[2] is None:
            values[3] = None
        if values[0] is None and values[2] is None:
            continue
        result.setdefault(parts[0], {})[str(int(parts[1]))] = values
    return result


def ta_stats(session, auth_key, first, last, *, emit=None, sleep=time.sleep):
    """KST days ``first``..``last`` ("YYYYMMDD") of sts_ta in one call -> parse_ta_stats result."""
    text = fetch_text(session, STS_TA_URL, {"tm1": first, "tm2": last, "stn_id": "0", "help": "0", "disp": "0"},
                      auth_key, sleep=sleep, emit=emit, label="sts_ta")
    return parse_ta_stats(text or "")


def asos_lookup(day_files):
    """{(utc datetime, stn): {field: value}} from stored day files."""
    result = {}
    for record in day_files:
        if not record:
            continue
        start = datetime.strptime(record["date"], "%Y%m%d").replace(tzinfo=timezone.utc)
        columns = record["columns"]
        for hour, rows in record["hours"].items():
            valid = start + timedelta(hours=int(hour))
            for stn, values in rows.items():
                result[valid, int(stn)] = dict(zip(columns, values))
    return result


# --- radiosonde ------------------------------------------------------------------------------
def dewpoint_from_rh(t_c, rh):
    gamma = math.log(max(min(rh, 100.0), 0.1) / 100.0) + 17.67 * t_c / (t_c + 243.5)
    return 243.5 * gamma / (17.67 - gamma)


def _sonde_columns(words):
    upper = [word.upper() for word in words]
    columns = {}
    for name, aliases in SONDE_ALIASES.items():
        for alias in aliases:
            if alias in upper:
                columns[name] = upper.index(alias)
                break
    return columns


def _sonde_time(token):
    digits = re.sub(r"\D", "", token)
    for size, pattern in ((14, "%Y%m%d%H%M%S"), (12, "%Y%m%d%H%M"), (10, "%Y%m%d%H")):
        if len(digits) >= size:
            try:
                return datetime.strptime(digits[:size], pattern).replace(tzinfo=timezone.utc) - SONDE_TIME_OFFSET
            except ValueError:
                return None
    return None


KNOT = 0.514444
SONDE_BLOCK_COLUMNS = {"p": "P(hPa)", "t": "T(C)", "rh": "U(%)", "ws": "Wspd(knot)", "wd": "Wdir(deg)",
                       "lon": "Lon(deg)", "lat": "Lat(deg)", "z": "Geo(gpm)", "td": "Dew(deg)", "asc": "Asc(m/m)"}


def parse_sonde_files(text):
    """{(stn, launch utc): [level dicts]} from the upp_raw_down archive (probe 12-18): one text file per
    sounding, each "Date: <KST> (UTC <launch>) Number of probe: ...", "Station No : 47102", then a
    "Time(min:sec) P(hPa) T(C) U(%) Wspd(knot) Wdir(deg) Lon(deg) Lat(deg) Alt(m) Geo(gpm) Dew(deg)
    Asc(m/m)" table of 1 s rows. A launch comes as an ascent file and a descent file (Asc < 0); only
    the ascent up to its highest point is kept, and of two ascents of one launch the longer one."""
    ascents = {}
    lines = text.splitlines()
    starts = [n for n, line in enumerate(lines) if line.startswith("Date:")] + [len(lines)]
    for begin, end in zip(starts, starts[1:]):
        block = lines[begin:end]
        match = re.search(r"UTC\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})", block[0])
        station = next((re.search(r"Station\s+No\s*:\s*(\d+)", line) for line in block[:12]
                        if re.search(r"Station\s+No\s*:", line)), None)
        header = next((n for n, line in enumerate(block) if "P(hPa)" in line and "T(C)" in line), None)
        if not match or not station or header is None:
            continue
        launch = datetime.strptime(" ".join(match.groups()), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        names = block[header].split()
        index = {key: names.index(label) for key, label in SONDE_BLOCK_COLUMNS.items() if label in names}
        if not {"p", "t"} <= index.keys():
            continue
        rows = []
        for line in block[header + 1:]:
            parts = line.split()
            if len(parts) < len(names):
                continue
            value = lambda key: _number(parts[index[key]]) if key in index else None
            level = {"p": value("p"), "z": value("z"), "t": value("t"), "td": value("td"), "rh": value("rh"),
                     "wd": value("wd"), "ws": value("ws"), "lat": value("lat"), "lon": value("lon"), "asc": value("asc")}
            if level["ws"] is not None and level["ws"] >= 0:
                level["ws"] *= KNOT
            rows.append(level)
        rising = [row["asc"] for row in rows if row["asc"] is not None]
        if not rows or (rising and sorted(rising)[len(rising) // 2] < 0):
            continue  # descent file
        heights = [row["z"] if row["z"] is not None else -1e9 for row in rows]
        top = max(range(len(rows)), key=heights.__getitem__)
        levels = [{key: value for key, value in row.items() if key != "asc"} for row in rows[:top + 1]
                  if row["p"] is not None and 50 <= row["p"] <= 1100]
        key = (int(station.group(1)) % 1000, launch)
        if levels and len(levels) > len(ascents.get(key, [])):
            ascents[key] = levels
    return ascents


def parse_sonde_raw(text):
    """{(stn, launch utc): [level dicts]} from upp_raw_down text. The archive of per-sounding files
    goes to ``parse_sonde_files``; otherwise columns are found by name in the last '#' header line
    that names a pressure and a temperature column."""
    if re.search(r"^Date:.*UTC", text[:2000], re.M):
        return parse_sonde_files(text)
    columns = None
    ascents, rows = {}, []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        words = stripped.lstrip("#").replace(",", " ").split()
        found = _sonde_columns(words)
        if {"p", "t", "stn", "tm"} <= found.keys() and not any(re.fullmatch(r"-?\d+(\.\d+)?", w) for w in words[:2]):
            columns = found
            continue
        if stripped.startswith("#") or columns is None:
            continue
        parts = stripped.replace(",", " ").split()
        if len(parts) <= max(columns.values()):
            continue
        launch = _sonde_time(parts[columns["tm"]])
        stn = re.sub(r"\D", "", parts[columns["stn"]])
        if launch is None or not stn:
            continue
        value = lambda name: _number(parts[columns[name]]) if name in columns else None
        level = {"p": value("p"), "z": value("z"), "t": value("t"), "td": value("td"), "rh": value("rh"),
                 "wd": value("wd"), "ws": value("ws"), "lat": value("lat"), "lon": value("lon")}
        if level["p"] is None or not 50 <= level["p"] <= 1100:
            continue
        rows.append((int(stn) % 1000, launch, level))
    # A row's time may be the launch time or the time at that level: rows of one station belong to
    # one ascent until the station changes or the time runs more than 3 h past the ascent's first row.
    current = None
    for stn, when, level in rows:
        if current is None or current[0] != stn or when - current[1] > timedelta(hours=3) or when < current[1]:
            current = (stn, when)
        ascents.setdefault(current, []).append(level)
    return ascents


def _valid(value, low, high):
    return value is not None and low <= value <= high


def standard_levels(levels, wanted=STANDARD_LEVELS):
    """Interpolate an ascent linearly in ln(p) to the standard levels; wind as u/v."""
    clean = []
    for level in levels:
        t = level["t"] if _valid(level["t"], -100, 50) else None
        td = level["td"] if _valid(level["td"], -120, 50) else None
        if td is None and t is not None and _valid(level["rh"], 0.5, 100):
            td = dewpoint_from_rh(t, level["rh"])
        u = v = None
        if _valid(level["ws"], 0, 150) and _valid(level["wd"], 0, 360):
            rad = math.radians(level["wd"])
            u, v = -level["ws"] * math.sin(rad), -level["ws"] * math.cos(rad)
        clean.append({"lnp": math.log(level["p"]), "t": t, "td": td,
                      "z": level["z"] if _valid(level["z"], -500, 20000) else None, "u": u, "v": v,
                      "lat": level["lat"] if _valid(level["lat"], -90, 90) else None,
                      "lon": level["lon"] if _valid(level["lon"], -180, 360) else None})
    clean.sort(key=lambda item: -item["lnp"])
    result = {}
    for pressure in wanted:
        target = math.log(pressure)
        out = {}
        for name in SONDE_FIELDS:
            # clean runs from the surface up (ln p falling): the nearest level on each side.
            below = next((item for item in reversed(clean) if item["lnp"] >= target and item[name] is not None), None)
            above = next((item for item in clean if item["lnp"] <= target and item[name] is not None), None)
            if below is None or above is None:
                continue
            # Never bridge a gap wider than ~60 hPa around the level.
            if below["lnp"] - above["lnp"] > 0.12:
                continue
            if below["lnp"] == above["lnp"]:
                out[name] = below[name]
            else:
                weight = (below["lnp"] - target) / (below["lnp"] - above["lnp"])
                out[name] = below[name] + weight * (above[name] - below[name])
        if "t" in out or "z" in out or "u" in out:
            result[str(pressure)] = {name: round(value, 4 if name in ("lat", "lon") else 2) for name, value in out.items()}
    return result


def sonde_ascents(session, auth_key, day, *, emit=None, sleep=time.sleep):
    """{(stn, launch utc): [level dicts]} of the raw archive of ``day``; empty when it does not come."""
    params = {"YY": day[:4], "MM": day[4:6], "DD1": day[6:8], "DD2": day[6:8], "help": "0"}
    try:
        text = fetch_text(session, SONDE_URL, params, auth_key, sleep=sleep, emit=emit, label="sonde") or ""
    except ObsError as error:
        if emit:
            emit({"event": "verify_sonde_raw_failed", "date": day, "error": str(error)})
        text = ""
    return parse_sonde_raw(text)


def sonde_hours(ascents, day, *, synoptic=SONDE_HOURS, wanted=STANDARD_LEVELS, early=timedelta(hours=2), late=timedelta(minutes=30)):
    """{hour: {stn: levels}} of the ascents launched from ``early`` before to ``late`` after a ``synoptic`` hour (UTC) of
    ``day``, at the ``wanted`` levels."""
    start = datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc)
    result = {}
    for (stn, launch), levels in ascents.items():
        # The synoptic hour this launch is for (launches run ~40 min early).
        nominal = next((when for when in (start + timedelta(hours=hour) for hour in synoptic) if -late <= when - launch <= early), None)
        if nominal is None:
            continue
        # Descent records repeat pressures after the burst; keep the ascending part only.
        ascending, lowest = [], None
        for level in levels:
            if lowest is not None and level["p"] > lowest + 1:
                break
            ascending.append(level)
            lowest = level["p"] if lowest is None else min(lowest, level["p"])
        values = standard_levels(ascending, wanted)
        if values:
            result.setdefault(nominal.strftime("%H"), {})[str(stn)] = values
    return result


def sonde_day(session, auth_key, day, *, emit=None, sleep=time.sleep):
    """The day's record: its 00 and 12 UTC ascents at standard levels."""
    ascents = sonde_ascents(session, auth_key, day, emit=emit, sleep=sleep)
    if not ascents:
        return sonde_temp_day(session, auth_key, day, emit=emit, sleep=sleep)
    result = sonde_hours(ascents, day)
    if emit:
        emit({"event": "verify_sonde_day", "date": day, "ascents": len(ascents),
              "kept": sum(len(rows) for rows in result.values())})
    return {"format": 1, "date": day, "levels": list(STANDARD_LEVELS), "hours": result}


TEMP_URL = "https://apihub-pub.kma.go.kr/api/typ01/url/upp_temp.php"


def parse_upp_temp(text):
    """{(stn, utc): {level: {...}}} from upp_temp (probe 12-18): YYMMDDHHMI(UTC) STN PA GH TA TD WD WS FLAG,
    -999 missing, FLAG position 2 = standard level. No positions: the launch site stands in."""
    result = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 9 or not re.fullmatch(r"\d{12}", parts[0]) or len(parts[8]) < 2 or parts[8][1] != "1":
            continue
        pressure = _number(parts[2])
        if pressure is None or int(round(pressure)) not in STANDARD_LEVELS:
            continue
        when = datetime.strptime(parts[0], "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
        value = lambda n, low, high: (lambda x: x if _valid(x, low, high) else None)(_number(parts[n]))
        t, td, z = value(4, -100, 50), value(5, -120, 50), value(3, -500, 20000)
        ws, wd = value(7, 0, 150), value(6, 0, 360)
        level = {"t": t, "td": td, "z": z}
        if ws is not None and wd is not None:
            rad = math.radians(wd)
            level["u"], level["v"] = round(-ws * math.sin(rad), 2), round(-ws * math.cos(rad), 2)
        level = {name: value for name, value in level.items() if value is not None}
        if level:
            result.setdefault((int(parts[1]) % 1000, when), {})[str(int(round(pressure)))] = level
    return result


def sonde_temp_day(session, auth_key, day, *, emit=None, sleep=time.sleep):
    """Fallback when the raw archive is missing: upp_temp standard levels at 00 and 12 UTC (no drift)."""
    start = datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc)
    result = {}
    for hour in (0, 12):
        when = start + timedelta(hours=hour)
        try:
            text = fetch_text(session, TEMP_URL, {"tm": when.strftime("%Y%m%d%H%M"), "stn": "0", "pa": "0", "help": "0"},
                              auth_key, sleep=sleep, emit=emit, label="upp_temp") or ""
        except ObsError:
            continue
        for (stn, valid), levels in parse_upp_temp(text).items():
            if valid == when:
                result.setdefault(f"{hour:02d}", {})[str(stn)] = levels
    if emit:
        emit({"event": "verify_sonde_day", "date": day, "source": "upp_temp",
              "kept": sum(len(rows) for rows in result.values())})
    return {"format": 1, "date": day, "levels": list(STANDARD_LEVELS), "source": "upp_temp", "hours": result}


def sonde_lookup(day_files):
    """{(utc datetime, stn): {level: {t, td, z, u, v, lat, lon}}} of the regular stations (``sonde_check``)."""
    result = {}
    for record in day_files:
        if not record:
            continue
        start = datetime.strptime(record["date"], "%Y%m%d").replace(tzinfo=timezone.utc)
        for hour, rows in record["hours"].items():
            for stn, levels in rows.items():
                if int(stn) in sonde_check.STATIONS:
                    result[start + timedelta(hours=int(hour)), int(stn)] = levels
    return result


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
