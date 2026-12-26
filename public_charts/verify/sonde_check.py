"""Which soundings are scored, and the check of their values against the short forecasts (12-26, user).

Only the nine stations with two ascents a day count: the mobile ones come on some days only, so the days would not
be scored at the same places. (Station 191 also reported 500 hPa some 20-30 gpm too high in nine ascents of ten.)

The check: the median of all models' +12 h and +24 h forecasts for the time of the ascent, whatever run is being
scored, so a forecast that fails days ahead never removes an observation. The limits are about five times the usual
difference (30 days of 2026-11/12: 1 K, 8 gpm, 3 m/s). They catch ascents such as Baengnyeongdo's (102) of
2026-11-18..29, 8-16 K too warm at 850 hPa and 60-170 gpm too high at 500 hPa. Temperature, humidity and height of
an ascent come from the same sensors and the height is summed from below, so they are dropped together; the wind
comes from the position and is judged level by level.
"""
import math

import numpy as np

STATIONS = frozenset((102, 104, 135, 138, 155, 169, 186, 230, 269))   # number modulo 1000, as ``obs`` keeps them
STATION_IDS = {stn: f"47{stn}" for stn in sorted(STATIONS)}   # as the page names them (WMO number)
REVISION = 1
LEADS = (12, 24)
MIN_FORECASTS = 5
MASS = (("850", "t", "t850", 6.0), ("700", "t", "t700", 6.0), ("500", "z", "z500", 40.0))   # K, K, gpm
WIND = (("850", "u850", "v850", 15.0), ("300", "u_top", "v_top", 25.0), ("200", "u_top", "v_top", 25.0))   # m/s


def faults(levels, forecasts, top):
    """What is wrong with one ascent: "mass" and pressures of bad winds. ``forecasts``: [(UpperPack, lead)];
    ``top``: pressure of the packs' top wind."""
    def expected(level, name):
        lat, lon = level.get("lat"), level.get("lon")
        if lat is None or lon is None:
            return None
        values = [value for pack, lead in forecasts if (value := pack.at(name, lead, lat, lon)) is not None]
        return float(np.median(values)) if len(values) >= MIN_FORECASTS else None
    found = []
    for pressure, name, field, limit in MASS:
        level = levels.get(pressure) or {}
        middle = expected(level, field) if level.get(name) is not None else None
        if middle is not None and abs(level[name] - middle) > limit:
            found.append("mass")
            break
    for pressure, east, north, limit in WIND:
        level = levels.get(pressure) or {}
        if (east == "u_top" and int(pressure) != top) or level.get("u") is None or level.get("v") is None:
            continue
        u, v = expected(level, east), expected(level, north)
        if None not in (u, v) and math.hypot(level["u"] - u, level["v"] - v) > limit:
            found.append(pressure)
    return found


def cleaned(levels, found):
    """``levels`` without the values ``faults`` found wrong."""
    drop = lambda pressure: {*(("t", "td", "z") if "mass" in found else ()), *(("u", "v") if pressure in found else ())}
    return {pressure: {name: value for name, value in level.items() if name not in drop(pressure)} for pressure, level in levels.items()}
