"""Native public GRIB grids, with explicit cycles, units and accumulation windows."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import threading
import time
import uuid
from urllib.parse import urlsplit

import eccodes as ec
import numpy as np
import requests
from urllib3.util.retry import Retry
from urllib3.exceptions import HTTPError as RawHTTPError
from . import npz

GRAVITY = 9.80665
LEVELS = (200, 300, 500, 700, 850, 925)
# (south, north, west, east): when set (the meteogram collector, 12-21), every decoded field is cut to
# this box, the box grib_stage stages, so staged and downloaded fields share their axes.
DECODE_BOX = None
check_cancelled = lambda: None
BOUNDS = (-5, 85, 20, 220)
ECMWF_BASES = ("https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
               "https://storage.googleapis.com/ecmwf-open-data", "https://data.ecmwf.int/forecasts")
GFS_BASES = ("https://noaa-gfs-bdp-pds.s3.amazonaws.com",
             "https://nomads.ncep.noaa.gov/pub/data/nccf/com/gfs/prod")
# NOMADS only. The noaa-nws-graphcastgfs-pds bucket is not a mirror: on 2026-12-14 its
# 2026121400 run differed from NOMADS by up to 39 K in 2 m T and posted ~4 h later, so a
# fallback would silently mix another run into a cycle.
AIGFS_BASES = ("https://nomads.ncep.noaa.gov/pub/data/nccf/com/aigfs/prod",)
CANADA_BASES = ("https://dd.weather.gc.ca", "https://hpfx.collab.science.gc.ca")
MODELS = {
    "aifs": {"name": "ECMWF AIFS-Single (N320)", "grid": .25, "interval": 6, "rain": 6, "max_hour": 360,
             "attribution":"Data Sourced from ECMWF (CC BY 4.0)"},
    "gfs": {"name": "NCEP GFS (C768 L127)", "grid": .25, "interval": 3, "rain": 3, "max_hour": 360,
            "attribution":"Data Sourced from NOAA NCEP","thermal_merge_version":3,"precipitation_source":"sflux"},
    "aigfs": {"name": "NCEP AIGFS (0.25\u00b0)", "grid": .25, "interval": 6, "rain": 6, "max_hour": 360,
              "attribution":"Data Sourced from NOAA NCEP","thermal_merge_version":3},
    "cmc": {"name": "CMC GDPS (GEM 0.135\u00b0 L84)", "grid": .15, "interval": 3, "rain": 3,
            "attribution":"Data Sourced from ECCC MSC"},
    "ecmwf": {"name": "ECMWF IFS (TCo1279 L137)", "grid": .25, "interval": 3, "rain": 3,
              "max_hour": 360, "attribution": "Data Sourced from ECMWF (CC BY 4.0)"},
    # The 0.1 deg open data of ECMWF 06/18Z, cut to Korea (policy.ECMWF_FINE).
    "ecmwf01": {"name": "ECMWF IFS (TCo1279 L137)", "grid": .1, "interval": 3, "rain": 3,
                "max_hour": 144, "attribution": "Data Sourced from ECMWF (CC BY 4.0)"},
    "icon": {"name": "DWD ICON (R03B07 L120)", "grid": .125, "interval": 3, "rain": 3,
             "max_hour": 180, "attribution": "Data sourced from DWD (CC BY 4.0)"},
    "ukmo": {"name":"UKMO (UM N1280 L70)","grid":.140625,"interval":3,"rain":3,
             "max_hour":168,"attribution":"Data sourced from UK Met Office (CC BY-SA 4.0)"},
}
FAMILIES = {"z": "geopotential", "gh": "geopotential", "HGT": "geopotential",
            "t": "temperature", "TMP": "temperature", "u": "wind_u", "UGRD": "wind_u",
            "v": "wind_v", "VGRD": "wind_v", "q": "specific_humidity", "SPFH": "specific_humidity",
            "w":"vertical_velocity","VVEL":"vertical_velocity"}


class NotReady(RuntimeError):
    """A missing file or required variable can be retried by the next polling pass."""


class SnowfallUnavailable(NotReady):
    """A complete ECMWF/AIFS inventory without native snowfall (sf); callers may diagnose it instead."""


class SourceDeferred(NotReady):
    def __init__(self, reason="source_transfer_budget"):
        super().__init__(reason)
        self.reason = reason


def forecast_hours(model, cycle=None):
    """The leads with charts. ``cycle``: AIFS and AIGFS are 3-hourly to 84 h from policy.AI_3H_CUTOVER; without
    it (Meteogram, verification) the hours the model itself publishes."""
    from . import policy
    interval = 3 if policy.ai_3h(model, cycle) else MODELS[model]["interval"]
    return tuple(range(0, 85, interval)) + (90, 96) + tuple(range(108, MODELS[model].get("max_hour",240)+1, 12))


def native_steps(model, upto):
    """Accumulation boundaries the source publishes, 0..upto (ECMWF IFS is 6-hourly after 144 h)."""
    if model in {"ecmwf", "ecmwf01"}:
        steps = list(range(0, 145, 3)) + list(range(150, 361, 6))
    else:
        steps = list(range(0, upto + 1, MODELS[model]["rain"]))
    return [step for step in steps if step <= upto]


def accumulation_hours(model,hour,cycle=None):
    hours=forecast_hours(model,cycle)
    index=hours.index(hour)
    return hour-hours[index-1] if index else None


def snow_window_ends(model, upto):
    """Ends of the display windows whose rain sets one SR snow depth (policy.kma_snow_window)."""
    hours = forecast_hours(model)
    if upto not in hours:
        raise ValueError("SR snow windows end at displayed leads")
    return [hour for hour in hours if 0 < hour <= upto]


def required_fields(model=None, upper_level=None):
    levels = LEVELS if upper_level is None else tuple(level for level in LEVELS if level not in (200, 300) or level == upper_level)
    if upper_level not in (None, 200, 300):
        raise ValueError("Unsupported upper level")
    result = {f"{family}_{level}" for level in levels
              for family in ("geopotential", "temperature", "wind_u", "wind_v")}
    result |= {f"specific_humidity_{level}" for level in (700, 850, 925)}
    result |= {"pressure_msl"}
    if model is not None:
        result.add("terrain_height")
        if model != "aigfs":
            result.add("surface_pressure")
    return result


# Pressure levels integrated for precipitable water where a model publishes no column total
# (AIFS, AIGFS, CMC; UKMO in ukmo.py). Above 300 hPa a tropical column holds well under 1 mm.
PW_LEVELS = (1000, 925, 850, 700, 600, 500, 400, 300)
NATIVE_PW_MODELS = frozenset({"gfs", "ecmwf", "ecmwf01", "icon"})


def product_fields(model, cycle=None):
    """Extra inputs of the anltpw/anlsfc charts, read with the surface phase, not the upper-air base.

    Every model gets 2 m temperature and 10 m wind. Precipitable water is the model's own column total
    where it publishes one (GFS PWAT, IFS tcwv, ICON TQV) and otherwise specific humidity on PW_LEVELS.
    The 2 m dewpoint is the model's own except AIGFS, whose operational (NOMADS) files have none: it is
    carried down from 1000/925/850 hPa like the winter charts' humidity (extended_sources).
    GFS reads none of them here from policy.GFS_OWN_GRIDS_CUTOVER: they come from the finer sflux
    file, on their own grid (extended_sources.gfs_product_fields).
    """
    from . import policy
    if cycle is not None and policy.gfs_own_grids(model, cycle):
        return set()
    result = {"temperature_2m", "wind_u_10m", "wind_v_10m"}
    if model in NATIVE_PW_MODELS:
        result.add("precipitable_water")
    else:
        result |= {f"specific_humidity_{level}" for level in PW_LEVELS}
    if model == "aigfs":
        result.add("temperature_1000")
    else:
        result.add("dewpoint_2m")
    return result


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


# NOMADS refuses a client after about 120 requests a minute. An AIGFS lead reads 31 messages of a pressure file, and
# an interpolated lead (ai3h) four such files: 160 requests, against 28 for a lead of the 6-hourly charts (12-29 06Z:
# refused from 09:38 to 09:55). Joined over gaps of 2 MB a file takes 6 requests and 46 MB instead of 37.
JOIN_GAP_BYTES = 2*1000**2
JOIN_LIMIT_BYTES = 24*1000**2


class HttpCache:
    def __init__(self, root, *, deadline=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "CDS-public-grid-test/1.0"
        self.requests = 0
        self.bytes = 0
        self.hits = 0
        self.field_cache_hits = 0
        self.records = []
        self.deadline = deadline
        self._local = threading.local()
        self.observed_sources = set()

    @property
    def context(self):
        """Event labels for the calling thread, so fields read in parallel keep their own labels."""
        return getattr(self._local, "context", {})

    @context.setter
    def context(self, value):
        self._local.context = value

    def file_size(self, url):
        # A compressed NOMADS HEAD can report 20 bytes for a multi-MB GRIB.
        deadline = min(time.monotonic()+30, self.deadline or float("inf"))
        for attempt in range(3):
            check_cancelled()
            if time.monotonic() >= deadline:
                raise SourceDeferred()
            try:
                with self.session.get(url, headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"},
                                      stream=True, timeout=(5, 10)) as response:
                    self.requests += 1
                    if response.status_code in (404, 410):
                        raise NotReady(f"HTTP {response.status_code}: {url}")
                    if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                        time.sleep(min(30, max(2, Retry().get_retry_after(response) or 3)))
                        continue
                    response.raise_for_status()
                    match = re.fullmatch(r"bytes 0-0/([1-9]\d*)", response.headers.get("Content-Range", ""))
                    if response.status_code != 206 or not match or response.content != b"G":
                        raise ValueError("Invalid GRIB file-size probe")
                    self.bytes += 1
                    return int(match[1])
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)

    @staticmethod
    def _bounded_body(response, deadline):
        chunks, size = [], 0
        try:
            while True:
                check_cancelled()
                if time.monotonic() >= deadline:
                    raise requests.ReadTimeout("Source transfer exceeded its elapsed-time budget")
                chunk = response.raw.read1(65536,decode_content=True)
                if not chunk:
                    return b"".join(chunks)
                size += len(chunk)
                if size > 64*1024**2:
                    raise ValueError("Source message exceeds its byte limit")
                chunks.append(chunk)
        except RawHTTPError:
            raise requests.ConnectionError("Source stream failed") from None

    def _cache_file(self, url, byte_range):
        return self.root / (hashlib.sha256(f"{url}|{byte_range}".encode()).hexdigest() + ".bin")

    def get_joined(self, url, ranges, *, gap=JOIN_GAP_BYTES, limit=JOIN_LIMIT_BYTES):
        """Bring the messages at ``ranges`` into the cache with few requests: neighbours at most ``gap`` bytes
        apart come in one, the bytes between them included. ``get`` then finds each message."""
        groups = []
        for first, last in sorted(set(ranges)):
            path = self._cache_file(url, (first, last))
            if path.exists() and path.with_suffix(".json").exists():
                continue
            if groups and first-groups[-1][-1][1]-1 <= gap and last-groups[-1][0][0] < limit:
                groups[-1].append((first, last))
            else:
                groups.append([(first, last)])
        for group in groups:
            if len(group) > 1:   # a single message is left to ``get``
                self.get(url, (group[0][0], group[-1][1]), cache=False, parts=group)

    def get(self, url, byte_range=None, *, cache=True, attempts=3, timeout=(10, 15), total_timeout=45, parts=None):
        """``parts``: the messages inside ``byte_range``; each is checked and cached under its own range."""
        check_cancelled()
        if attempts < 1:
            raise ValueError("At least one HTTP attempt is required")
        path = self._cache_file(url, byte_range)
        meta = path.with_suffix(".json")
        def valid_payload(value):
            if byte_range is None and not url.endswith(".grib2"):
                return True
            return (len(value)>=20 and value.startswith(b"GRIB") and value.endswith(b"7777")
                    and int.from_bytes(value[8:16],"big")==len(value))

        if cache and path.exists() and meta.exists():
            record = json.loads(meta.read_text(encoding="utf-8"))
            value = path.read_bytes()
            if len(value) == record["bytes"] and hashlib.sha256(value).hexdigest() == record["sha256"] and valid_payload(value):
                self.hits += 1
                self.records.append(record)
                return value
        headers = {} if byte_range is None else {"Range": f"bytes={byte_range[0]}-{byte_range[1]}",
                                                "Accept-Encoding": "identity"}
        started=time.monotonic()
        deadline = min(started+(total_timeout or 45), self.deadline or float("inf"))
        for attempt in range(attempts):
            response = None
            try:
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    raise SourceDeferred()
                bounded_timeout = tuple(min(value, max(.1, remaining)) for value in timeout)
                requested_at=datetime.now(timezone.utc).isoformat()
                response = self.session.get(url, headers=headers, timeout=bounded_timeout, stream=True)
                self.requests += 1
                if response.status_code in (404, 410):
                    raise NotReady(f"HTTP {response.status_code}: {url}")
                if 300 <= response.status_code < 400:
                    # NOMADS answers throttled or maintenance requests with a small redirect page
                    # instead of data. That is a temporary source state, not a corrupt forecast.
                    print(json.dumps({"event":"source_redirected",**self.context,
                                      "source_host":urlsplit(url).hostname,
                                      "http_status":response.status_code}),flush=True)
                    raise SourceDeferred("source_redirect")
                if response.status_code in (429, 500, 502, 503, 504) and attempt < attempts-1:
                    time.sleep(min(max(0,deadline-time.monotonic()),30,max(2,Retry().get_retry_after(response) or 3)))
                    continue
                response.raise_for_status()
                detected_at=datetime.now(timezone.utc).isoformat()
                source_id=hashlib.sha256(url.encode()).hexdigest()
                if source_id not in self.observed_sources:
                    self.observed_sources.add(source_id)
                    print(json.dumps({"event":"source_detected",**self.context,"scope":"response_headers",
                                      "source_id":source_id,"source_host":urlsplit(url).hostname,
                                      "request_started_at":requested_at,"detected_at":detected_at,
                                      "last_modified":response.headers.get("Last-Modified")}),flush=True)
                value = self._bounded_body(response,deadline) if response.raw is not None else response.content
                break
            except (requests.ConnectionError, requests.Timeout):
                if attempt == attempts-1:
                    raise
                time.sleep(min(2 ** attempt,max(0,deadline-time.monotonic())))
            finally:
                if response is not None:
                    response.close()
        self.bytes += len(value)
        if byte_range is not None:
            first, last = byte_range
            if response.status_code != 206 or len(value) != last-first+1:
                print(json.dumps({"event":"source_response_rejected",**self.context,
                                  "source_host":urlsplit(url).hostname,"http_status":response.status_code,
                                  "expected_bytes":last-first+1,"received_bytes":len(value)}),flush=True)
                raise ValueError(f"Invalid byte-range response: {url}")
            if not response.headers.get("Content-Range", "").startswith(f"bytes {first}-{last}/"):
                print(json.dumps({"event":"source_response_rejected",**self.context,
                                  "source_host":urlsplit(url).hostname,"http_status":response.status_code,
                                  "reason":"content_range"}),flush=True)
                raise ValueError(f"Incorrect Content-Range: {url}")
        messages = ([(byte_range, value)] if parts is None else
                    [((start, end), value[start-byte_range[0]:end-byte_range[0]+1]) for start, end in parts])
        if not all(valid_payload(message) for _, message in messages):
            raise NotReady(f"GRIB message is not fully published yet: {url}")
        record = {"url": url, "range": byte_range, "bytes": len(value),
                  "last_modified": response.headers.get("Last-Modified"), "etag": response.headers.get("ETag"),
                  "observed_at": datetime.now(timezone.utc).isoformat(),
                  "source_id":source_id,"request_started_at":requested_at,"detected_at":detected_at,
                  "sha256": hashlib.sha256(value).hexdigest()}
        if parts is None:
            self.records.append(record)
        print(json.dumps({"event":"source_received",**self.context,"source_host":urlsplit(url).hostname,
                          "observed_at":record["observed_at"],"last_modified":record["last_modified"],
                          "source_id":source_id,"request_started_at":requested_at,"detected_at":detected_at,
                          "bytes":len(value),"seconds":round(time.monotonic()-started,3),
                          "kind":"inventory" if url.endswith((".idx",".index")) else "field"}),flush=True)
        if cache or parts:
            for part, message in messages:
                path = self._cache_file(url, part)
                temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
                temporary.write_bytes(message)
                temporary.replace(path)
                atomic_json(path.with_suffix(".json"), {**record, "range": part, "bytes": len(message),
                                                        "sha256": hashlib.sha256(message).hexdigest()})
        return value


def ncep_index(text):
    entries = []
    for line in text.splitlines():
        parts = line.split(":")
        if len(parts) < 6 or not parts[0].isdigit():
            continue
        entries.append({"offset": int(parts[1]), "parameter": parts[3], "level": parts[4],
                        "description": parts[5]})
    for current, following in zip(entries, entries[1:]):
        current["length"] = following["offset"] - current["offset"]
    return entries


def ncep_field(entry):
    name, level = entry["parameter"], entry["level"]
    near={("TMP","2 m above ground"):"temperature_2m",("SPFH","2 m above ground"):"specific_humidity_2m",
          ("RH","2 m above ground"):"relative_humidity_2m",("DPT","2 m above ground"):"dewpoint_2m",
          ("UGRD","10 m above ground"):"wind_u_10m",("VGRD","10 m above ground"):"wind_v_10m",
          ("CSNOW","surface"):"categorical_snow",("CRAIN","surface"):"categorical_rain",
          ("CICEP","surface"):"categorical_ice_pellets",("CFRZR","surface"):"categorical_freezing_rain",
          ("CPOFP","surface"):"frozen_precipitation_percent",
          ("LAND","surface"):"land_mask",
          ("PWAT","entire atmosphere (considered as a single layer)"):"precipitable_water"}
    if (name,level) in near:
        return near[name,level] if "ave" not in entry["description"] else None
    if name == "PRMSL" and level == "mean sea level":
        return "pressure_msl"
    if name == "APCP" and level == "surface":
        return "precipitation"
    if name == "HGT" and level == "surface":
        return "terrain_height"
    if name == "PRES" and level == "surface":
        return "surface_pressure"
    match = re.fullmatch(r"(\d+) mb", level)
    if match and name in FAMILIES:
        return f"{FAMILIES[name]}_{match[1]}"
    return None


def choose_ncep(entries, wanted):
    selected = {}
    for entry in entries:
        key = ncep_field(entry)
        if key not in wanted:
            continue
        if key == "precipitation" and key in selected:
            # Prefer the shortest published accumulation over a run-total field.
            if accumulation_start(entry["description"]) <= accumulation_start(selected[key]["description"]):
                continue
        selected[key] = entry
    missing = wanted - selected.keys()
    if missing:
        raise NotReady(f"NCEP inventory lacks {sorted(missing)}")
    return selected


def accumulation_start(description):
    match = re.match(r"(\d+)-(\d+) (hour|day)", description)
    return int(match[1]) * (24 if match[3] == "day" else 1) if match else 0


@dataclass
class Decoded:
    values: np.ndarray
    latitude: np.ndarray
    longitude: np.ndarray
    metadata: dict


def decode(message, cycle, hour, key):
    handle = ec.codes_new_from_message(message)
    try:
        def get(name, default=None):
            try:
                return ec.codes_get(handle, name)
            except ec.CodesInternalError:
                return default
        meta = {name: get(name) for name in ("dataDate", "dataTime", "endStep", "startStep", "stepType",
                                             "stepUnits", "units", "shortName", "typeOfLevel", "level",
                                             "Ni", "Nj", "N", "gridType", "uvRelativeToGrid", "discipline",
                                             "parameterCategory", "parameterNumber", "tablesVersion", "numberOfMissing",
                                             "packingError", "bitsPerValue")}
        if str(meta["dataDate"]) != cycle[:8] or int(meta["dataTime"] or 0) != int(cycle[8:]) * 100:
            raise ValueError(f"Wrong cycle in {key}: {meta}")
        if int(meta["endStep"]) != hour or meta["stepUnits"] not in (1, "h"):
            raise ValueError(f"Wrong forecast step in {key}: {meta}")
        gaussian_keys={"precipitation_rate","precipitable_water","temperature_2m","specific_humidity_2m","surface_pressure","wind_u_10m","wind_v_10m",
                       "terrain_height","land_mask","frozen_precipitation_percent"}
        if meta["gridType"] != "regular_ll" and not (key in gaussian_keys and meta["gridType"]=="regular_gg"):
            raise ValueError(f"Unsupported source grid: {meta}")
        if key.startswith("wind_") and meta["uvRelativeToGrid"] not in (0, None):
            raise ValueError("Earth-relative wind components are required")
        if "_" in key and key.rsplit("_", 1)[1].isdigit():
            if meta["typeOfLevel"] != "isobaricInhPa" or int(meta["level"]) != int(key.rsplit("_", 1)[1]):
                raise ValueError(f"Wrong pressure level in {key}: {meta}")
        shape = int(meta["Nj"]), int(meta["Ni"])
        lat = np.asarray(ec.codes_get_array(handle, "latitudes")).reshape(shape)[:, 0]
        lon = np.asarray(ec.codes_get_array(handle, "longitudes")).reshape(shape)[0, :] % 360
        values = np.asarray(ec.codes_get_values(handle)).reshape(shape)
        south, north, west, east = BOUNDS
        yi = np.flatnonzero((lat >= south-.001) & (lat <= north+.001))
        xi = np.flatnonzero((lon >= west-.001) & (lon <= east+.001))
        yi, xi = yi[np.argsort(lat[yi])], xi[np.argsort(lon[xi])]
        values = values[np.ix_(yi, xi)].astype(np.float32)
        unit = str(meta["units"])
        if key == "terrain_height":
            if unit in ("m**2 s**-2", "m2 s-2"):
                values /= GRAVITY
            elif unit not in ("m", "gpm"):
                raise ValueError(f"Unknown terrain-height unit: {unit}")
        elif key.startswith("geopotential"):
            if unit in ("gpm", "m"):
                values *= GRAVITY
            elif unit not in ("m**2 s**-2", "m2 s-2"):
                raise ValueError(f"Unknown geopotential unit: {unit}")
        elif key.startswith("temperature") and unit != "K":
            raise ValueError(f"Unknown temperature unit: {unit}")
        elif key.startswith("wind_") and unit not in ("m s**-1", "m s-1"):
            raise ValueError(f"Unknown wind unit: {unit}")
        elif key.startswith("specific_humidity") and unit not in ("kg kg**-1", "kg kg-1", "kg/kg"):
            raise ValueError(f"Unknown humidity unit: {unit}")
        elif key=="dewpoint_2m" and unit!="K":
            raise ValueError(f"Unknown dewpoint unit: {unit}")
        elif key=="precipitable_water" and unit not in ("kg m**-2","kg m-2","mm"):
            raise ValueError(f"Unknown precipitable water unit: {unit}")
        elif key=="relative_humidity_2m" and unit!="%":
            raise ValueError(f"Unknown relative humidity unit: {unit}")
        elif key.startswith("vertical_velocity") and unit not in ("Pa s**-1","Pa s-1"):
            raise ValueError(f"Expected pressure vertical velocity, not geometric wind: {unit}")
        elif key in ("pressure_msl","surface_pressure") and unit != "Pa":
            raise ValueError(f"Unknown MSLP unit: {unit}")
        elif key == "precipitation_rate":
            if unit not in ("kg m**-2 s**-1", "kg m-2 s-1") or meta["stepType"]!="avg":
                raise ValueError(f"Expected a time-averaged precipitation mass flux: {meta}")
        elif key in ("precipitation","snowfall_water_equivalent"):
            # CMC's older WMO table 4 encodes 0/1/8 (total precipitation, kg/m2),
            # which recent ecCodes versions sometimes expose as an unknown name.
            if unit == "unknown" and (meta["discipline"], meta["parameterCategory"], meta["parameterNumber"]) == (0, 1, 8):
                unit = "kg m**-2"
                meta["units_resolved_from_wmo_4_2"] = unit
            if unit == "m" or key == "snowfall_water_equivalent" and unit == "m of water equivalent":
                values *= 1000
            elif unit not in ("kg m**-2", "mm", "kg m-2"):
                raise ValueError(f"Unknown precipitation unit: {unit}")
            if meta["stepType"] != "accum":
                raise ValueError(f"Precipitation is not an accumulation: {meta}")
        if key == "precipitation_type" and meta["stepType"] != "instant":
            raise ValueError(f"Precipitation type must be an instantaneous code field: {meta}")
        if key in ("precipitation", "snowfall_water_equivalent", "precipitation_rate"):
            error = float(meta.get("packingError") or 0)
            if not np.isfinite(error) or error < 0:
                raise ValueError("Invalid precipitation packing error")
            meta["packing_error"] = error * (1000 if unit in {"m", "m of water equivalent"} else 1)
        if meta["numberOfMissing"] or not np.isfinite(values).all() or np.any(np.abs(values) >= 1e15):
            raise ValueError(f"Missing or invalid data in {key}")
        result = Decoded(values, lat[yi], lon[xi], meta)
        if DECODE_BOX is not None and not reading_whole():
            from .grib_stage import crop
            result = crop(result, DECODE_BOX)
        return result
    finally:
        ec.codes_release(handle)


_whole = threading.local()


@contextmanager
def whole_fields():
    """In this thread, GRIB messages are read from their source and stay whole in the meteogram process too, which
    otherwise takes the charts' Korea part (grib_stage) or cuts to it (``DECODE_BOX``): ai3h needs the whole area."""
    _whole.on = True
    try:
        yield
    finally:
        _whole.on = False


def reading_whole():
    return getattr(_whole, "on", False)


def decode_message(client, url, byte_range, cycle, hour, key):
    """``decode(client.get(url, byte_range), ...)`` through the chart -> meteogram stage (grib_stage):
    the meteogram takes a field the charts already decoded instead of downloading it; the charts record
    what they decode for it."""
    from . import grib_stage
    reader = grib_stage.READER
    if reader is not None and not reading_whole():
        hit = reader.lookup(url, byte_range, cycle, hour, key)
        if hit is not None:
            return Decoded(np.array(hit.values, dtype=np.float32), np.array(hit.latitude), np.array(hit.longitude),
                           dict(hit.metadata))
    field = decode(client.get(url, byte_range), cycle, hour, key)
    recorder = grib_stage.RECORDER
    if recorder is not None:
        recorder.add(url, byte_range, cycle, hour, key, field)
    return field


# A mirror that cannot even be connected to (every attempt failed to connect) is tried last for
# a while, so each later file does not wait about 33 s for it first. In run 1499 dd.weather.gc.ca
# was unreachable from the hosted helper for every CMC file while hpfx answered in 0.1 s.
MIRROR_DEMOTE_SECONDS = 600
_mirror_lock = threading.Lock()
_demoted_mirrors = {}


def mirror_order(urls):
    now = time.monotonic()
    with _mirror_lock:
        demoted = {host for host, until in _demoted_mirrors.items() if until > now}
    return sorted(urls, key=lambda url: urlsplit(url).hostname in demoted)


def demote_mirror(url, error):
    host = urlsplit(url).hostname
    with _mirror_lock:
        fresh = _demoted_mirrors.get(host, 0) <= time.monotonic()
        _demoted_mirrors[host] = time.monotonic()+MIRROR_DEMOTE_SECONDS
    if fresh:
        print(json.dumps({"event":"source_mirror_demoted","source_host":host,"error":type(error).__name__,
                          "seconds":MIRROR_DEMOTE_SECONDS}),flush=True)


class Provider:
    def __init__(self, model, client, *, apihub="nhem", interpolate=False):
        """``interpolate``: also answer for the hours between AIFS's and AIGFS's 6-hourly output (ai3h, from
        policy.AI_3H_CUTOVER). Only the charts ask for it: Meteogram, extremes and verification read what the
        model publishes.

        ``apihub``: the KMA APIHUB grid ECMWF 00/12 UTC uses when switched on (apihub_ecmwf.use);
        "nhem" (0.25 deg) for the chart base, "asia" (0.1 deg, Korea) for regional diagnostics,
        False for open data only."""
        self.model, self.client, self.apihub, self.interpolate = model, client, apihub, interpolate

    def fetch(self, cycle, hour, wanted):
        """The decoded fields of one lead."""
        from . import policy
        if self.interpolate and policy.ai_3h(self.model, cycle):
            from . import ai3h
            if hour > 0:
                if not hasattr(self, "_ai3h"):
                    self._ai3h = ai3h.Interpolator(self)
                return self._ai3h.fetch(cycle, hour, wanted)
        return self.published(cycle, hour, wanted)

    def published(self, cycle, hour, wanted):
        """The fields as the model publishes them."""
        self.client.context={"model":self.model,"cycle":cycle,"hour":hour}
        if self.model == "icon":
            from .icon import IconProvider
            if not hasattr(self, "_icon"):
                self._icon = IconProvider(self.client)
            return self._icon.fetch(cycle, hour, wanted)
        if self.model in {"aifs", "ecmwf"}:
            return self.ecmwf(cycle, hour, wanted)
        if self.model == "ecmwf01":
            return self.ecmwf_fine(cycle, hour, wanted)
        if self.model in ("gfs", "aigfs"):
            return self.noaa(cycle, hour, wanted)
        return self.canada(cycle, hour, wanted)

    @staticmethod
    def _mirrors(urls, retrieve):
        failures = []
        for url in mirror_order(urls) if len(urls) > 1 else urls:
            try:
                return retrieve(url)
            except (NotReady, requests.RequestException, ValueError, ec.CodesInternalError) as error:
                failures.append(error)
                if len(urls) > 1 and isinstance(error, requests.ConnectionError):
                    demote_mirror(url, error)
        transient = lambda error: isinstance(error, (requests.ConnectionError, requests.Timeout)) or (
            isinstance(error, requests.HTTPError) and error.response is not None and
            error.response.status_code in {429, 500, 502, 503, 504})
        if any(isinstance(error, NotReady) for error in failures) and all(
                isinstance(error, NotReady) or transient(error) for error in failures):
            deferred=next((error for error in failures if isinstance(error,SourceDeferred)),None)
            if deferred is not None:
                raise SourceDeferred(deferred.reason) from deferred
            absent=next((error for error in failures if isinstance(error,SnowfallUnavailable)),None)
            if absent is not None:
                raise SnowfallUnavailable(str(absent)) from absent
            raise NotReady("Source mirrors are not ready; transient mirror errors will also be retried") from failures[-1]
        if failures and all(transient(error) for error in failures):
            raise SourceDeferred("source_mirrors_transient") from failures[-1]
        # A real data/permission failure must not turn into an ordinary pending run.
        raise next((error for error in failures if not isinstance(error, NotReady)), failures[-1])

    def _inventory(self, url):
        return self.client.get(url, cache=False, attempts=1, timeout=(5, 15))

    def ecmwf(self, cycle, hour, wanted):
        if self.apihub and self.model == "ecmwf":
            from . import apihub_ecmwf
            covered = apihub_ecmwf.korea if self.apihub == "asia" else apihub_ecmwf.use
            if covered(self.model, cycle, self.client.root):
                return apihub_ecmwf.fetch(self.client, cycle, hour, wanted, self.apihub)
        family = "ifs" if self.model == "ecmwf" else "aifs-single"
        relative = (f"{cycle[:8]}/{cycle[8:]}z/{family}/0p25/oper/"
                    f"{cycle}0000-{hour}h-oper-fc.grib2")
        return self._mirrors([f"{base}/{relative}" for base in ECMWF_BASES],
                             lambda url: self._ecmwf_file(url, cycle, hour, wanted))

    def ecmwf_fine(self, cycle, hour, wanted):
        """ECMWF open data at 0.1 deg: pressure levels (-pl) and surface (-sfc) are separate files. Each
        global field is cut to the Korea region as it is decoded (the asia grid of the 00/12Z charts)."""
        from .apihub_ecmwf import KOREA
        south, north, west, east = KOREA

        def cut(field):
            lat, lon = np.round(field.latitude, 6), np.round(field.longitude, 6)
            rows = np.flatnonzero((lat >= south) & (lat <= north))
            cols = np.flatnonzero((lon >= west) & (lon <= east))
            return Decoded(field.values[np.ix_(rows, cols)], lat[rows], lon[cols], field.metadata)

        upper = {key for key in wanted if key.rsplit("_", 1)[-1].isdigit()}
        result = {}
        for part, keys in (("sfc", set(wanted)-upper), ("pl", upper)):
            if keys:
                relative = f"{cycle[:8]}/{cycle[8:]}z/ifs/0p1/oper/{cycle}0000-{hour}h-oper-fc-{part}.grib2"
                result.update(self._mirrors([f"{base}/{relative}" for base in ECMWF_BASES],
                                            lambda url: self._ecmwf_file(url, cycle, hour, keys, cut)))
        return result

    def _ecmwf_file(self, url, cycle, hour, wanted, cut=None):
        entries = [json.loads(line) for line in self._inventory(url.replace(".grib2", ".index")).decode().splitlines() if line.strip()]
        selected = {}
        for item in entries:
            parameter = item.get("param")
            key = {"msl": "pressure_msl", "tp": "precipitation","sp":"surface_pressure",
                   "2t":"temperature_2m","2d":"dewpoint_2m","10u":"wind_u_10m","10v":"wind_v_10m",
                   "sf":"snowfall_water_equivalent","ptype":"precipitation_type",
                   "lsm":"land_mask","tcwv":"precipitable_water"}.get(parameter)
            if parameter=="z" and item.get("levtype")=="sfc":
                key="terrain_height"
            if item.get("levtype") == "pl" and parameter in FAMILIES:
                key = f"{FAMILIES[parameter]}_{item.get('levelist')}"
            if key not in wanted:
                continue
            if "_offset" not in item or "_length" not in item:
                raise NotReady("ECMWF index is incomplete")
            if "/ifs/0p1/" in url and parameter == "z" and item.get("levtype") == "pl" and key in selected:
                continue  # gh and z are the same height; at 0.1 deg gh is 3 MB smaller
            selected[key] = item
        if wanted - selected.keys():
            if (wanted-selected.keys()=={"snowfall_water_equivalent"} and
                    any(item.get("param")=="tp" and item.get("levtype")=="sfc" for item in entries)):
                # The file is complete (tp is listed) but sf is not disseminated (seen from 2026113012).
                raise SnowfallUnavailable("ECMWF inventory has no native snowfall (sf)")
            raise NotReady(f"ECMWF inventory lacks {sorted(wanted-selected.keys())}")
        result = {}
        for key, item in selected.items():
            offset, length = int(item["_offset"]), int(item["_length"])
            if offset < 0 or length <= 0:
                raise NotReady("ECMWF index has an incomplete byte range")
            field = decode_message(self.client, url, (offset, offset+length-1), cycle, hour, key)
            result[key] = field if cut is None else cut(field)
        return result

    def noaa(self, cycle, hour, wanted):
        if self.model == "gfs":
            files = [(f"gfs.{cycle[:8]}/{cycle[8:]}/atmos/gfs.t{cycle[8:]}z.pgrb2.0p25.f{hour:03}", wanted)]
            bases = GFS_BASES
        else:
            relative = f"aigfs.{cycle[:8]}/{cycle[8:]}/model/atmos/grib2/"
            files = [(relative+f"aigfs.t{cycle[8:]}z.{kind}.f{hour:03}.grib2",
                      {key for key in wanted if (key.startswith(("pressure_", "precip")) or key.endswith(("_2m","_10m"))) == (kind == "sfc")})
                     for kind in ("pres", "sfc")]
            bases = AIGFS_BASES
        result = {}
        for relative, subset in files:
            if not subset:
                continue
            result.update(self._mirrors([f"{base}/{relative}" for base in bases],
                                       lambda url: self._noaa_file(url, cycle, hour, subset)))
        return result

    def _noaa_file(self, url, cycle, hour, wanted):
        selected = choose_ncep(ncep_index(self._inventory(url+".idx").decode()), wanted)
        result = {}
        for item in selected.values():
            if "length" not in item:
                item["length"] = self.client.file_size(url)-item["offset"]
            if item["length"] <= 0:
                raise NotReady("NCEP final inventory offset exceeds the published GRIB size")
        if self.model == "aigfs":
            from . import grib_stage
            ranges = {key: (item["offset"], item["offset"]+item["length"]-1) for key, item in selected.items()}
            self.client.get_joined(url, [span for key, span in ranges.items()
                                         if reading_whole() or not grib_stage.held(url, span, cycle, hour, key)])
        for key, item in selected.items():
            first, length = item["offset"], item["length"]
            result[key] = decode_message(self.client, url, (first, first+length-1), cycle, hour, key)
        return result

    def sflux(self, cycle, hour):
        self.client.context={"model":self.model,"cycle":cycle,"hour":hour,"source_kind":"sflux"}
        if self.model!="gfs":
            raise ValueError("Only GFS provides this surface-flux source")
        relative=f"gfs.{cycle[:8]}/{cycle[8:]}/atmos/gfs.t{cycle[8:]}z.sfluxgrbf{hour:03}.grib2"
        return self._mirrors([f"{base}/{relative}" for base in GFS_BASES],
                             lambda url: self._sflux_file(url, cycle, hour))

    def _sflux_file(self, url, cycle, hour):
        entries=ncep_index(self._inventory(url+".idx").decode())
        choices=[item for item in entries if item["parameter"]=="PRATE" and item["level"]=="surface"]
        if not choices:
            raise NotReady("GFS sflux inventory lacks surface PRATE")
        item=max(choices,key=lambda entry:accumulation_start(entry["description"]))
        if "length" not in item:
            raise NotReady("GFS sflux PRATE range is not fully indexed")
        first,length=item["offset"],item["length"]
        return decode_message(self.client,url,(first,first+length-1),cycle,hour,"precipitation_rate")

    def sflux_surface(self,cycle,hour,wanted):
        self.client.context={"model":self.model,"cycle":cycle,"hour":hour,"source_kind":"sflux"}
        if self.model!="gfs":
            raise ValueError("GFS surface flux cannot replace another model's fields")
        relative=f"gfs.{cycle[:8]}/{cycle[8:]}/atmos/gfs.t{cycle[8:]}z.sfluxgrbf{hour:03}.grib2"
        return self._mirrors([f"{base}/{relative}" for base in GFS_BASES],
                             lambda url: self._noaa_file(url, cycle, hour, wanted))

    def canada(self, cycle, hour, wanted, *, total_precipitation=False):
        geml = self.model == "geml"
        model, resolution = ("GDPS-GEML", "0.25") if geml else ("GDPS", "0.15")
        root = "model_gdps-geml/25km" if geml else "model_gdps/15km"
        relative = f"{cycle[:8]}/WXO-DD/{root}/{cycle[8:]}/{hour:03}/"
        variables = {"geopotential": "Geopotential" if geml else "GeopotentialHeight",
                     "temperature": "AirTemp", "specific_humidity": "SpecificHumidity",
                     "wind_u": "WindU", "wind_v": "WindV"}
        result = {}
        for key in sorted(wanted):
            if key == "pressure_msl":
                part = "Pressure_MSL"
            elif key == "surface_pressure":
                part = "Pressure_Sfc"
            elif key == "terrain_height":
                part = "GeopotentialHeight_Sfc"
            elif key == "precipitation":
                part = "Precip-Accum_Sfc" if total_precipitation else "Precip-Accum3h_Sfc"
            elif key=="snowfall_water_equivalent":
                part="Snow-Accum_Sfc"
            elif key in ("temperature_2m","relative_humidity_2m","dewpoint_2m"):
                part={"temperature_2m":"AirTemp","relative_humidity_2m":"RelativeHumidity","dewpoint_2m":"DewPoint"}[key]+"_AGL-2m"
            elif key in ("wind_u_10m","wind_v_10m"):
                part={"wind_u_10m":"WindU","wind_v_10m":"WindV"}[key]+"_AGL-10m"
            else:
                family, level = key.rsplit("_", 1)
                if family=="vertical_velocity":
                    variables[family]="VerticalVelocity"
                part = f"{variables[family]}_IsbL-{int(level):04}"
            name = f"{cycle[:8]}T{cycle[8:]}Z_MSC_{model}_{part}_LatLon{resolution}_PT{hour:03}H.grib2"
            def retrieve(url):
                try:
                    return decode_message(self.client, url, None, cycle, hour, key)
                except SourceDeferred:
                    raise
                except NotReady:
                    if key != "precipitation" or geml or total_precipitation:
                        raise
                    # GDPS has no standalone 3h field after +168 h but keeps run totals. Ask the same
                    # mirror for the total before the next mirror: on 12-23 hpfx hung for 33 s per file
                    # from the hosted runners, once for every 3 h step of the +180..240 h rain chain.
                    return decode_message(self.client, url.replace("Precip-Accum3h_Sfc", "Precip-Accum_Sfc"),
                                          None, cycle, hour, key)
            result[key] = self._mirrors([f"{base}/{relative}{name}" for base in CANADA_BASES], retrieve)
        return result


def rainfall_interval(current, previous, hour, interval):
    end, start = int(current.metadata["endStep"]), int(current.metadata["startStep"])
    if end != hour:
        raise ValueError("Wrong rainfall valid time")
    if start == hour-interval:
        return current.values
    if previous is None or int(previous.metadata["endStep"]) != hour-interval:
        raise NotReady("Rainfall needs its exact earlier forecast step")
    if int(previous.metadata["startStep"]) != start:
        raise ValueError("Cannot subtract accumulations with different start times")
    if not np.array_equal(current.latitude, previous.latitude) or not np.array_equal(current.longitude, previous.longitude):
        raise ValueError("Rainfall dependency grid differs")
    difference = current.values.astype(np.float64)-previous.values.astype(np.float64)
    # Each packed field contributes uncertainty to the de-accumulated amount.
    error = sum(float(field.metadata.get("packing_error", 0)) for field in (current, previous))
    if not np.isfinite(error) or error < 0:
        raise ValueError("Invalid accumulation packing uncertainty")
    tolerance = max(.1, error) + 1e-6
    if float(np.nanmin(difference)) < -tolerance:
        raise ValueError("Negative accumulated-rainfall difference")
    return np.maximum(difference, 0)


def rainfall_from_rate(current, previous, hour, interval):
    """Integrate mean mass flux, subtracting only an exactly matching earlier window."""
    def integrated(field):
        start,end=int(field.metadata["startStep"]),int(field.metadata["endStep"])
        if field.metadata.get("stepType")!="avg" or start>=end or np.any(field.values<0):
            raise ValueError("Expected a nonempty mean rainfall-rate interval")
        duration = (end-start)*3600
        return Decoded(field.values.astype(np.float64)*duration,
                       field.latitude,field.longitude,
                       {**field.metadata, "packing_error": float(field.metadata.get("packing_error", 0))*duration})
    return rainfall_interval(integrated(current),None if previous is None else integrated(previous),hour,interval).astype(np.float32)


def collect_rainfall(provider,cycle,hour,interval):
    """Cover the display interval exactly with available source accumulation windows."""
    start,end=hour-interval,hour
    pieces,components=[],[]
    reference=None
    sflux=provider.model=="gfs"
    while end>start:
        current=provider.sflux(cycle,end) if sflux else provider.fetch(cycle,end,{"precipitation"})["precipitation"]
        source_start=int(current.metadata["startStep"])
        if int(current.metadata["endStep"])!=end or source_start>=end:
            raise ValueError("Rainfall window does not advance towards the requested start")
        piece_start=max(start,source_start)
        previous=None
        if source_start<piece_start:
            if sflux:
                previous=provider.sflux(cycle,piece_start)
            elif provider.model=="cmc" and source_start==0:
                previous=provider.canada(cycle,piece_start,{"precipitation"},total_precipitation=True)["precipitation"]
            else:
                previous=provider.fetch(cycle,piece_start,{"precipitation"})["precipitation"]
        piece=(rainfall_from_rate if sflux else rainfall_interval)(current,previous,end,end-piece_start)
        if reference is not None and (not np.array_equal(reference.latitude,current.latitude) or
                                      not np.array_equal(reference.longitude,current.longitude)):
            raise ValueError("Rainfall component grids differ")
        reference=current
        pieces.append(piece.astype(np.float64))
        components.append({"start_hour":piece_start,"end_hour":end,"current":current.metadata,
                           "previous":None if previous is None else previous.metadata})
        end=piece_start
    return np.sum(pieces,axis=0).astype(np.float32),reference,components


def korea_grid(model, cycle, root):
    """"asia" when the Korea map of this cycle is drawn from 0.1 deg fields (APIHUB's asia file or the open
    data, apihub_ecmwf.korea_fields), else None (cut from the base grid, as every other model)."""
    from . import apihub_ecmwf
    return "asia" if apihub_ecmwf.korea(model, cycle, Path(root)/"grib-cache") else None


def collect(model, cycle, hour, root, *, include_precipitation=True, upper_level=None, deadline=None,
            include_products=False, grid=None):
    """``include_products`` adds product_fields(model) (and, for AIGFS, the GFS land mask).

    ``grid="asia"`` reads an APIHUB ECMWF cycle's 0.1 deg asia file (cut to apihub_ecmwf.KOREA) instead
    of the 0.25 deg nhem base: the Korea map's own fields (user decision 12-18, Korea at 0.1 deg). It is
    only valid where ``korea_grid(model, cycle, root)`` is "asia" and keeps its own cache file."""
    if model=="ukmo":
        from .ukmo import collect_ukmo
        return collect_ukmo(cycle,hour,root,deadline=deadline,upper_level=upper_level,include_products=include_products)
    from .apihub_ecmwf import korea_tag, tag
    source_tag = (korea_tag if grid else tag)(model, cycle, Path(root)/"grib-cache")
    if grid not in (None, "asia"):
        raise ValueError("Unsupported collect grid")
    if grid and korea_grid(model, cycle, root) != grid:
        raise ValueError("The asia grid is read only for APIHUB ECMWF cycles")
    suffix = f"-{grid}" if grid else ""
    if grid:
        source_tag = f"{source_tag}-{grid}"
    directory = Path(root) / "fields" / cycle / model / f"{hour:03}"
    directory.mkdir(parents=True, exist_ok=True)
    path, meta_path = directory/f"fields{suffix}.npz", directory/f"metadata{suffix}.json"
    arrays,meta={},{}
    rain = accumulation_hours(model,hour,cycle) if include_precipitation else None
    sflux_rain = model=="gfs" and rain is not None
    collector_version=4
    extra=product_fields(model,cycle) if include_products else set()
    expected=required_fields(model,upper_level)|({"precipitation"} if rain else set())|extra
    if include_products and model=="aigfs":
        expected.add("land_mask")
    if sflux_rain:
        expected|={"precipitation_latitude","precipitation_longitude"}
    if path.exists() and meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if ((meta.get("model"),meta.get("cycle"),meta.get("hour")) == (model,cycle,hour)
                and meta.get("source_tag", model) == source_tag):
            with np.load(path, allow_pickle=False) as archive:
                arrays = {key: archive[key] for key in archive.files}
            if not all(np.isfinite(a).all() for a in arrays.values()):
                arrays,meta={},{}
            if meta.get("collector_version")==collector_version and expected<=arrays.keys():
                return arrays, meta, {"requests": 0, "bytes": 0, "cached": True}
        else:
            meta={}
    client = HttpCache(Path(root)/"grib-cache",deadline=deadline)
    provider = Provider(model, client, apihub=grid or "nhem", interpolate=True)
    wanted=(required_fields(upper_level=upper_level)|extra)-arrays.keys()
    started = time.perf_counter()
    fields = provider.fetch(cycle, hour, wanted) if wanted else {}
    if "terrain_height" not in arrays:
        terrain_provider=Provider("gfs" if model=="aigfs" else model,client,apihub=grid or "nhem")
        fields.update(terrain_provider.fetch(cycle,0,{"terrain_height"}))
    if "land_mask" in expected and "land_mask" not in arrays:
        # AIGFS's sea correction of its carried-down humidity uses the GFS land mask, as in winter.
        fields.update(Provider("gfs",client).fetch(cycle,0,{"land_mask"}))
    if model!="aigfs" and "surface_pressure" not in arrays:
        fields.update(provider.fetch(cycle,hour,{"surface_pressure"}))
    if not arrays:
        reference=fields["pressure_msl"]
        arrays={"latitude":reference.latitude,"longitude":reference.longitude}
    for key, field in fields.items():
        if not np.array_equal(field.latitude, arrays["latitude"]) or not np.array_equal(field.longitude, arrays["longitude"]):
            raise ValueError(f"Inconsistent grid for {key}")
        arrays[key] = field.values
    rain_metadata={}
    rain_grid=meta.get("precipitation_grid")
    if rain:
        arrays["precipitation"],current,components=collect_rainfall(provider,cycle,hour,rain)
        rain_metadata={"precipitation":{"startStep":hour-rain,"endStep":hour,"stepType":"accum","units":"mm",
                                        "derived_from":"PRATE" if sflux_rain else "source accumulations",
                                        "gridType":current.metadata["gridType"]}}
        rain_grid={"source":"GFS sflux PRATE" if sflux_rain else model,"grid_type":current.metadata["gridType"],
                   "interpolated":False,"start_hour":hour-rain,"end_hour":hour,"units":"mm","components":components}
    if sflux_rain:
        arrays["precipitation_latitude"]=current.latitude
        arrays["precipitation_longitude"]=current.longitude
        rain_grid.update(global_shape=[current.metadata["Nj"],current.metadata["Ni"]],
                         gaussian_order=current.metadata["N"],method="integrated mean mass flux; exact nonoverlapping components")
    previous_fields=meta.get("fields",{})
    previous_sources=meta.get("sources",[])
    meta = {"collector_version": collector_version, "model": model, "cycle": cycle, "hour": hour,
            "source_tag": source_tag,
            "precipitation_hours": rain, "grid_degrees": .1 if grid else MODELS[model]["grid"],
            "precipitation_grid":rain_grid,
            "terrain_qc":{"terrain_source_model":"gfs" if model=="aigfs" else model,
                          "uses_reference_terrain":model=="aigfs","has_forecast_surface_pressure":model!="aigfs"},
            "fields": {**previous_fields,**{key: value.metadata for key, value in fields.items()},**rain_metadata},
            "sources": previous_sources+client.records, "statistics": {"requests": client.requests, "bytes": client.bytes,
                                                      "cache_hits": client.hits,"field_cache_hits":client.field_cache_hits,
                                                      "seconds": round(time.perf_counter()-started, 2)}}
    # A prepare worker and a render worker of one lead may store the same file at once: own temporary names.
    temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    with temporary.open("wb") as handle:
        npz.save(handle, **arrays)
    temporary.replace(path)
    atomic_json(meta_path, meta)
    return arrays, meta, meta["statistics"]
