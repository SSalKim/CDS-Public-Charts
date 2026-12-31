"""Pure scheduling, product, and retention policy for the public chart pipeline."""
from datetime import datetime, timedelta, timezone
import re

from .dates import parse_cycle
from .chart_style import ASIA_LAYOUT_CUTOVER, WINDOW_RULES_CUTOVER

# ECMWF keeps up to 9 six-hourly cycles, and retention_current removes any older than 48 h.
RETENTION = {"aifs": 9, "gfs": 9, "aigfs": 9, "cmc": 5, "ecmwf": 9, "ecmwf01": 9, "icon": 9, "ukmo": 9}
CYCLE_STEP = {"aifs": 6, "gfs": 6, "aigfs": 6, "cmc": 12, "ecmwf": 6, "ecmwf01": 6, "icon": 6, "ukmo": 6}
# From this cycle GFS, AIFS and AIGFS run to 360 h, and ECMWF 00/12Z adds its own 252-360 h charts after the
# KMA ECMWF images, which stop at 240 h.
EXTENSION_CUTOVER = "2026112212"
ECMWF_EXTENSION_HOURS = tuple(range(252, 361, 12))
# From this cycle ECMWF 00/12Z also gets our own Korea charts for KMA's leads (0-240 h), drawn from the
# 0.1 deg asia files the ingest already stages (ecmwf_stage), so nothing more is downloaded. KMA's own
# Korea images are 0.25 deg; the viewer lets the reader choose. No Asia charts: KMA's stay in use.
# None makes none.
ECMWF_KOREA_CUTOVER = "2026122212"
# 00/12Z cycles read from ECMWF's open data instead of the KMA APIHUB (12-27, user): the hub had stopped
# resetting its daily limits, so until KMA is back at work (12-28 09 KST) the backup key's 50 GB is kept for
# the daytime 00Z. A cycle costs about 11.5 GB there. The same charts and guidance come later: 0.25 deg about
# 7.5 h and 0.1 deg about 9.5 h after the cycle, the guidance 3-hourly to 144 h.
# As at 06/18Z, 252-360 h Korea charts are drawn from 0.25 deg first (user), and again once 0.1 deg is out; without
# it by this long after the cycle the 0.25 deg ones stay.
ECMWF_OPEN_CYCLES = frozenset({"2026122612", "2026122712"})
# KIM guidance from the whole files on the backup key when the box API refuses: 00/12Z from
# this cycle on, until the daily limits are reset (12-27, user).
KIM_FILES_FROM = "2026122700"
ECMWF_OPEN_REDRAW_UNTIL = timedelta(hours=15)
ECMWF_KOREA_HOURS = tuple(range(0, 85, 3)) + (90, 96) + tuple(range(108, 241, 12))
# ECMWF 06/18Z Korea charts at 0.1 deg (12-22, user). KMA APIHUB has no 06/18Z file; ECMWF's open data
# publishes its 0.1 deg files exactly 2 h after the 0.25 deg ones, all leads at once (0-144 h). They are a
# model of their own beside the 0.25 deg "ecmwf" charts of the same cycle, so the later charts never hold
# back or replace the earlier ones. To stop them, move its MODEL_START_CYCLE to a later cycle.
ECMWF_FINE = "ecmwf01"
SOURCE_CHECK_DELAY = timedelta(hours=3)
MODEL_SOURCE_CHECK_DELAY = {"icon": timedelta(hours=2, minutes=30), ECMWF_FINE: timedelta(hours=8, minutes=15)}
# Until shortly before a model's usual first input a cycle is probed every 10 minutes, not every
# minute, so an unusually early release is still caught. Each start is the earliest first detection
# of 2026-11-25..12-03 (UTC, after the cycle time) less 10-15 minutes. ICON keeps its check delay.
SLOW_PROBE_SECONDS = 600
# Pending reason of a lead whose upper-air charts went ahead while its surface inputs still load
# (producer.produce_lead with_surface=False, parallel.prefetch_or_defer; 12-21, user).
SURFACE_LOADING = "surface_inputs_loading"
_SOURCE_FIRST_SEEN = {"gfs": (3, 15), "aigfs": (3, 20), "cmc": (3, 35), "aifs": (5, 5), "ukmo": (5, 15)}
FAST_PROBE_AFTER = {**{(model, hour): timedelta(hours=h, minutes=m) for model, (h, m) in _SOURCE_FIRST_SEEN.items()
                       for hour in (0, 6, 12, 18)},
                    **{("ecmwf", hour): timedelta(hours=7, minutes=20) for hour in (0, 12)},
                    **{("ecmwf", hour): timedelta(hours=6, minutes=15) for hour in (6, 18)},
                    **{(ECMWF_FINE, hour): timedelta(hours=8, minutes=20) for hour in (6, 18)}}
# ECMWF 00/12 UTC from KMA APIHUB (apihub_ecmwf.use): its 0.25 deg nhem files reach 252 h about 7 h
# after the cycle (12-18: h252 16:00 KST, h360 16:36 KST), half an hour before the open data, so the
# 1-minute probing starts at 6:45 instead of 7:20 (12-20 00Z: first seen only at 07:30 UTC).
APIHUB_FAST_PROBE_AFTER = timedelta(hours=6, minutes=45)
# The ingest stages its first lead about 5 h 50 min after the cycle; the Korea-only leads follow its list.
KOREA_FAST_PROBE_AFTER = timedelta(hours=5, minutes=35)
ZERO_ACRAIN_CUTOVER = "2026111612"
MODEL_START_CYCLE = {"ecmwf": "2026111606", ECMWF_FINE: "2026122206", "icon": "2026111612", "ukmo": "2026111800"}
TITLES = {"aifs": "ECMWF AIFS-Single (N320)", "gfs": "NCEP GFS (C768 L127)",
          "aigfs": "NCEP AIGFS (0.25\u00b0)", "cmc": "CMC GDPS (GEM 0.135\u00b0 L84)",
          "ecmwf": "ECMWF IFS (TCo1279 L137)"}
TITLES[ECMWF_FINE] = TITLES["ecmwf"]
TITLES["icon"] = "DWD ICON (R03B07 L120)"
TITLES["ukmo"] = "UKMO (UM N1280 L70)"
# ECMWF charts come from 0.1 deg files (Korea) and 0.25 deg files (Asia, 06/18Z low resolution). From this
# cycle their title names the grid that was drawn, before the model's own grid in brackets (12-22, user).
# Every other model keeps its one title.
ECMWF_TITLE_GRID_CUTOVER = "2026122206"
# CMC's title used the ring character for its degree sign; whole cycles change to the real one from here.
CMC_DEGREE_SIGN_CUTOVER = "2026122300"
ECMWF_GRID_TITLE = "ECMWF IFS {grid}\u00b0 (TCo1279 L137)"


def chart_title(model, cycle, latitude):
    """The model name on a chart; ``latitude`` is the axis of the drawn fields, so a lead that fell back
    from the 0.1 deg to the 0.25 deg source names the grid it really used."""
    if model == "cmc" and cycle < CMC_DEGREE_SIGN_CUTOVER:
        return TITLES["cmc"].replace("\u00b0", "\u02da")
    if model not in {"ecmwf", ECMWF_FINE} or cycle < ECMWF_TITLE_GRID_CUTOVER:
        return TITLES[model]
    spacing = abs(float(latitude[-1]) - float(latitude[0])) / (len(latitude) - 1)
    return ECMWF_GRID_TITLE.format(grid=f"{spacing:.2f}".rstrip("0"))


# From this cycle the file names of the drawn ECMWF charts say which grid was drawn: ecmw1 is 0.1 deg (Korea) and
# ecmw2 is 0.25 deg (Korea and Asia), and WeatherNext 3 charts are named like every other model's, with wn3
# (12-24, user). Folders, manifest rows and earlier cycles keep the model names; readers accept both.
IMAGE_PREFIX_CUTOVER = "2026122406"
# From this cycle the UKMO charts drawn here are named ukum, as in KMA's own file names (12-28, user).
UKUM_PREFIX_CUTOVER = "2026122812"
# Prefixes that are not a model name, and the models whose charts carry them.
IMAGE_PREFIX_MODELS = {"ecmw1": ("ecmwf", ECMWF_FINE), "ecmw2": ("ecmwf",), "ukum": ("ukmo",)}


def image_prefix(model, cycle, domain, *, coarse=False):
    """The first part of a chart's file name. ``coarse``: a Korea map that is 0.1 deg in its cycle (00/12Z) was
    drawn from the 0.25 deg fields after all."""
    if model == "ukmo":
        return "ukum" if cycle >= UKUM_PREFIX_CUTOVER else model
    if model not in {"ecmwf", ECMWF_FINE} or cycle < IMAGE_PREFIX_CUTOVER:
        return model
    fine = domain == "hkor" and not coarse and (model == ECMWF_FINE or parse_cycle(cycle).hour in (0, 12))
    return "ecmw1" if fine else "ecmw2"


def image_subject(product, domain):
    """The map and product part of a chart's file name; the isentropic charts are korea_isen_300K (12-24, user)."""
    return f"korea_isen_{product[4:]}K" if isentropic(product) else f"{domain}_{product}"


MAX_IMAGE_BYTES = 14_000_000_000
PIPELINE_VERSION = 7
WINTER_DIAGNOSTIC_CUTOVER = "2026111800"
WINTER_REGION_CUTOVER = "2026111812"
UKMO_DATELINE_CUTOVER = "2026111812"
# 256-colour palette encoding starts here; earlier cycles keep their images and versions.
PALETTE_CUTOVER = "2026111912"
PALETTE_RENDER_STEP = 100
# KMA-style drawing: terrain-weighted MSLP smoothing and one km-based extrema policy for every
# model. Earlier cycles keep their images and versions.
KMA_STYLE_CUTOVER = "2026111912"
KMA_STYLE_RENDER_STEP = 200
# Model-calibrated display smoothing (see quality.MODEL_TERRAIN_KM): km-based contour smoothing,
# per-model high-terrain MSLP smoothing, below-ground smoothing of 925-700 hPa, no plateau ring pruning.
SMOOTHING_CUTOVER = "2026112018"
SMOOTHING_RENDER_STEP = 400
# UKMO pressure levels below the terrain are drawn from the model's own extrapolated values, like
# every other model's, instead of being blanked by UKMO's below-surface flag (white holes over the
# Kaema Plateau, Tibet and Japan). Below ground they are smoothed as KMA's own UKMO charts show
# them: 75 km on the Asia map, 11 km on the Korea map. The SR snow depth likewise keeps cells where
# 850 hPa lies below ground. Starts with the first cycle whose 156/168 h charts showed the holes;
# those are rerendered.
UKMO_BELOW_GROUND_CUTOVER = "2026120112"
UKMO_BELOW_GROUND_RENDER_STEP = 800
KEY_PATTERN = re.compile(r"(aifs|gfs|aigfs|cmc|ecmwf|ecmwf01|icon|ukmo)/(\d{10})/(\d{3})/([a-z0-9_]+)/(asia|hkor)")


def winter_composite(cycle,model,product,domain):
    return (model in {"aifs","gfs","aigfs","cmc","ecmwf",ECMWF_FINE,"icon","ukmo"} and winter(model,cycle) and domain=="hkor"
            and product in {"surfce","acptot","acptot1","acrain","acrain1"})


def palette_enabled(cycle):
    return cycle>=PALETTE_CUTOVER


def kma_style(cycle):
    return cycle>=KMA_STYLE_CUTOVER


def model_smoothing(cycle):
    return cycle>=SMOOTHING_CUTOVER


def ukmo_below_ground(cycle):
    return cycle>=UKMO_BELOW_GROUND_CUTOVER


# From this cycle UKMO snowfall in cells that stay at or below 0 C for the whole native interval
# is total precipitation minus large-scale rainfall accumulation, instead of the trapezoid of
# instantaneous large-scale snowfall rates. The trapezoid kept a median 91-96 % of that amount
# and lost 3-8 % of the hatched sub-freezing cells on 2026120400 (hourly leads).
UKMO_SNOW_RAIN_SPLIT_CUTOVER = "2026120412"


def ukmo_snow_rain_split(cycle):
    return cycle>=UKMO_SNOW_RAIN_SPLIT_CUTOVER


# From this cycle, screen humidity above 100% counts as 100% when deciding the winter precipitation
# type and wet bulb. Before it, such cells were dropped (CMC/ICON: SR depth 0; UKMO: masked SR depth
# and wet bulb). Only these decisions see the capped value; stored humidity is left as published.
WINTER_RH_CAP_CUTOVER = "2026121100"


def winter_rh_cap(cycle):
    return cycle>=WINTER_RH_CAP_CUTOVER


# SR snow depth over KMA's display windows (12-22, user), while KMA answers whether that is what its
# formula means. KMA puts the whole display window's rain (3 h to 84 h, 6 h to 96 h, 12 h after) into the
# natural-log ratio unchanged and judges T/RH/T850 at the window's end; checked on its ECMWF and KIM
# images of 2026122100 (12-21). Ours normalised every native step to a 3 h-equivalent intensity.
# To go back, set KMA_SNOW_WINDOW_END to the first cycle that should use the 3 h-equivalent again
# (and the same constants in the viewer's meteogram-core.js); cycles in between keep their method.
KMA_SNOW_WINDOW_CUTOVER = "2026122212"
KMA_SNOW_WINDOW_END = None
KMA_SNOW_WINDOW_RENDER_STEP = 1600


def kma_snow_window(cycle):
    return cycle>=KMA_SNOW_WINDOW_CUTOVER and (KMA_SNOW_WINDOW_END is None or cycle<KMA_SNOW_WINDOW_END)


# Green horizontal hatch on the winter acptot charts from this cycle (12-28, user): nearly pure snow inside
# the magenta snow area, as KMA's KIM global charts show since 2026122800. KMA has not described it; against
# the KIM output files it marks window snowfall of about 95% or more of the window's precipitation.
# From the same cycle UKMO snowfall is split in every cell (ukmo.split_snowfall), not only below freezing.
# and AIGFS snowfall is its rain times a chance of snow (extended_sources.aigfs_snow_chance).
# User rule: the magenta area of the first panel is always the snowfall area of the second (> 0.25 mm of the
# same field); the KMA surface rule only decides where the SR depth may be computed.
PURE_SNOW_CUTOVER = "2026122812"
PURE_SNOW_RENDER_STEP = 3200
# The hatch ends on the magenta edge since #226; acptot charts of 2026122812 drawn before it are drawn again.
PURE_SNOW_EDGE_RENDER_STEP = 12800


def pure_snow(cycle):
    return cycle>=PURE_SNOW_CUTOVER


# From this cycle (12-29, user) the AIGFS 2 m humidity comes from a small network (public_charts/aigfs_humidity.py)
# and so does its share of snow, which sees the layers above the surface (public_charts/aigfs_snow.py).
AIGFS_LEARNED_CUTOVER = "2026122906"


def aigfs_learned(cycle):
    return cycle>=AIGFS_LEARNED_CUTOVER


# KIM's td2m is made of a relative humidity over ice as if it were over water: below 0 degC 0.3 to 3 degC above the dewpoint
# of its own q2m (12-29, user). From this cycle the station forecasts hold it over water; the verification corrects those before.
KIM_DEWPOINT_CUTOVER = "2026122912"


def kim_dewpoint_as_given(cycle):
    return cycle<KIM_DEWPOINT_CUTOVER


# WeatherNext 3 publishes no snowfall either: from this cycle its charts use the same share of snow (12-29, user).
WEATHERNEXT_SNOW_CUTOVER = "2026122912"


def weathernext_snow(cycle):
    return cycle>=WEATHERNEXT_SNOW_CUTOVER


# Centres and extreme values by KMA's window rule (chart_style.WINDOW_RULES); a cycle that began before the merge is drawn again.
WINDOW_RULES_RENDER_STEP = 25600
# The Korea map's own windows and its limit of letters (chart_style.KOREA_WINDOW_CELLS). They begin in the middle of cycle
# 2026123100: its charts drawn before the merge stay as they are (user), so the version changes from the next cycle on.
KOREA_LETTERS_VERSION_CUTOVER = "2026123106"
KOREA_LETTERS_RENDER_STEP = 51200


def render_version(cycle,model=None,product=None,domain=None):
    base=_layout_render_version(cycle,model,product,domain)
    return (base+(PALETTE_RENDER_STEP if palette_enabled(cycle) else 0)
            +(GFS_OWN_GRIDS_RENDER_STEP if gfs_own_grids(model,cycle) and (product in SURFACE_PRODUCTS or
              product!="surfce" and winter_composite(cycle,model,product,domain)) else 0)
            +(KMA_STYLE_RENDER_STEP if kma_style(cycle) else 0)
            +(WINDOW_RULES_RENDER_STEP if cycle>=WINDOW_RULES_CUTOVER else 0)
            +(KOREA_LETTERS_RENDER_STEP if domain!="asia" and cycle>=KOREA_LETTERS_VERSION_CUTOVER else 0)
            +(SMOOTHING_RENDER_STEP if model_smoothing(cycle) else 0)
            +(UKMO_BELOW_GROUND_RENDER_STEP if model=="ukmo" and ukmo_below_ground(cycle) else 0)
            +(KMA_SNOW_WINDOW_RENDER_STEP if kma_snow_window(cycle) and product!="surfce"
              and winter_composite(cycle,model,product,domain) else 0)
            +(PURE_SNOW_RENDER_STEP if pure_snow(cycle) and product!="surfce"
              and winter_composite(cycle,model,product,domain) else 0)
            +(PURE_SNOW_EDGE_RENDER_STEP if pure_snow(cycle) and product in {"acptot","acptot1"}
              and winter_composite(cycle,model,product,domain) else 0))


def _layout_render_version(cycle,model=None,product=None,domain=None):
    if winter_composite(cycle,model,product,domain):
        if cycle>=WINTER_REGION_CUTOVER and product in {"acrain","acrain1"}:
            return 12
        return 10 if cycle>=WINTER_REGION_CUTOVER else 9 if model=="ukmo" else 8
    if model=="ukmo" and domain=="asia" and ukmo_dateline_enabled(cycle):
        return 11
    if cycle >= WINTER_DIAGNOSTIC_CUTOVER:
        if model in {"gfs","ukmo"} and domain=="hkor" and product in {"surfce","acptot","acptot1","acrain","acrain1"}:
            return 7
        return 5 if model=="ukmo" else 4
    return 3 if cycle >= ASIA_LAYOUT_CUTOVER else 2


def finer_korea_is_out(row):
    """A 0.25 deg Korea chart (its file name says so) of ECMWF_OPEN_CYCLES whose 0.1 deg fields are out by now."""
    if row["cycle"] not in ECMWF_OPEN_CYCLES or not str(row.get("file_id")).startswith("r2_ecmw2_hkor_"):
        return False
    from . import apihub_ecmwf
    return apihub_ecmwf.FINE_AFTER <= apihub_ecmwf.age(row["cycle"]) < ECMWF_OPEN_REDRAW_UNTIL


def render_is_current(row):
    cycle,model,product,domain=row["cycle"],row["model"],row.get("product"),row.get("domain")
    if finer_korea_is_out(row):
        return False
    if cycle<WINTER_REGION_CUTOVER and winter_composite(cycle,model,product,domain):
        return True
    if model=="ukmo" and domain=="asia" and not ukmo_dateline_enabled(cycle):
        return True
    return row.get("render_version")==render_version(cycle,model,product,domain)


def ukmo_dateline_enabled(cycle):
    return cycle>=UKMO_DATELINE_CUTOVER


def ukmo_full_catalog(cycle,hour):
    return parse_cycle(cycle).hour in (6,18) or hour>144


def korea_only(model, cycle, hour):
    """Leads whose Asia charts are not made: KMA's own (00/12Z) or the 0.25 deg ones (06/18Z) are in use."""
    return model == ECMWF_FINE or korea_staged(model, cycle, hour)


def korea_staged(model, cycle, hour):
    """ECMWF 00/12Z leads KMA also draws: our Korea charts only, from the ingest's staged asia files."""
    return (model == "ecmwf" and ECMWF_KOREA_CUTOVER is not None and cycle >= ECMWF_KOREA_CUTOVER
            and hour <= 240 and parse_cycle(cycle).hour in (0, 12))


def ukmo_gate_hour(cycle,hour):
    return None if parse_cycle(cycle).hour in (6,18) else min(hour,144)


# Computed charts that extend KMA's own leads wait for the KMA image they continue: UKMO 00/12Z
# for the same lead (156/168 h wait for 144 h) and ECMWF 00/12Z 252-360 h for KMA's 240 h.
KMA_GATED_MODELS = frozenset({"ukmo", "ecmwf"})


def kma_gate_hour(model, cycle, hour):
    if model == "ukmo":
        return ukmo_gate_hour(cycle, hour)
    if model == "ecmwf" and parse_cycle(cycle).hour in (0, 12) and hour > 240:
        return 240
    return None


def kma_public(row):
    reference = kma_gate_hour(row["model"], row["cycle"], row["hour"])
    return reference is None or bool(row.get("kma_confirmed_at")) and (
        row["hour"] == reference or row.get("kma_reference_hour") == reference)


def ukmo_public(row):
    return kma_public(row)


def extended(cycle):
    return bool(cycle) and cycle >= EXTENSION_CUTOVER


# First cycle whose AIFS and AIGFS charts are 3-hourly to 84 h (ai3h: a network fills the hours between their
# 6-hourly output and splits their 6 h rain). The viewer has the same date (AI_3H_START, AI_3H_CUTOVER).
AI_3H_CUTOVER = "2026122906"


# First cycle whose weekly guidance is 3-hourly to 240 h (user, 12-29): the guidance runs the network itself after the
# charts' 84 h.
AI_3H_LONG_CUTOVER = "2026122912"


def ai_3h_long(model, cycle):
    return ai_3h(model, cycle) and cycle >= AI_3H_LONG_CUTOVER


def ai_3h(model, cycle):
    return model in {"aifs", "aigfs"} and bool(cycle) and cycle >= AI_3H_CUTOVER


# First WeatherNext 3 run whose charts are 3-hourly from +6 to +84 h (weathernext_middle; the viewer has the same run,
# WN3_3H_START and WN3_3H_CUTOVER). The network knows 300 hPa, not the 200 hPa of the May-October charts: until it has
# learned that level, those months stay 6-hourly here.
WN3_3H_CUTOVER = "2026122912"


def wn3_3h(cycle):
    return bool(cycle) and cycle >= WN3_3H_CUTOVER and top_level(cycle) == 300


def interpolated_label(model, cycle, hour):
    """Note on every chart of the 3-hourly part of a run, published hours too (ai3h; user, 12-29), else None."""
    from . import ai3h
    return ai3h.LABEL if ai_3h(model, cycle) and hour <= ai3h.LAST_HOUR else None


def hours(model, cycle=None):
    step = 6 if model in {"aifs", "aigfs"} and not ai_3h(model, cycle) else 3
    if model not in RETENTION and model != "icon":
        raise ValueError("Unknown model")
    maximum = 144 if model in {"ecmwf",ECMWF_FINE,"ukmo"} else 240
    if model in {"aifs", "aigfs", "gfs"} and extended(cycle):
        maximum = 360
    if model == "ecmwf" and cycle and parse_cycle(cycle).hour in (0, 12):
        return (ECMWF_KOREA_HOURS if korea_staged(model, cycle, 0) else ()) + ECMWF_EXTENSION_HOURS
    if model=="ukmo":
        if cycle and parse_cycle(cycle).hour in (6,18):
            return tuple(range(0,70,3))
        if cycle and not winter(model,cycle):
            return (156,168)
        maximum=168
    if model == "icon":
        maximum = 120 if cycle and parse_cycle(cycle).hour in (6, 18) else 180
    return tuple(range(0, 85, step)) + (90, 96) + tuple(range(108, maximum + 1, 12))


def supports_cycle(model, cycle):
    hour = parse_cycle(cycle).hour
    if model=="ukmo":
        return hour in (0,6,12,18)
    if model == "icon":
        return hour in (0, 6, 12, 18)
    if model == ECMWF_FINE:
        return hour in (6, 18)
    if model == "ecmwf":
        return hour in (6, 18) or hour in (0, 12) and extended(cycle)
    return hour in range(0, 24, CYCLE_STEP[model])


def start_cycle(model, configured=None):
    return max(configured or "", MODEL_START_CYCLE.get(model, ""))


def hourly_gfs_snow(cycle):
    return cycle >= WINTER_DIAGNOSTIC_CUTOVER


# From this cycle an hour whose endpoint has no GFS precipitation type takes its phase from the
# KMA surface rule instead of counting as rain. CSNOW is only set where precipitation falls at the
# instant, so snow that stopped before the hour's end was dropped: against ASOS phase on 15 snow
# days of winter 2025-26 (6 h leads) CSI rose from 0.88 to 0.95 and the snow share of observed-snow
# precipitation from 0.82 to 0.97.
GFS_SNOW_GAPFILL_CUTOVER = "2026120412"
# AIGFS has no 2 m humidity or snowfall. From this cycle its winter charts carry 2 m RH down from
# 1000/925/850 hPa to an MSLP+terrain surface pressure and use the KMA surface rule for snowfall.
# Inside GFS that RH proxy matched GFS's own 2 m RH within ~2 % (snow-area CSI 0.99, SR depth r 0.996).
AIGFS_WINTER_CUTOVER = "2026120412"
# Over the sea the carried-down RH is too dry when cold air flows over warm water (moisture from the
# sea stays below 925 hPa): about -5 % against GFS's own 2 m RH. From this cycle a GFS-fitted
# correction is added over the sea only; it cut sea MAE in GFS, ECMWF, UKMO, CMC and ICON alike.
AIGFS_SEA_RH_CUTOVER = "2026120412"


def aigfs_sea_rh(cycle):
    return cycle >= AIGFS_SEA_RH_CUTOVER


# From this cycle the sea correction is phased in with the air-sea contrast (T2m - T850 from 8 to 12 K)
# and also covers land cells touching the sea, where onshore sea-effect air is as moist near the ground:
# coastal land at 13 K and above had the same dry bias (GFS -7.7 %, CSI 0.847 -> 0.941 when corrected),
# while inland cells at that contrast are rare and the correction made them too moist.
# Below 10 K it made the snow rule slightly worse (GFS CSI 0.981 -> 0.962, UKMO 0.953 -> 0.932);
# the lake-effect gain at 13 K and above is unchanged (GFS 0.880 -> 0.957, UKMO 0.544 -> 0.792).
AIGFS_SEA_RAMP_CUTOVER = "2026120418"


def aigfs_sea_ramp(cycle):
    return cycle >= AIGFS_SEA_RAMP_CUTOVER


# From this cycle the sea/coast correction also uses the 700 hPa contrast, the 925/850 hPa RH and the
# 925 hPa wind, fitted on GFS over ten cold-outbreak cases (including the 2026-11-19/20 lake-effect
# case). Leave-one-case-out it beat the earlier form in every held-out case at T2m-T850 >= 13 K.
AIGFS_SEA_FULL_CUTOVER = "2026120418"


def aigfs_sea_full(cycle):
    return cycle >= AIGFS_SEA_FULL_CUTOVER


def gfs_snow_gapfill(cycle):
    return cycle >= GFS_SNOW_GAPFILL_CUTOVER


def gfs_snow_checkpoint_prefix(cycle):
    return "gfs-hourly-v2/" if gfs_snow_gapfill(cycle) else "gfs-hourly-v1/"


# UKMO and ECMWF charts (ECMWF 06/18Z and 00/12Z 252-360 h) are shown for 48 h after the cycle, then removed;
# the viewer falls back to KMA's own images (UKMO to 144 h, ECMWF 00/12Z to 240 h).
PUBLIC_WINDOW_MODELS = frozenset({"ukmo", "ecmwf", ECMWF_FINE})
PUBLIC_WINDOW = timedelta(hours=48)


def retention_current(model,cycle,now=None):
    now=now or datetime.now(timezone.utc)
    return model not in PUBLIC_WINDOW_MODELS or timedelta(0)<=now-parse_cycle(cycle)<=PUBLIC_WINDOW


def source_check_delay(model=None):
    return MODEL_SOURCE_CHECK_DELAY.get(model, SOURCE_CHECK_DELAY)


def source_probe_wait(model, cycle, now, hour=None):
    """Extra wait before re-probing a missing input: up to 10 minutes before the usual window, else 0."""
    if now.tzinfo is None:
        raise ValueError("Timezone-aware time required")
    start = parse_cycle(cycle)
    offset = FAST_PROBE_AFTER.get((model, start.hour))
    if model == "ecmwf" and start.hour in (0, 12):
        from . import apihub_ecmwf
        if apihub_ecmwf.use(model, cycle):
            offset = (KOREA_FAST_PROBE_AFTER if hour is not None and korea_staged(model, cycle, hour)
                      else APIHUB_FAST_PROBE_AFTER)
    remaining = 0 if offset is None else (start + offset - now).total_seconds()
    return min(SLOW_PROBE_SECONDS, max(0, remaining))


def source_check_due(cycle, now=None, *, model=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("Timezone-aware time required")
    return parse_cycle(cycle) + source_check_delay(model) <= now


def cycle_candidates(model, now=None, depth=2):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("Timezone-aware time required")
    now = now.astimezone(timezone.utc)
    # Walk back six-hourly and keep only cycles the model produces (ECMWF 00/12Z join at the extension cutover).
    latest = now.replace(hour=now.hour // 6 * 6, minute=0, second=0, microsecond=0)
    result = []
    for n in range(4 * depth + 8):
        cycle = (latest - timedelta(hours=6 * n)).strftime("%Y%m%d%H")
        if supports_cycle(model, cycle):
            result.append(cycle)
            if len(result) == depth:
                break
    return result


# Precipitable water + MSLP (anltpw) and surface dewpoint depression (anlsfc), both maps, on every
# full-catalog lead from this cycle. They are drawn after a lead's other charts, so they never delay
# them. Earlier cycles are not backfilled.
SURFACE_PRODUCTS_CUTOVER = "2026121418"
SURFACE_PRODUCTS = ("anltpw", "anlsfc")


def surface_products(cycle):
    return SURFACE_PRODUCTS if cycle >= SURFACE_PRODUCTS_CUTOVER else ()


# From this cycle GFS draws every field on the grid it is published on (12-28, user). These two products
# read the native sflux Gaussian grid (~0.117 deg) instead of the 0.25 deg pgrb2, as rain and the winter
# charts already do. MSLP and the pressure levels are not in sflux: here and in the winter composites they
# are drawn on their own 0.25 deg grid, no longer interpolated onto sflux ("coarse" fields of the renderer).
GFS_OWN_GRIDS_CUTOVER = "2026122812"
GFS_OWN_GRIDS_RENDER_STEP = 6400


def gfs_own_grids(model, cycle):
    return model == "gfs" and cycle >= GFS_OWN_GRIDS_CUTOVER


# Isentropic charts (PV, pressure and wind on potential temperature surfaces; 12-24, user): ECMWF 00/12Z only,
# Korea map only, from the ingest's 0.1 deg files, after a lead's other charts. KMA draws 260-350 K every 5 K;
# ours are a choice by season (month of the cycle), which is all that has to change for other surfaces.
# Winter: 270-295 K every 5 K, so that ascent along the surfaces can be read near 925, 850 and 700 hPa (user;
# over Korea in the 2026122300 and 2026122400 forecasts theta there was 270-282, 273-286 and 280-295 K in 80 %
# of the cells), then one mid-level and one jet-level surface. The other seasons are not checked yet.
ISENTROPIC_CUTOVER = "2026122412"
ISENTROPIC_WINTER = (270, 275, 280, 285, 290, 295, 305, 320)
ISENTROPIC_SPRING_AUTUMN = (280, 285, 290, 300, 310, 320, 330, 345)
ISENTROPIC_SUMMER = (300, 305, 310, 315, 325, 335, 345, 350)


def isentropic(product):
    return re.fullmatch(r"isen\d{3}", product) is not None


def isentropic_products(model, cycle):
    if model != "ecmwf" or cycle < ISENTROPIC_CUTOVER or cycle[8:] not in ("00", "12"):
        return ()
    month = int(cycle[4:6])
    thetas = (ISENTROPIC_WINTER if month in (12, 1, 2, 3) else ISENTROPIC_SUMMER if month in (6, 7, 8, 9)
              else ISENTROPIC_SPRING_AUTUMN)
    return tuple(f"isen{theta}" for theta in thetas)


def isentropic_keys(model, cycle, hour):
    return {key(model, cycle, hour, product, "hkor") for product in isentropic_products(model, cycle)}


def top_level(cycle):
    """Pressure (hPa) of the top chart, and of the top wind that is verified (12-26, user)."""
    return 300 if int(cycle[4:6]) in (11, 12, 1, 2, 3, 4) else 200


def products(cycle):
    upper = f"gph{top_level(cycle)}"
    return (upper, "gph500", "gph700", "ept850", "ept925", "wnd850", "wnd925")


def winter(model, cycle):
    return (model != "aigfs" or cycle >= AIGFS_WINTER_CUTOVER) and int(cycle[4:6]) in (10, 11, 12, 1, 2, 3, 4)


# The vertical composites (acptot1/acrain1) hold the same three panels as the horizontal ones. From this
# cycle only the horizontal image is made; the viewer stacks its panels for model comparison
# (SSalKim/CDS chart-utils.js "#stack3"). Saves about 1,800 R2 writes a day.
VERTICAL_COMPOSITE_END_CUTOVER = "2026122212"


def winter_suffixes(cycle):
    """Name endings of the winter composites to make: "" horizontal, "1" vertical."""
    return ("",) if cycle >= VERTICAL_COMPOSITE_END_CUTOVER else ("", "1")


def precipitation_products(model, cycle, hour):
    """Korea precipitation products of a lead, without surfce. Outside winter the ...1 names are aliases."""
    names = ("acptot", "acrain") if supports_acrain(cycle, hour) else ("acptot",)
    suffixes = winter_suffixes(cycle) if winter(model, cycle) else ("", "1")
    return tuple(name + suffix for name in names for suffix in suffixes)


def supports_acrain(cycle, hour):
    return hour > 0 or cycle >= ZERO_ACRAIN_CUTOVER


def key(model, cycle, hour, product, domain):
    value = f"{model}/{cycle}/{hour:03}/{product}/{domain}"
    if not KEY_PATTERN.fullmatch(value) or hour not in hours(model, cycle):
        raise ValueError("Invalid chart identity")
    if isentropic(product):
        if domain != "hkor" or product not in isentropic_products(model, cycle):
            raise ValueError("Isentropic charts are ECMWF 00/12Z Korea maps of the season's surfaces")
    elif product not in set(products(cycle)) | set(surface_products(cycle)) | {"surfce", "acptot", "acptot1", "acrain", "acrain1"}:
        raise ValueError("Product is outside the active product catalog")
    if model=="ukmo" and not ukmo_full_catalog(cycle,hour) and (domain!="hkor" or product not in {"acptot","acptot1","acrain","acrain1"}):
        raise ValueError("UKMO only replaces Korea winter precipitation")
    if not supports_cycle(model, cycle):
        raise ValueError("Invalid model cycle")
    return value


def expected_keys(model, cycle, hour):
    if model=="ukmo" and not ukmo_full_catalog(cycle,hour):
        return {key(model,cycle,hour,product,"hkor") for product in precipitation_products(model,cycle,hour)}
    domains = ("hkor",) if korea_only(model, cycle, hour) else ("asia", "hkor")
    keys = {key(model, cycle, hour, product, domain)
            for product in products(cycle) for domain in domains}
    if "asia" in domains:
        keys.add(key(model, cycle, hour, "surfce", "asia"))
    # Korea's rain-only aliases share one physical file.
    for product in ("surfce", *precipitation_products(model, cycle, hour)):
        keys.add(key(model, cycle, hour, product, "hkor"))
    keys |= {key(model, cycle, hour, product, domain)
             for product in surface_products(cycle) for domain in domains}
    return keys | isentropic_keys(model, cycle, hour)


def row_key(row):
    return key(row["model"], row["cycle"], int(row["hour"]), row["product"], row["domain"])


def unique_bytes(rows):
    files = {}
    for row in rows:
        file_id = str(row["file_id"])
        size = int(row["size"])
        if size < 1 or file_id in files and files[file_id] != size:
            raise ValueError("Inconsistent Drive image size")
        files[file_id] = size
    return sum(files.values())


def retain(rows, max_bytes=MAX_IMAGE_BYTES, *, account_budgets=None,now=None):
    """Evict whole old cycles, deduplicating aliases and preserving latest per model."""
    by_key = {row_key(row): dict(row) for row in rows}
    cycles = {model: sorted({row["cycle"] for row in by_key.values() if row["model"] == model}, reverse=True)
              for model in RETENTION}
    selected = {(model, cycle) for model, values in cycles.items() for cycle in values[:RETENTION[model]] if retention_current(model,cycle,now)}

    def selected_rows():
        return [row for row in by_key.values() if (row["model"], row["cycle"]) in selected]

    def over_budget():
        current = selected_rows()
        if account_budgets is None:
            return {None} if unique_bytes(current) > max_bytes else set()
        if any(row.get("storage_account", "primary") not in account_budgets for row in current):
            raise ValueError("Unknown image storage account")
        return {account for account, budget in account_budgets.items()
                if unique_bytes(row for row in current if row.get("storage_account", "primary") == account) > budget}

    while exceeded := over_budget():
        affected = {(row["model"], row["cycle"]) for row in selected_rows()
                    if None in exceeded or row.get("storage_account", "primary") in exceeded}
        removable = [(cycle, model) for model, cycle in selected
                     if (model, cycle) in affected and cycle != cycles[model][0]]
        if not removable:
            raise ValueError("Latest cycles alone exceed the image budget; cleanup refused")
        cycle, model = min(removable)
        selected.remove((model, cycle))
    kept = sorted(selected_rows(), key=lambda row: row_key(row))
    retained_ids = {row["file_id"] for row in kept}
    delete_ids = sorted({row["file_id"] for row in by_key.values()} - retained_ids)
    return kept, delete_ids


def public_manifest(rows,*,now=None):
    rows = [row for row in rows if retention_current(row["model"],row["cycle"],now) and kma_public(row)]
    public = [{k: row[k] for k in ("model", "cycle", "hour", "product", "domain", "url", "size", "sha256", "file_id")}
              for row in rows]
    for source, target in zip(rows, public):
        target["render_version"] = source.get("render_version", 0)
        if source["model"] in KMA_GATED_MODELS:
            for name in ("kma_confirmed_at","kma_reference_hour"):
                if name in source: target[name]=source[name]
        for name in ("r2","pack"):
            if source.get(name): target[name]=source[name]
    return {"schema_version": 1, "pipeline_version": PIPELINE_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "models": {model: {"title": TITLES[model], "published": any(r["model"] == model for r in public),
                                "retention_cycles": RETENTION[model]}
                       for model in RETENTION}, "charts": public}
