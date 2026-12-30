"""Surface fields for meteograms from the native providers of all seven chart models.

Every field is cut to the meteogram box on the model's finest public grid; nothing is regridded,
except GFS mean sea-level pressure and ICON (see below).

GFS uses the surface-flux file on the model's own Gaussian grid (T1534, ~0.117 deg) rather than the
0.25 deg pgrb2: 2 m temperature, 10 m wind, land mask and terrain come from it directly; dewpoint
is computed from 2 m specific humidity and surface pressure; precipitation integrates PRATE like the
chart pipeline. sflux has no MSLP, so the smooth pgrb2 PRMSL is bilinearly interpolated onto it.

ECMWF 00/12 UTC comes from the KMA APIHUB 0.1 deg Asia files (``ecmwf_kma``, user 12-18: earlier
than open data, hourly to 90 h). 06/18 UTC is not on APIHUB: it waits for the 0.1 deg open data
(user 12-18; the earlier 0.25-then-0.1 swap was dropped).

ICON has no public lat/lon grid; its icosahedral cells are remapped to 0.125 deg exactly like the
charts (four-neighbour inverse distance), over a small box only. UKMO is read from the ASDI NetCDF
on its native N1280 grid. AIGFS has no 2 m humidity, so its dewpoint is the chart pipeline's
estimate from 1000/925/850 hPa humidity (``ESTIMATED``); its terrain and land mask are GFS's.

UKMO and ICON publish no land mask the collector can rely on (ICON's FR_LAND is tried first), so
they fall back to the GFS land mask at the nearest GFS point, like CMC; ``land_source`` says which.

Precipitation at a lead is the amount since the previous lead in the model's lead list
(``sources.collect_rainfall``), so the browser can draw 3 h or 6 h bars without differencing.

2 m maximum/minimum temperature (user 12-18, not AIFS/AIGFS, which publish none) is the source's own
max/min field over the window it states, ending at the lead: the window starting at the previous lead
when the source has one, else its shortest. ECMWF 3 h (6 h past 144 h), GFS the 6 h bucket so far
(18-19 ... 18-24 h), CMC and ICON as their GRIB says, UKMO its 1/3/6 h files tiling the interval,
KIM the box API's tmax/tmin (window assumed to be the interval since the previous lead). A lead
without them is still complete; only a transient failure (``SourceDeferred``) retries the lead.

Pressure-level fields (user 12-19: 925/850/700 hPa temperature, 925/850 hPa wind, 500 hPa height)
are optional in the same way and bilinearly interpolated onto the surface box grid where the source
grid differs (GFS pgrb2 0.25 deg onto sflux). They are collected for ``UPPER_MODELS`` (variable
``METEOGRAM_UPPER_MODELS``; 12-21, user: every model) at every lead the source has, as the surface
fields (12-21, user). CMC and ICON need one global file per field and level, UKMO and KIM one request
per field and level; a lead filled before its pressure levels arrive is completed later.

One download, three pages (12-21, user): at the 12-hourly leads of 00/12 UTC cycles the source also
cuts the radiosonde verification box (``verify.upper``) from the same files, kept in ``upper``
{(cycle, lead): (lat, lon, pack fields)} for the collector, so the verification job does not fetch
the same pressure levels again (it fills only cycles the meteogram has not covered a day later).
"""
import json
import os
import re
import threading
import time

import numpy as np
import requests

from .. import policy, sources as base
from .grid import FIELD_NAMES, UPPER_FIELD_NAMES, box_slices

MODELS = ("ecmwf", "aifs", "gfs", "cmc", "icon", "ukmo", "aigfs", "kim")
SURFACE = ("temperature_2m", "dewpoint_2m", "wind_u_10m", "wind_v_10m", "pressure_msl")
GFS_SFLUX = ("temperature_2m", "specific_humidity_2m", "surface_pressure", "wind_u_10m", "wind_v_10m")
CMC_LAND_PARTS = ("LandWaterMask_Sfc", "Land-SeaMask_Sfc", "LandSeaMask_Sfc", "LAND_Sfc")
FOUR = (0, 6, 12, 18)
CYCLE_HOURS = {"ecmwf": FOUR, "aifs": FOUR, "gfs": FOUR, "cmc": (0, 12), "icon": FOUR, "ukmo": FOUR, "aigfs": FOUR, "kim": FOUR}
# Hours after the cycle before the first file can exist (mirrors the chart pipeline's waits).
FIRST_FILE_DELAY_HOURS = {"ecmwf": 5.5, "aifs": 5.0, "gfs": 3.5, "cmc": 3.5, "icon": 2.5, "ukmo": 5.25, "aigfs": 3.33, "kim": 3.5}
# ECMWF variants: 00/12 UTC "kma0p1" (APIHUB); 06/18 UTC "0p25", later replaced by "0p1".
VARIANTS = {"ecmwf": ("0p25", "0p1", "kma0p1")}
KIM_FILES = "file3h"    # KIM's 3-hourly whole files, when the box API refuses every key (kim.py)
GRID_NOTE = {"ecmwf": "open data 0.25 deg", ("ecmwf", "0p1"): "open data 0.1 deg",
             ("ecmwf", "kma0p1"): "0.1 deg (KMA APIHUB e010 Asia)",
             "aifs": "open data 0.25 deg",
             "gfs": "sflux Gaussian T1534 (~0.117 deg); MSLP bilinear from pgrb2 0.25 deg",
             "cmc": "GDPS 0.15 deg",
             "icon": "R03B07 icosahedral remapped to 0.125 deg (four-neighbour inverse distance, as the charts)",
             "ukmo": "UM N1280 native 0.140625 x 0.09375 deg",
             "aigfs": "0.25 deg; 2 m dewpoint estimated from 1000/925/850 hPa humidity",
             "kim": "KIM ne576 global 1/12 deg, box cut by the KMA APIHUB nwp_nc_vars_down API",
             ("kim", KIM_FILES): "KIM ne576 East Asia 1/12 deg, 3-hourly KMA APIHUB files"}
# Fields that are a model estimate, not a model output (the viewer marks them).
ESTIMATED = {"aigfs": ("td2m",)}
# 2 m max/min temperature (user 12-18). AIFS and AIGFS publish none.
EXTREME_MODELS = ("ecmwf", "gfs", "cmc", "icon", "ukmo", "kim")
EXTREME_KEYS = {"max": "temperature_max_2m", "min": "temperature_min_2m"}
ECMWF_EXTREME = re.compile(r"(mx2t|mn2t)(\d*)")
CMC_EXTREME = {"max": "AirTemp-Max_AGL-2m", "min": "AirTemp-Min_AGL-2m"}
ICON_EXTREME = {"max": "TMAX_2M", "min": "TMIN_2M"}
UKMO_EXTREME = {"max": "temperature_at_screen_level_max", "min": "temperature_at_screen_level_min"}
# ICON is remapped only around the box: one 0.125 deg cell beyond each edge, on the chart lattice.
ICON_BOUNDS = (32.75, 39.0, 124.25, 132.25)
# Pressure-level source keys (chart pipeline names; geopotential in m2 s-2) -> meteogram field.
UPPER_KEYS = {"temperature_925": "t925", "wind_u_925": "u925", "wind_v_925": "v925",
              "temperature_850": "t850", "wind_u_850": "u850", "wind_v_850": "v850",
              "temperature_700": "t700", "geopotential_500": "z500"}
DEFAULT_UPPER_MODELS = ("ecmwf", "gfs", "aifs", "aigfs", "cmc", "icon", "ukmo", "kim")
# Models whose collector code can read pressure levels.
UPPER_CAPABLE = DEFAULT_UPPER_MODELS
# Hours between pressure-level leads where each field and level is its own file or request (12-21):
# CMC and ICON one global file per field and level (~8 files a lead), UKMO four ranged NetCDF reads,
# KIM eight box-API calls. The surface stays at every lead. Every 12-hourly verification lead is kept.
# Every lead the source has (12-21, user: the weekly guidance takes each model at its finest
# interval to its last lead, surface and upper air alike). The mechanism stays for a model whose
# pressure levels come coarser than its surface fields.
UPPER_STEP = {}


def upper_wanted(model, lead):
    return model in upper_models() and lead % UPPER_STEP.get(model, 1) == 0


def verify_lead(model, cycle, lead):
    """True where the radiosonde verification wants this lead (00/12 UTC cycles, 12-hourly leads)."""
    from ..verify.upper import MAX_LEAD
    return int(cycle[8:]) in (0, 12) and lead > 0 and lead % 12 == 0 and lead <= MAX_LEAD.get(model, 0)


# Charts -> meteogram (12-21, user): models whose chart runner stages the GRIB messages it decoded
# (grib_stage). At a chart lead of a recent cycle the collector waits up to STAGE_WAIT_SECONDS for the
# charts' stage before downloading itself, but only while the charts are keeping up (the previous chart
# lead is staged, or it is the first one); after one wait runs out it stops waiting for that cycle.
STAGED_MODELS = ("gfs", "aigfs", "aifs", "cmc", "icon", "ukmo")
STAGE_WAIT_SECONDS = 360
STAGE_WAIT_CYCLE_HOURS = 12
_stage_waits, _stage_gave_up, _stage_guard = {}, set(), threading.Lock()


def charts_stage(model, cycle):
    """True where the charts decode the very messages the meteogram needs: ECMWF only at 06/18 UTC, whose
    0.1 deg open data feeds both the meteogram and policy.ECMWF_FINE's Korea charts (12-22, user)."""
    if model == "ecmwf":
        return policy.start_cycle(policy.ECMWF_FINE) <= cycle and policy.supports_cycle(policy.ECMWF_FINE, cycle)
    return model in STAGED_MODELS


def wait_for_charts(model, cycle, lead, *, clock=time.monotonic, now=None):
    """Raise NotReady while the charts' staged fields for this lead are worth waiting for."""
    from .. import grib_stage
    reader = grib_stage.READER
    if reader is None or not charts_stage(model, cycle):
        return
    # The ECMWF charts' rain and snow steps also stage the leads between their own.
    hours = tuple(leads(model, cycle)) if model == "ecmwf" else base.forecast_hours(model, cycle)
    if lead not in hours or (model, cycle) in _stage_gave_up:
        return
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    age = (now - datetime.strptime(cycle, "%Y%m%d%H").replace(tzinfo=timezone.utc)).total_seconds() / 3600
    if age > STAGE_WAIT_CYCLE_HOURS or reader.staged(model, cycle, lead):
        return
    position = hours.index(lead)
    if position and not reader.staged(model, cycle, hours[position - 1]):
        return  # the charts are not on this cycle (or behind): download now
    with _stage_guard:
        first = _stage_waits.setdefault((model, cycle, lead), clock())
        if clock() - first < STAGE_WAIT_SECONDS:
            raise base.NotReady(f"waiting for the charts' staged fields of +{lead}h")
        _stage_gave_up.add((model, cycle))
    print(json.dumps({"event": "meteogram_stage_wait_expired", "model": model, "cycle": cycle, "lead": lead}), flush=True)


def upper_models():
    text = (os.environ.get("METEOGRAM_UPPER_MODELS") or "").strip()
    if not text:  # unset or an empty repository variable; "none" turns them all off
        return DEFAULT_UPPER_MODELS
    return tuple(model for model in (part.strip() for part in text.split(",")) if model in UPPER_CAPABLE)


def upper_physical(values):
    """{source key: array (K, m s-1, m2 s-2)} -> {meteogram field: array (degC, m s-1, gpm)}."""
    result = {}
    for key, name in UPPER_KEYS.items():
        array = np.asarray(values[key], dtype=np.float64)
        if name.startswith("t"):
            array = array - 273.15
        elif name == "z500":
            array = array / base.GRAVITY
        result[name] = array
    if not all(np.isfinite(array).all() for array in result.values()):
        raise ValueError("Pressure-level fields hold missing values in the box")
    return result


def upper_onto(fields, latitude, longitude):
    """Decoded pressure-level fields -> meteogram fields on the box axes (bilinear; exact where the
    source grid is the surface grid)."""
    values = {}
    for key in UPPER_KEYS:
        field = fields[key]
        lat, lon = np.asarray(field.latitude), np.asarray(field.longitude)
        if not (lat[0] <= latitude[0] and latitude[-1] <= lat[-1] and lon[0] <= longitude[0] and longitude[-1] <= lon[-1]):
            raise ValueError(f"{key} does not cover the meteogram box")
        values[key] = bilinear(field, latitude, longitude)
    return upper_physical(values)


def optional_upper(fetch, model=None, cycle=None, lead=None, *, waiting=False):
    """Like ``optional`` for the pressure-level fields: None (with an event) unless they all arrive. ``waiting``:
    fields that are not out yet raise NotReady instead, so a repair can tell them from an unusable answer."""
    try:
        return fetch()
    except base.SourceDeferred:
        raise
    except (base.NotReady, ValueError, KeyError) as error:
        print(json.dumps({"event": "meteogram_upper_waiting" if isinstance(error, base.NotReady)
                          else "meteogram_upper_skipped", "model": model, "cycle": cycle, "lead": lead,
                          "error": type(error).__name__, "detail": str(error)[:160]}), flush=True)
        if waiting and isinstance(error, base.NotReady):
            raise
        return None


UKMO_SURFACE = {"temperature_2m": ("temperature_at_screen_level", "K"),
                "dewpoint_2m": ("temperature_of_dew_point_at_screen_level", "K"),
                "pressure_msl": ("pressure_at_mean_sea_level", "Pa")}


def base_variant(model, cycle=None):
    """The variant a new cycle starts from. ECMWF: APIHUB 0.1 deg at 00/12 UTC; open data 0.1 deg
    at 06/18 UTC and for ``policy.ECMWF_OPEN_CYCLES``, waited for (user 12-18: no 0.25 deg first, the
    meteogram needs 0.1 deg)."""
    if model == "ecmwf":
        apihub = cycle is not None and int(cycle[8:]) in (0, 12) and cycle not in policy.ECMWF_OPEN_CYCLES
        return "kma0p1" if apihub else "0p1"
    return VARIANTS.get(model, (None,))[0]


def upgrade_variant(model, cycle=None):
    """A finer variant that later replaces ``base_variant``, or None. No model uses one since 12-18
    (ECMWF 06/18 UTC waits for 0.1 deg); the collector keeps the mechanism."""
    return None


def fallback_variant(model, cycle):
    """The variant of a new cycle that ``base_variant``'s source refuses, or None. A switch of its own and
    00/12 UTC only: the backup key's 50 GB are for ECMWF first (user, 12-27)."""
    if model == "kim" and int(cycle[8:]) in (0, 12) and cycle >= policy.KIM_FILES_FROM and os.environ.get("KMA_KIM_FILES") == "on":
        return KIM_FILES
    return None


def grid_note(model, variant=None):
    return GRID_NOTE.get((model, variant), GRID_NOTE[model])


def three_hourly(model, cycle):
    """True where AIFS and AIGFS come 3-hourly (``last_interpolated``): to 84 h the charts' interpolation (ai3h),
    taken over from their stage so that both show the same values (user, 12-29). Without the stage they stay 6-hourly."""
    from .. import grib_stage
    return policy.ai_3h(model, cycle) and grib_stage.READER is not None


def last_interpolated(model, cycle):
    """End of the 3-hourly AIFS and AIGFS leads. After the charts' 84 h the guidance runs the network itself."""
    from .. import ai3h
    return ai3h.GUIDANCE_LAST_HOUR if policy.ai_3h_long(model, cycle) else ai3h.LAST_HOUR


def leads(model, cycle, variant=None):
    """Every lead the source publishes, at its finest time step (user 12-17: each model's maximum
    native time resolution), up to 360 h."""
    hour = int(cycle[8:])
    main = hour in (0, 12)
    if model == "ecmwf":
        # 00/12: KMA APIHUB 0.1 deg, hourly to 90 h, 3-hourly to 144 h, 6-hourly to 360 h.
        # The open data: 3-hourly to 144 h, then (00/12) 6-hourly to 360 h. 06/18 end at 144 h.
        if cycle in policy.ECMWF_OPEN_CYCLES:
            return list(range(0, 145, 3)) + list(range(150, 361, 6))
        if main:
            return list(range(0, 91)) + list(range(93, 145, 3)) + list(range(150, 361, 6))
        return list(range(0, 145, 3))
    if model in ("aifs", "aigfs"):
        if three_hourly(model, cycle):
            last = last_interpolated(model, cycle)
            return list(range(0, last, 3)) + list(range(last, 361, 6))
        return list(range(0, 361, 6))
    if model == "gfs":
        # sflux and pgrb2 are hourly to 120 h, then 3-hourly.
        return list(range(0, 121)) + list(range(123, 361, 3))
    if model == "cmc":
        return list(range(0, 241, 3))
    if model == "icon":
        # Hourly to 78 h, then 3-hourly; 00/12 to 180 h, 06/18 to 120 h.
        return list(range(0, 79)) + list(range(81, 181 if main else 121, 3))
    if model == "ukmo":
        # Hourly to 54 h, 3-hourly to 144 h, 6-hourly to 168 h; 06/18 stop at 69 h.
        if main:
            return list(range(0, 55)) + list(range(57, 145, 3)) + list(range(150, 169, 6))
        return list(range(0, 55)) + list(range(57, 70, 3))
    if model == "kim":
        # APIHUB box API on the global 1 h files (user 12-18): hourly to 135 h (87 h at 06/18).
        from . import kim, kim_api
        return (kim if variant == KIM_FILES else kim_api).leads(cycle)
    raise ValueError(f"Meteogram has no source for {model}")


def previous_lead(model, cycle, lead):
    plan = leads(model, cycle)
    position = plan.index(lead)
    return plan[position - 1] if position else None


def _check_grid(fields):
    reference = next(iter(fields.values()))
    for key, field in fields.items():
        if not (np.array_equal(field.latitude, reference.latitude) and np.array_equal(field.longitude, reference.longitude)):
            raise ValueError(f"Inconsistent grid for {key}")
    return reference


def _box(fields):
    reference = _check_grid(fields)
    slices = box_slices(reference.latitude, reference.longitude)
    lat, lon = reference.latitude[slices[0]], reference.longitude[slices[1]]
    return lat, lon, {key: np.asarray(field.values, dtype=np.float64)[slices] for key, field in fields.items()}


def dewpoint_from_specific_humidity(q, pressure_pa):
    """Dewpoint (K) from specific humidity (kg/kg) and pressure (Pa), Magnus over water (Bolton 1980)."""
    q = np.clip(np.asarray(q, dtype=np.float64), 1e-8, None)
    vapour = q * np.asarray(pressure_pa, dtype=np.float64) / (0.622 + 0.378 * q)
    gamma = np.log(vapour / 611.2)
    return 243.5 * gamma / (17.67 - gamma) + 273.15


def bilinear(field, latitude, longitude):
    """Bilinear values of a regular lat/lon ``field`` (ascending axes) at the target axes."""
    values = np.asarray(field.values, dtype=np.float64)
    along_lon = np.stack([np.interp(longitude, field.longitude, row) for row in values])
    return np.stack([np.interp(latitude, field.latitude, column) for column in along_lon.T], axis=1)


def physical(fields, extreme_start=None):
    """Boxed source keys (K, Pa, mm) -> meteogram fields (degC, hPa, mm). With both 2 m max/min
    keys present, tmax/tmin and their window start (hour) are added."""
    result = {"t2m": fields["temperature_2m"] - 273.15, "td2m": fields["dewpoint_2m"] - 273.15,
              "u10": fields["wind_u_10m"], "v10": fields["wind_v_10m"], "mslp": fields["pressure_msl"] / 100.0,
              "precip": np.maximum(fields["precipitation"], 0.0)}
    if all(key in fields for key in EXTREME_KEYS.values()):
        if extreme_start is None:
            raise ValueError("2 m max/min temperature without a window start")
        result["tmax"] = fields[EXTREME_KEYS["max"]] - 273.15
        result["tmin"] = fields[EXTREME_KEYS["min"]] - 273.15
        result["extreme_start"] = int(extreme_start)
    return {name: result[name] for name in (*FIELD_NAMES, "extreme_start") if name in result}


def pick_window(options, previous):
    """``options``: [(start hour, item)] of one kind. The window starting at ``previous`` if any,
    else the shortest (latest start); None without options."""
    if not options:
        return None
    exact = [option for option in options if option[0] == previous]
    return exact[0] if exact else max(options, key=lambda option: option[0])


def extreme_pair(found, previous):
    """{kind: [(start, item)]} -> (start, max item, min item) for one window both kinds share, or None."""
    for _ in range(2):
        chosen = pick_window(found.get("max", []), previous)
        if chosen is None:
            return None
        start = chosen[0]
        partner = [option for option in found.get("min", []) if option[0] == start]
        if partner:
            return start, chosen[1], partner[0][1]
        found = {**found, "max": [option for option in found["max"] if option[0] != start]}
    return None


def optional(fetch, model=None, cycle=None, lead=None):
    """Max/min fields are optional: absent (NotReady) or unusable (ValueError, e.g. an unexpected
    window) -> None with an event, so the other fields still publish. A transient failure
    (SourceDeferred) is raised so the collector retries the whole lead."""
    try:
        return fetch()
    except base.SourceDeferred:
        raise
    except (base.NotReady, ValueError) as error:
        if not isinstance(error, base.NotReady):
            print(json.dumps({"event": "meteogram_extremes_skipped", "model": model, "cycle": cycle, "lead": lead,
                              "error": type(error).__name__, "detail": str(error)[:160]}), flush=True)
        return None


class FineEcmwf(base.Provider):
    """ECMWF IFS open data on the 0.1 deg grid (surface fields in a separate ``-sfc`` file)."""

    def __init__(self, client):
        super().__init__("ecmwf", client)

    def ecmwf(self, cycle, hour, wanted):
        relative = f"{cycle[:8]}/{cycle[8:]}z/ifs/0p1/oper/{cycle}0000-{hour}h-oper-fc-sfc.grib2"
        return self._mirrors([f"{root}/{relative}" for root in base.ECMWF_BASES],
                             lambda url: self._ecmwf_file(url, cycle, hour, wanted))


class IconBox(base.Provider):
    """ICON remapped only over ``ICON_BOUNDS`` (the chart provider remaps the whole Asia domain)."""

    def __init__(self, client):
        super().__init__("icon", client)
        from ..icon import IconProvider
        self.icon = IconProvider(client, bounds=ICON_BOUNDS)

    def fetch(self, cycle, hour, wanted):
        self.client.context = {"model": "icon", "cycle": cycle, "hour": hour, "source_kind": "meteogram"}
        return self.icon.fetch(cycle, hour, wanted)


class AigfsExtra:
    """The few ``ExtraFields`` members ``extended_sources.aigfs_surface_fields`` uses, served from
    the AIGFS provider, with GFS terrain and land of the same cycle as the reference."""

    model = "aigfs"

    def __init__(self, provider, cycle, terrain, land):
        self.provider, self.cycle = provider, cycle
        self.reference_terrain, self.reference_land = terrain, land
        self.fields = {}

    def prefetch(self, end, keys, **_):
        missing = {key for key in keys if (end, key) not in self.fields}
        if missing:
            for key, field in self.provider.fetch(self.cycle, end, missing).items():
                self.fields[end, key] = field

    def get(self, end, key, **_):
        self.prefetch(end, (key,))
        return self.fields[end, key]


def dewpoint_from_relative_humidity(temperature_k, rh_percent):
    """Dewpoint (K) from temperature (K) and RH (%), Magnus over water (Bolton 1980)."""
    t = np.asarray(temperature_k, dtype=np.float64) - 273.15
    gamma = np.log(np.clip(np.asarray(rh_percent, dtype=np.float64), 0.1, 100) / 100) + 17.67 * t / (t + 243.5)
    return 243.5 * gamma / (17.67 - gamma) + 273.15


def ukmo_rain_hours(lead, previous):
    """UKMO native accumulation files whose windows tile (previous, lead]: 1 h files to 54 h, then
    3 h (to 144 h) and 6 h files (``ukmo.native_interval``)."""
    from ..ukmo import native_interval
    hours, hour = [], lead
    while hour > previous:
        hours.append(hour)
        hour -= native_interval(hour)
    if hour != previous:
        raise ValueError(f"UKMO accumulation windows do not tile {previous}-{lead} h")
    return tuple(reversed(hours))


class MeteogramSource:
    """Fetches one model's static fields and lead fields through the chart pipeline's HTTP cache."""

    def __init__(self, model, client, variant=None):
        if model not in MODELS:
            raise ValueError(f"Meteogram has no source for {model}")
        if variant not in VARIANTS.get(model, (None,)) or variant == "kma0p1":
            raise ValueError(f"{model} has no {variant} variant")
        self.model, self.client = model, client
        self.variant = variant or base_variant(model)
        if model == "ecmwf" and self.variant == "0p1":
            self.provider = FineEcmwf(client)
        elif model == "icon":
            self.provider = IconBox(client)
        elif model == "ukmo":
            self.provider = self.reader = None
        else:
            self.provider = base.Provider(model, client)
        self.leads = None   # of the grid being filled (follow)
        self._reference = None
        # Radiosonde verification boxes cut from the same downloads (see the module docstring).
        self.upper = {}

    def static(self, cycle):
        """(lat, lon, terrain_m, land_fraction, land_source) on the box grid."""
        if self.model in ("ecmwf", "aifs"):
            fields = self.provider.fetch(cycle, 0, {"terrain_height", "land_mask"})
            source = f"{self.model} lsm"
        elif self.model == "gfs":
            fields = self.provider.sflux_surface(cycle, 0, {"terrain_height", "land_mask"})
            source = "gfs sflux LAND"
        elif self.model == "aigfs":
            terrain, land = self.aigfs_reference(cycle)
            fields = {"terrain_height": terrain, "land_mask": land}
            source = "gfs pgrb2 LAND (AIGFS has none)"
        elif self.model == "icon":
            fields = self.provider.fetch(cycle, 0, {"terrain_height"})
            try:
                fields["land_mask"] = self.provider.icon.field(cycle, 0, "FR_LAND")
                source = "icon FR_LAND"
            except (base.NotReady, ValueError, requests.RequestException) as error:
                if isinstance(error, base.SourceDeferred):
                    raise
                fields["land_mask"], source = self.gfs_land(cycle, fields["terrain_height"], "icon")
        elif self.model == "ukmo":
            fields = {"terrain_height": self.ukmo_field(cycle, 0, "height_of_orography", "m")}
            fields["land_mask"], source = self.gfs_land(cycle, fields["terrain_height"], "ukmo")
        else:
            fields = self.provider.canada(cycle, 0, {"terrain_height"})
            land, source = self._cmc_land(cycle, fields["terrain_height"])
            fields["land_mask"] = land
        lat, lon, boxed = _box(fields)
        return lat, lon, boxed["terrain_height"], boxed["land_mask"], source

    def follow(self, plan):
        """Fill a grid with these leads: an AIFS or AIGFS grid may be 3-hourly or 6-hourly (``three_hourly``)."""
        if self.model in ("aifs", "aigfs"):
            between = [lead for lead in plan if lead % 6]
            self.leads, self.provider.interpolate = list(plan), bool(between)
            if between:
                self.provider.interpolate_to = max(between) + 3

    def previous(self, cycle, lead):
        """The lead at which the precipitation of ``lead`` starts, None at the first one."""
        if self.leads:
            position = self.leads.index(lead)
            return self.leads[position - 1] if position else None
        return previous_lead(self.model, cycle, lead)

    def lead(self, cycle, lead):
        wait_for_charts(self.model, cycle, lead)
        if self.model == "ukmo":
            return self.ukmo_lead(cycle, lead)
        if self.model == "gfs":
            fields = self.provider.sflux_surface(cycle, lead, set(GFS_SFLUX))
        elif self.model == "aigfs":
            fields = self.aigfs_surface(cycle, lead)
        elif self.model == "cmc":
            fields = self.provider.canada(cycle, lead, set(SURFACE))
        else:
            fields = self.provider.fetch(cycle, lead, set(SURFACE))
        reference = _check_grid(fields)
        previous = self.previous(cycle, lead)
        if previous is None:
            rain = np.zeros_like(reference.values, dtype=np.float64)
            rain_reference = reference
        else:
            rain, rain_reference, _ = base.collect_rainfall(self.provider, cycle, lead, lead - previous)
            if self.model != "aigfs":
                _check_grid({"surface": reference, "precipitation": rain_reference})
        if self.model == "gfs":
            fields["dewpoint_2m"] = base.Decoded(
                dewpoint_from_specific_humidity(fields.pop("specific_humidity_2m").values,
                                                fields.pop("surface_pressure").values),
                reference.latitude, reference.longitude, {})
            msl = self.pgrb2(cycle, lead, {"pressure_msl"})["pressure_msl"]
            fields["pressure_msl"] = base.Decoded(bilinear(msl, reference.latitude, reference.longitude),
                                                  reference.latitude, reference.longitude, {})
        precipitation = base.Decoded(np.asarray(rain), rain_reference.latitude, rain_reference.longitude, {})
        start = None
        extremes = (optional(lambda: self.extremes(cycle, lead, previous), self.model, cycle, lead)
                    if previous is not None else None)
        if extremes is not None:
            start, high, low = extremes
            fields[EXTREME_KEYS["max"]], fields[EXTREME_KEYS["min"]] = high, low
        if self.model == "aigfs":
            # The estimated humidity is regional (29-45N), the rest global: box each and compare axes.
            lat, lon, boxed = _box(fields)
            rain_lat, rain_lon, rain_box = _box({"precipitation": precipitation})
            if not (np.array_equal(lat, rain_lat) and np.array_equal(lon, rain_lon)):
                raise ValueError("AIGFS precipitation and surface grids differ in the box")
            return self.with_upper(cycle, lead, lat, lon, physical({**boxed, **rain_box}))
        fields["precipitation"] = precipitation
        lat, lon, boxed = _box(fields)
        return self.with_upper(cycle, lead, lat, lon, physical(boxed, start))

    # --- pressure levels (optional) ------------------------------------------------------------
    def with_upper(self, cycle, lead, latitude, longitude, result, *, waiting=False):
        if upper_wanted(self.model, lead):
            upper = optional_upper(lambda: upper_onto(self.upper_fields(cycle, lead), latitude, longitude),
                                   self.model, cycle, lead, waiting=waiting)
            if upper is not None:
                result.update(upper)
                if verify_lead(self.model, cycle, lead):
                    self.verify_upper(cycle, lead)
        return result

    def upper_only(self, cycle, lead, latitude, longitude):
        """The pressure-level fields of a lead already filled without them (the surface files came
        first; 12-21: GFS pgrb2 lagged sflux, so 3-9 leads a cycle had no upper-air values). NotReady while
        they are still missing, {} when they cannot be used."""
        return self.with_upper(cycle, lead, latitude, longitude, {}, waiting=True)

    def verify_upper(self, cycle, lead):
        """Cut the radiosonde verification box from the files just read (shared HTTP cache: only the
        fields the meteogram does not use, 700 hPa humidity and, unless the charts staged it, the top wind, are new transfers)."""
        from ..verify import upper as verify
        try:
            if self.model == "ukmo":
                self.upper[cycle, lead] = self.ukmo_verify(cycle, lead)
                return
            if not hasattr(self, "_verify_source"):
                self._verify_source = verify.UpperSource(self.model, self.client)
            self.upper[cycle, lead] = self._verify_source.lead(cycle, lead)
        except base.SourceDeferred:
            raise
        except (base.NotReady, ValueError, KeyError) as error:
            print(json.dumps({"event": "meteogram_verify_upper_skipped", "model": self.model, "cycle": cycle,
                              "lead": lead, "error": type(error).__name__, "detail": str(error)[:160]}), flush=True)

    def upper_fields(self, cycle, lead):
        """Decoded pressure-level fields (``UPPER_KEYS``) on the source's own grid."""
        wanted = set(UPPER_KEYS)
        if self.model == "ukmo":
            return self.ukmo_upper(cycle, lead)
        if self.model == "gfs":
            return self.pgrb2(cycle, lead, wanted)
        if self.model == "ecmwf":
            from ..verify.upper import FineEcmwfUpper
            if not hasattr(self, "_upper_provider"):
                self._upper_provider = FineEcmwfUpper(self.client)
            return self._upper_provider.fetch(cycle, lead, wanted)
        if self.model == "cmc":
            return self.provider.canada(cycle, lead, wanted)
        if self.model in ("aifs", "aigfs", "icon"):
            if self.model != "icon":
                self.client.context = {"model": self.model, "cycle": cycle, "hour": lead, "source_kind": "meteogram"}
            return self.provider.fetch(cycle, lead, wanted)
        raise ValueError(f"No pressure-level source for {self.model}")

    # --- 2 m max/min temperature -------------------------------------------------------------------
    def extremes(self, cycle, lead, previous):
        """(window start, max Decoded, min Decoded) in K, or None when the source has none here."""
        if self.model not in EXTREME_MODELS:
            return None
        if self.model == "ecmwf":
            return self.ecmwf_extremes(cycle, lead, previous) if self.variant == "0p1" else None
        if self.model == "gfs":
            return self.gfs_extremes(cycle, lead, previous)
        if self.model == "cmc":
            return self.cmc_extremes(cycle, lead, previous)
        if self.model == "icon":
            return self.icon_extremes(cycle, lead, previous)
        return None

    def ecmwf_extremes(self, cycle, lead, previous):
        relative = f"{cycle[:8]}/{cycle[8:]}z/ifs/0p1/oper/{cycle}0000-{lead}h-oper-fc-sfc.grib2"
        provider = self.provider

        def read(url):
            entries = [json.loads(line) for line in
                       provider._inventory(url.replace(".grib2", ".index")).decode().splitlines() if line.strip()]
            found = {}
            for item in entries:
                match = ECMWF_EXTREME.fullmatch(str(item.get("param")))
                if not match or item.get("levtype") != "sfc" or "_offset" not in item:
                    continue
                window = int(match[2] or 1)
                found.setdefault("max" if match[1] == "mx2t" else "min", []).append((lead - window, item))
            pair = extreme_pair(found, previous)
            if pair is None:
                raise base.NotReady(f"ECMWF has no 2 m max/min at +{lead}h")
            start, high, low = pair
            decoded = [base.decode(self.client.get(url, (int(item["_offset"]), int(item["_offset"]) + int(item["_length"]) - 1)),
                                   cycle, lead, "temperature_2m") for item in (high, low)]
            check_window(decoded, start, lead)
            return start, decoded[0], decoded[1]
        return provider._mirrors([f"{root}/{relative}" for root in base.ECMWF_BASES], read)

    def gfs_extremes(self, cycle, lead, previous):
        relative = f"gfs.{cycle[:8]}/{cycle[8:]}/atmos/gfs.t{cycle[8:]}z.sfluxgrbf{lead:03}.grib2"
        provider = self.provider
        provider.client.context = {"model": "gfs", "cycle": cycle, "hour": lead, "source_kind": "sflux"}

        def read(url):
            entries = base.ncep_index(provider._inventory(url + ".idx").decode())
            found = {}
            for item in entries:
                if item["level"] == "2 m above ground" and item["parameter"] in ("TMAX", "TMIN"):
                    found.setdefault("max" if item["parameter"] == "TMAX" else "min", []).append(
                        (base.accumulation_start(item["description"]), item))
            pair = extreme_pair(found, previous)
            if pair is None:
                raise base.NotReady(f"GFS sflux has no TMAX/TMIN at +{lead}h")
            start, high, low = pair
            decoded = []
            for item in (high, low):
                length = item.get("length") or provider.client.file_size(url) - item["offset"]
                decoded.append(base.decode(provider.client.get(url, (item["offset"], item["offset"] + length - 1)),
                                           cycle, lead, "temperature_2m"))
            check_window(decoded, start, lead)
            return start, decoded[0], decoded[1]
        return provider._mirrors([f"{root}/{relative}" for root in base.GFS_BASES], read)

    def cmc_extremes(self, cycle, lead, previous):
        relative = f"{cycle[:8]}/WXO-DD/model_gdps/15km/{cycle[8:]}/{lead:03}/"
        decoded = []
        for kind in ("max", "min"):
            name = f"{cycle[:8]}T{cycle[8:]}Z_MSC_GDPS_{CMC_EXTREME[kind]}_LatLon0.15_PT{lead:03}H.grib2"
            decoded.append(self.provider._mirrors(
                [f"{root}/{relative}{name}" for root in base.CANADA_BASES],
                lambda url: base.decode(self.client.get(url), cycle, lead, "temperature_2m")))
        return window_of(decoded, lead), decoded[0], decoded[1]

    def icon_extremes(self, cycle, lead, previous):
        decoded = [self.provider.icon.field(cycle, lead, ICON_EXTREME[kind]) for kind in ("max", "min")]
        if any(field.metadata.get("units") != "K" for field in decoded):
            raise ValueError("Expected ICON 2 m max/min temperature in K")
        return window_of(decoded, lead), decoded[0], decoded[1]

    # --- AIGFS ---------------------------------------------------------------------------------
    def aigfs_reference(self, cycle):
        if self._reference is None:
            gfs = MeteogramSource("gfs", self.client).pgrb2(cycle, 0, {"terrain_height", "land_mask"})
            self._reference = gfs["terrain_height"], gfs["land_mask"]
        return self._reference

    def aigfs_surface(self, cycle, lead):
        from ..extended_sources import aigfs_surface_fields, regional
        terrain, land = self.aigfs_reference(cycle)
        extra = AigfsExtra(self.provider, cycle, terrain, land)
        extra.prefetch(lead, ("wind_u_10m", "wind_v_10m"))
        surface = aigfs_surface_fields(extra, lead)
        lat, lon = surface["latitude"], surface["longitude"]
        dew = dewpoint_from_relative_humidity(surface["temperature_2m"], surface["relative_humidity_2m"])
        fields = {"temperature_2m": base.Decoded(surface["temperature_2m"], lat, lon, {}),
                  "dewpoint_2m": base.Decoded(dew, lat, lon, {})}
        for key in ("wind_u_10m", "wind_v_10m", "pressure_msl"):
            fields[key] = regional(extra.get(lead, key))
        return fields

    # --- UKMO ----------------------------------------------------------------------------------
    def ukmo_field(self, cycle, hour, token, unit, *, duration=None):
        if self.reader is None or self.reader.cycle != cycle:
            from ..ukmo import NativeReader
            # Whole ~7-8 MB files: ~1 s each and parallel across leads, against ~3 s of ranged reads
            # that h5py's global lock serialises (12-19).
            from .. import grib_stage
            # On the stage's box while the charts' UKMO regions are read (12-21), so staged and downloaded
            # fields of this reader share one grid.
            kwargs = {"bounds": grib_stage.BOX} if grib_stage.READER is not None else {}
            self.reader = NativeReader(self.client.root / "ukmo-native", cycle, whole_file=True, **kwargs)
        arrays, _ = self.reader.field(hour, token, unit=unit, duration=duration)
        return base.Decoded(arrays["value"], arrays["latitude"], arrays["longitude"], {})

    def ukmo_lead(self, cycle, lead):
        from ..ukmo import native_interval
        fields = {key: self.ukmo_field(cycle, lead, token, unit) for key, (token, unit) in UKMO_SURFACE.items()}
        speed = self.ukmo_field(cycle, lead, "wind_speed_at_10m", "m s-1")
        direction = np.deg2rad(self.ukmo_field(cycle, lead, "wind_direction_at_10m", "degrees").values)
        lat, lon = speed.latitude, speed.longitude
        fields["wind_u_10m"] = base.Decoded(-speed.values * np.sin(direction), lat, lon, {})
        fields["wind_v_10m"] = base.Decoded(-speed.values * np.cos(direction), lat, lon, {})
        rain = np.zeros_like(speed.values, dtype=np.float64)
        previous = self.previous(cycle, lead)
        if previous is not None:
            for hour in ukmo_rain_hours(lead, previous):
                duration = native_interval(hour)
                rain = rain + self.ukmo_field(cycle, hour, f"precipitation_accumulation-PT{duration:02}H", "m",
                                              duration=duration).values * 1000
        fields["precipitation"] = base.Decoded(rain, lat, lon, {})
        start = None
        if previous is not None:
            extremes = optional(lambda: self.ukmo_extremes(cycle, lead, previous), "ukmo", cycle, lead)
            if extremes is not None:
                fields[EXTREME_KEYS["max"]], fields[EXTREME_KEYS["min"]] = extremes
                start = previous
        lat, lon, boxed = _box(fields)
        return self.with_upper(cycle, lead, lat, lon, physical(boxed, start))

    def ukmo_extremes(self, cycle, lead, previous):
        """Max of the 1/3/6 h max files (min of the min files) whose windows tile (previous, lead]."""
        from ..ukmo import native_interval
        result = []
        for kind, reduce in (("max", np.maximum), ("min", np.minimum)):
            value = None
            for hour in ukmo_rain_hours(lead, previous):
                duration = native_interval(hour)
                field = self.ukmo_field(cycle, hour, f"{UKMO_EXTREME[kind]}-PT{duration:02}H", "K", duration=duration)
                value = field.values if value is None else reduce(value, field.values)
            result.append(base.Decoded(value, field.latitude, field.longitude, {}))
        return tuple(result)

    def ukmo_levels(self, cycle):
        """Ranged reader on the verification box (it holds the meteogram box), one per cycle."""
        if getattr(self, "_level_reader", None) is None or self._level_reader.cycle != cycle:
            from ..ukmo import NativeReader
            from ..verify.upper import BOX as SONDE_BOX
            self._level_reader = NativeReader(self.client.root / "ukmo-levels", cycle,
                                              bounds=(SONDE_BOX["south"] - 0.5, SONDE_BOX["north"] + 0.5,
                                                      SONDE_BOX["west"] - 0.5, SONDE_BOX["east"] + 0.5))
        return self._level_reader

    def ukmo_upper(self, cycle, lead):
        """Pressure-level fields (``UPPER_KEYS``, K / m s-1 / m2 s-2) from the UKMO pressure-level files."""
        reader = self.ukmo_levels(cycle)
        verify = verify_lead("ukmo", cycle, lead)
        read = lambda token, levels, unit: reader.field(lead, token, levels, unit=unit)[0]
        temperature = read("temperature_on_pressure_levels", (925, 850, 700), "K")
        heights = read("geopotential_height_on_pressure_levels", (500,), "m")
        wind_levels = (925, 850, policy.top_level(cycle)) if verify else (925, 850)
        speed = read("wind_speed_on_pressure_levels", wind_levels, "m s-1")
        direction = read("wind_direction_on_pressure_levels", wind_levels, "degrees")
        lat, lon = np.asarray(heights["latitude"]), np.asarray(heights["longitude"])
        decoded = lambda values: base.Decoded(np.asarray(values, dtype=np.float64), lat, lon, {})
        fields = {f"temperature_{level}": decoded(temperature[f"value_{level}"]) for level in (925, 850, 700)}
        fields["geopotential_500"] = decoded(heights["value_500"] * base.GRAVITY)
        for level in wind_levels:
            rad = np.deg2rad(direction[f"value_{level}"])
            fields[f"wind_u_{level}"] = decoded(-speed[f"value_{level}"] * np.sin(rad))
            fields[f"wind_v_{level}"] = decoded(-speed[f"value_{level}"] * np.cos(rad))
        self._ukmo_levels = (cycle, lead, fields)
        return {key: fields[key] for key in UPPER_KEYS}

    def ukmo_verify(self, cycle, lead):
        """Verification pack fields from the pressure levels ``ukmo_upper`` just read, plus 700 hPa RH."""
        from ..verify import upper as verify
        held = getattr(self, "_ukmo_levels", None)
        if not held or held[:2] != (cycle, lead):
            self.ukmo_upper(cycle, lead)
        fields = dict(self._ukmo_levels[2])
        humidity = self.ukmo_levels(cycle).field(lead, "relative_humidity_on_pressure_levels", (700,), unit="1")[0]
        t700 = fields["temperature_700"].values
        es = 611.2 * np.exp(17.67 * (t700 - 273.15) / (t700 - 29.65))
        e = np.clip(np.asarray(humidity["value_700"], dtype=np.float64), 0.001, 1.0) * es
        reference = fields["temperature_700"]
        fields["specific_humidity_700"] = base.Decoded(0.622 * e / (70000.0 - 0.378 * e), reference.latitude,
                                                       reference.longitude, {})
        lat, lon, values = verify.boxed({key: fields[key] for key in verify.source_keys(cycle)})
        return lat, lon, verify.physical(values, cycle)

    # --- shared --------------------------------------------------------------------------------
    def pgrb2(self, cycle, hour, wanted):
        self.client.context = {"model": "gfs", "cycle": cycle, "hour": hour, "source_kind": "meteogram"}
        relative = f"gfs.{cycle[:8]}/{cycle[8:]}/atmos/gfs.t{cycle[8:]}z.pgrb2.0p25.f{hour:03}"
        provider = base.Provider("gfs", self.client)
        return provider._mirrors([f"{root}/{relative}" for root in base.GFS_BASES],
                                 lambda url: provider._noaa_file(url, cycle, hour, wanted))

    def gfs_land(self, cycle, terrain, model):
        """GFS land mask at the nearest GFS point, for models without a usable land mask."""
        gfs = self.pgrb2(cycle, 0, {"land_mask"})["land_mask"]
        values = nearest(gfs, terrain.latitude, terrain.longitude)
        return (base.Decoded(values, terrain.latitude, terrain.longitude, {}),
                f"gfs LAND nearest ({model} mask unavailable)")

    def _cmc_land(self, cycle, terrain):
        """GDPS land mask file; its datamart name is not confirmed, so try known spellings and fall
        back to the GFS land mask taken at the nearest GFS point."""
        relative = f"{cycle[:8]}/WXO-DD/model_gdps/15km/{cycle[8:]}/000/"
        for part in CMC_LAND_PARTS:
            name = f"{cycle[:8]}T{cycle[8:]}Z_MSC_GDPS_{part}_LatLon0.15_PT000H.grib2"
            try:
                field = self.provider._mirrors([f"{root}/{relative}{name}" for root in base.CANADA_BASES],
                                               lambda url: base.decode(self.client.get(url), cycle, 0, "land_mask"))
                return field, f"cmc {part}"
            except (base.NotReady, ValueError, requests.RequestException):
                continue
        return self.gfs_land(cycle, terrain, "cmc")


def window_of(decoded, lead):
    """The window start both GRIB max/min fields state (startStep), checked to end at ``lead``."""
    start = int(decoded[0].metadata.get("startStep") or 0)
    check_window(decoded, start, lead)
    return start


def check_window(decoded, start, lead):
    for field in decoded:
        meta = field.metadata
        if int(meta.get("startStep") or 0) != start or int(meta.get("endStep")) != lead or not 0 <= start < lead:
            raise ValueError(f"2 m max/min window {meta.get('startStep')}-{meta.get('endStep')} h is not {start}-{lead} h")


def nearest(field, latitude, longitude):
    """Nearest-point values of a lat/lon ``field`` at the target axes."""
    rows = np.abs(field.latitude[:, None] - np.asarray(latitude)[None, :]).argmin(axis=0)
    cols = np.abs(field.longitude[:, None] - np.asarray(longitude)[None, :]).argmin(axis=0)
    return np.asarray(field.values)[np.ix_(rows, cols)]
