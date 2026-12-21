"""Station forecasts of one init date, kept for good (12-22, user: which model has fitted this station).

The meteogram's station packs are the verification forecasts, but they are deleted after 14 days and
the daily scores keep only sums over every station. This file keeps what those sums lose: each model's
value at every ASOS station and 6-hourly lead of the 00/12 UTC cycles. The observations are permanent
already (``verify/obs/asos``, ``verify/obs/tastat``), so any station score can be computed from the two
later, for any period and with any rule.

Values are the ones the weekly guidance shows (same grid point, no elevation correction): ``terrain``
is the model terrain there. ``precip6`` is the amount of the 6 h ending at the lead. ``tmn``/``tmx`` are
the guidance's morning minimum (03:01-09:00 KST) and daytime maximum (09:01-18:00 KST), one per KST
day from the init time's own KST day; they need every hourly lead and the models' own max/min
windows, which this file does not hold.
"""
from datetime import timedelta
import math

from . import scores

FORMAT = 1
KST = timedelta(hours=9)
LEADS = tuple(range(0, 361, 6))  # to the guidance's last lead; the scores stop at 240 h
# Stored as integers of these units; null is missing.
SCALES = {"t2m": 0.01, "td2m": 0.01, "u10": 0.01, "v10": 0.01, "mslp": 0.1, "precip6": 0.01, "tmn": 0.01, "tmx": 0.01}
SERIES = ("t2m", "td2m", "u10", "v10", "mslp")
PERIODS = {"tmn": (3, 9), "tmx": (9, 18)}  # KST hours, start excluded


def _get(values, k):
    return values[k] if values is not None and k < len(values) else None


def _round(value):
    return math.floor(value * 100 + 0.5) / 100  # as the viewer's Math.round


def extreme_windows(leads, starts, series):
    """[(start, end, low, high)] of the model's own max/min windows, widened to the temperatures at
    their two ends; windows inside a longer one are left out (viewer ``extremeWindows``)."""
    at = {lead: k for k, lead in enumerate(leads)}
    items = []
    for k, lead in enumerate(leads):
        start, high, low = _get(starts, k), _get(series.get("tmax"), k), _get(series.get("tmin"), k)
        if None in (start, high, low):
            continue
        ends = [_get(series["t2m"], i) for i in (k, at.get(start)) if i is not None]
        ends = [value for value in ends if value is not None]
        items.append((start, lead, _round(min([low, *ends])), _round(max([high, *ends]))))
    return [item for item in items
            if not any(other[0] <= item[0] and other[1] >= item[1] and other[1] - other[0] > item[1] - item[0]
                       for other in items)]


def period_extremes(cycle, leads, starts, series):
    """[(morning minimum, daytime maximum)] per KST day from the init time's own (viewer ``periodExtremes``):
    the lowest/highest of the values at the leads inside the period and of the windows wholly inside it.
    None where the forecast does not cover the whole period."""
    init = scores.parse_cycle(cycle) + KST
    offset = init.hour  # hours from 00 KST of the first day to the init time
    known = [lead for k, lead in enumerate(leads) if _get(series.get("t2m"), k) is not None]
    if not known:
        return []
    windows = extreme_windows(leads, starts, series)
    days = []
    while len(days) * 24 - offset <= known[-1]:
        first = len(days) * 24 - offset
        pair = []
        for name, (low, high) in PERIODS.items():
            begin, end = first + low, first + high
            if begin < 0 or end > known[-1]:
                pair.append(None)
                continue
            values = [value for k, lead in enumerate(leads)
                      if begin < lead <= end and (value := _get(series["t2m"], k)) is not None]
            values += [item[2 if name == "tmn" else 3] for item in windows if item[0] >= begin and item[1] <= end]
            pair.append((min if name == "tmn" else max)(values) if values else None)
        days.append(tuple(pair))
    return days


def _pack(name, values):
    scale = SCALES[name]
    result = [None if value is None else round(value / scale) for value in values]
    while result and result[-1] is None:
        result.pop()
    return result


def model_record(cycle, pack, station_ids):
    leads = pack["leads"]
    at = {lead: k for k, lead in enumerate(leads)}
    record = {"terrain": [], **{name: [] for name in SCALES}}
    for station_id in station_ids:
        series = (pack.get("stations") or {}).get(station_id) or {}
        record["terrain"].append((series.get("grid") or {}).get("terrain_m"))
        for name in SERIES:
            record[name].append(_pack(name, [_get(series.get(name), at[lead]) if lead in at else None for lead in LEADS]))
        record["precip6"].append(_pack("precip6", [scores._window_sum(series, leads, lead, 6) if lead else None
                                                   for lead in LEADS]))
        days = period_extremes(cycle, leads, pack.get("extreme_start"), series) if series else []
        for position, name in enumerate(PERIODS):
            record[name].append(_pack(name, [day[position] for day in days]))
    return record


def build(day, packs, stations):
    """``packs``: {(model, cycle): station pack} of one init date; ``stations``: {id: station}."""
    ids = list(stations)
    cycles = {}
    for (model, cycle), pack in sorted(packs.items()):
        cycles.setdefault(cycle[8:], {})[model] = model_record(cycle, pack, ids)
    return {"format": FORMAT, "date": day, "leads": list(LEADS), "scales": SCALES, "stations": ids,
            "elevation": [stations[station_id].get("elevation_m") for station_id in ids], "cycles": cycles}


def values(record, hour, model, name, station):
    """One station's values of ``name`` in physical units (``station``: position in ``stations``)."""
    scale = SCALES[name]
    return [None if value is None else round(value * scale, 2) for value in record["cycles"][hour][model][name][station]]
