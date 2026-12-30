"""Meteogram stations: the viewer side-panel list (CDS aux-data.js kmaStations) plus every other ASOS
station (``panel: false``, used by verification and hidden from the meteogram list).

Coordinates and elevations come from KMA APIHUB ``stn_total.php?inf=SFC`` (user 12-18); stations it does
not list are left out. The key is never printed: no raise_for_status(), no request URL in logs or errors,
only the HTTP status, byte count and the response's own '#' header lines.
"""
import json
import re
import time

# (WMO id, side-panel label). A label starting with "- " is a station under the regional centre above it.
SIDE_PANEL = (
    ("47108", "108 서울"),
    ("47098", "- 098 동두천"),
    ("47099", "- 099 파주"),
    ("47110", "- 110 김포공항"),
    ("47112", "- 112 인천"),
    ("47113", "- 113 인천공항"),
    ("47119", "- 119 수원"),
    ("47203", "- 203 이천"),
    ("47551", "- 551 평택"),
    ("47102", "- 102 백령도"),
    ("47104", "104 북강릉"),
    ("47090", "- 090 속초"),
    ("47092", "- 092 양양공항"),
    ("47095", "- 095 철원"),
    ("47100", "- 100 대관령"),
    ("47101", "- 101 춘천"),
    ("47106", "- 106 동해"),
    ("47114", "- 114 원주"),
    ("47118", "- 118 원주공항"),
    ("47121", "- 121 영월"),
    ("47131", "131 청주"),
    ("47128", "- 128 청주공항"),
    ("47127", "- 127 충주"),
    ("47135", "- 135 추풍령"),
    ("47605", "- 605 영동"),
    ("47133", "133 대전"),
    ("47129", "- 129 서산"),
    ("47177", "- 177 홍성"),
    ("47239", "- 239 세종"),
    ("47232", "- 232 천안"),
    ("47235", "- 235 보령"),
    ("47146", "146 전주"),
    ("47140", "- 140 군산"),
    ("47172", "- 172 고창"),
    ("47251", "- 251 고창군"),
    ("47245", "- 245 정읍"),
    ("47247", "- 247 남원"),
    ("47701", "- 701 무주"),
    ("47156", "156 광주"),
    ("47158", "- 158 광주공항"),
    ("47165", "- 165 목포"),
    ("47163", "- 163 무안공항"),
    ("47168", "- 168 여수"),
    ("47167", "- 167 여수공항"),
    ("47169", "- 169 흑산도"),
    ("47170", "- 170 완도"),
    ("47174", "- 174 순천"),
    ("47175", "- 175 진도"),
    ("47268", "- 268 진도군"),
    ("47262", "- 262 나로도"),
    ("47266", "- 266 광양"),
    ("47710", "- 710 나주"),
    ("47143", "143 대구"),
    ("47142", "- 142 대구공항"),
    ("47130", "- 130 울진"),
    ("47136", "- 136 안동"),
    ("47137", "- 137 상주"),
    ("47138", "- 138 포항"),
    ("47139", "- 139 포항공항"),
    ("47279", "- 279 구미"),
    ("47283", "- 283 경주"),
    ("47115", "- 115 울릉도"),
    ("47096", "- 096 독도"),
    ("47159", "159 부산"),
    ("47152", "- 152 울산"),
    ("47151", "- 151 울산공항"),
    ("47153", "- 153 김해공항"),
    ("47155", "- 155 창원"),
    ("47255", "- 255 북창원"),
    ("47161", "- 161 사천공항"),
    ("47162", "- 162 통영"),
    ("47192", "- 192 진주"),
    ("47284", "- 284 거창"),
    ("47184", "184 제주"),
    ("47182", "- 182 제주공항"),
    ("47185", "- 185 고산"),
    ("47188", "- 188 성산"),
    ("47189", "- 189 서귀포"),
)
# 12-18: our key is answered only by apihub-pub (apihub.kma.go.kr timed out / 403 in Actions).
STN_INF_URLS = ("https://apihub-pub.kma.go.kr/api/typ01/url/stn_inf.php",
                "https://apihub.kma.go.kr/api/typ01/url/stn_inf.php")
STN_TOTAL_URL = "https://apihub-pub.kma.go.kr/api/typ01/url/stn_total.php"
# Regional centre by KMA forecast zone (stn_total FCT_ID, without its first digit: 2 = the zone's west coast), for the
# stations outside the side panel: the verification page lists every station under its centre (12-30, user).
CENTRES = (("1A", "47108"), ("1B", "47108"), ("1C1", "47131"), ("1C2", "47133"), ("1D", "47104"), ("1E", "47143"),
           ("1F1", "47146"), ("1F2", "47156"), ("1G", "47184"), ("1H1", "47143"), ("1H2", "47159"))
KOREA = {"south": 32.0, "north": 39.5, "west": 124.0, "east": 132.5}


def side_panel_stations():
    """[{id, stn, name, group}] in side-panel order; ``group`` is the regional centre's id."""
    result, group = [], None
    for wmo, label in SIDE_PANEL:
        child = label.startswith("- ")
        number, name = label.lstrip("- ").split(" ", 1)
        if not child:
            group = wmo
        result.append({"id": wmo, "stn": int(number), "name": name, "group": group})
    return result


def parse_stn_inf(text):
    """{stn: {lat, lon, elevation_m, name}} from stn_inf.php text output."""
    columns = None
    result = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            words = stripped.lstrip("#").split()
            if words and words[0] in ("STN_ID", "STN") and "LON" in words and "LAT" in words:
                columns = words
            continue
        parts = stripped.split()
        if not parts or not parts[0].isdigit():
            continue
        names = columns or ["STN_ID", "LON", "LAT", "STN_SP", "HT"]
        index = {name: position for position, name in enumerate(names)}
        try:
            lon, lat = float(parts[index["LON"]]), float(parts[index["LAT"]])
            elevation = float(parts[index["HT"]])
        except (KeyError, IndexError, ValueError):
            continue
        if not (KOREA["south"] <= lat <= KOREA["north"] and KOREA["west"] <= lon <= KOREA["east"]):
            continue
        entry = {"lat": round(lat, 5), "lon": round(lon, 5), "elevation_m": round(elevation, 2)}
        if "STN_KO" in index and index["STN_KO"] < len(parts):
            entry["kma_name"] = parts[index["STN_KO"]]
        # stn_inf lists a station's history; the last row is the current location.
        result[int(parts[0])] = entry
    return result


def fetch_stn_inf(session, auth_key, *, kinds=("SFC", "AWS"), emit=print):
    """Merge station information for each kind; the first kind wins for a station in both."""
    merged = {}
    for kind in kinds:
        text = None
        for base in STN_INF_URLS:
            for attempt in range(3):
                try:
                    response = session.get(base, params={"inf": kind, "stn": "", "tm": time.strftime("%Y%m%d%H%M"),
                                                         "help": "1", "authKey": auth_key}, timeout=(10, 60))
                except Exception as error:  # never let the URL (with authKey) reach a log
                    emit(json.dumps({"event": "meteogram_stn_inf", "kind": kind, "error": type(error).__name__}))
                    time.sleep(2 ** attempt)
                    continue
                body = response.content
                emit(json.dumps({"event": "meteogram_stn_inf", "kind": kind, "status": response.status_code,
                                 "bytes": len(body)}))
                if response.status_code == 200:
                    text = decode_text(body)
                    break
                time.sleep(2 ** attempt)
            if text is not None:
                break
        if text is None:
            continue
        for stn, entry in parse_stn_inf(text).items():
            merged.setdefault(stn, {**entry, "source": kind})
    return merged


def centre(zone):
    """The regional centre's id for a forecast zone code such as 11D10301, or None."""
    return next((found for prefix, found in CENTRES if (zone or "")[1:].startswith(prefix)), None)


def parse_stn_total(text, now_kst=None):
    """{stn: {lat, lon, elevation_m, kma_name, group}} from stn_total.php. The body is comma-separated with a
    ``#STN_ID,TM_ED,TM_ST,...`` column line (12-18); rows whose TM_ST..TM_ED (KST, YYYYMMDDHHMI, empty
    or zero end = still open) cover ``now_kst`` are current. Falls back to the whitespace stn_inf layout."""
    now = now_kst or time.strftime("%Y%m%d%H%M", time.gmtime(time.time() + 9 * 3600))
    columns, result = None, {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            body = stripped.lstrip("#").strip()
            if body.startswith("STN_ID,"):
                columns = [name.strip() for name in body.split(",")]
            continue
        if not stripped or columns is None:
            continue
        parts = [part.strip() for part in stripped.split(",")]
        row = dict(zip(columns, parts))
        if not row.get("STN_ID", "").isdigit():
            continue
        start, end = row.get("TM_ST", ""), row.get("TM_ED", "")
        if start.isdigit() and int(start) > 0 and start[:12] > now:
            continue
        if end.isdigit() and int(end) > 0 and end[:12] < now:
            continue
        try:
            lat, lon, elevation = float(row["LAT"]), float(row["LON"]), float(row["HT"])
        except (KeyError, ValueError):
            continue
        if not (KOREA["south"] <= lat <= KOREA["north"] and KOREA["west"] <= lon <= KOREA["east"]):
            continue
        result[int(row["STN_ID"])] = {"lat": round(lat, 5), "lon": round(lon, 5), "elevation_m": round(elevation, 2),
                                      "kma_name": row.get("STN_KO") or row["STN_ID"], "group": centre(row.get("FCT_ID"))}
    return result if columns is not None else parse_stn_inf(text)


def fetch_stn_total(session, auth_key, *, kind="SFC", emit=print):
    """{stn: {lat, lon, elevation_m, kma_name, source}} from stn_total.php, or {} when it failed."""
    for attempt in range(3):
        try:
            response = session.get(STN_TOTAL_URL, params={"inf": kind, "stn": "", "tm": "", "help": "1",
                                                          "authKey": auth_key}, timeout=(10, 60))
        except Exception as error:  # never let the URL (with authKey) reach a log
            emit(json.dumps({"event": "meteogram_stn_total", "error": type(error).__name__}))
            time.sleep(2 ** attempt)
            continue
        body = response.content
        emit(json.dumps({"event": "meteogram_stn_total", "status": response.status_code, "bytes": len(body)}))
        if response.status_code != 200:
            time.sleep(2 ** attempt)
            continue
        text = decode_text(body)
        header = [line.strip()[:200] for line in text.splitlines() if line.strip().startswith("#")][:40]
        emit(json.dumps({"event": "meteogram_stn_total_header", "lines": header}, ensure_ascii=False))
        samples = [line.strip()[:200] for line in text.splitlines() if line.strip() and not line.strip().startswith("#")][:3]
        emit(json.dumps({"event": "meteogram_stn_total_sample", "lines": samples}, ensure_ascii=False))
        info = {stn: {**entry, "source": kind} for stn, entry in parse_stn_total(text).items()}
        emit(json.dumps({"event": "meteogram_stn_total_parsed", "stations": len(info)}))
        return info
    return {}


def decode_text(body):
    for encoding in ("utf-8", "euc-kr"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    return body.decode("utf-8", errors="replace")


def build_stations(info, generated_at, source="KMA APIHUB stn_inf"):
    """Side-panel stations first (``panel: true``, the meteogram list), then every other ASOS (SFC)
    station (``panel: false``) so the station packs double as the verification forecasts (plan 12-18)."""
    stations, missing = [], []
    for station in side_panel_stations():
        entry = info.get(station["stn"])
        if entry is None:
            missing.append(station["id"])
            continue
        stations.append({**station, "panel": True, "lat": entry["lat"], "lon": entry["lon"],
                         "elevation_m": entry["elevation_m"], "source": entry.get("source")})
    listed = {station["stn"] for station in side_panel_stations()}
    for stn, entry in sorted(info.items()):
        if stn in listed or entry.get("source") not in ("SFC", "ASOS"):
            continue
        stations.append({"id": f"47{stn:03}", "stn": stn, "name": entry.get("kma_name") or str(stn), "group": entry.get("group"),
                         "panel": False, "lat": entry["lat"], "lon": entry["lon"],
                         "elevation_m": entry["elevation_m"], "source": entry["source"]})
    return {"format": 1, "generated_at": generated_at, "source": source, "stations": stations,
            "missing": missing}


def inside(station, box):
    return box["south"] <= station["lat"] <= box["north"] and box["west"] <= station["lon"] <= box["east"]
