"""Score sums for one init date (00/12 UTC cycles) from station packs, upper packs and obs.

Rules (plan 12-17, user decisions 12-17/12-18; items marked * were proposed and are used as recommended):
- Surface uses the meteogram station pack value: the KMA grid-point rule (``grid.select_point``), not
  bilinear, so the verified value is the one the meteogram shows.
- 2 m temperature gets the WMO standard lapse-rate correction, (model terrain - station elevation)
  x 0.0065 K/m; ``t2m_raw`` keeps the uncorrected error. Dewpoint, MSLP, wind, precipitation: none.
- * Stations whose model terrain differs from the station by more than ``MAX_DZ_M`` are left
  out of that model's surface scores. 600 m (12-22): with 300 m, one coarse model took 8 of 97 stations
  (the east coast and Jeju) out of the common sample; the largest difference of any model is 524 m.
- * 00/12 UTC cycles only, 6-hourly (surface) and 12-hourly (upper air) leads to each model's
  last lead (at most 240 h); ranking pools Day 1-7 (6-168 h).
- Upper air: the model is bilinearly interpolated at the sonde's reported position at each level. 700 hPa moisture
  is the specific humidity (12-26, user; before, the dewpoint depression, whose error is largest in dry air).
- Gross check: an observation more than 15 K (temperature) away from the median of all models is dropped
  for every model.

Sums per (cycle hour, model, variable, lead): [n, sum e, sum e^2, sum |e|]. Winds are verified as vectors (12-26, user:
one wind per level instead of speed and vector): e^2 and |e| are of the vector difference, the sum of e is that of the
speed error, so RMSE says how wrong the wind is and BIAS whether it is too strong or too weak.
Precipitation contingency per threshold: [hits, false alarms, misses, correct negatives].

Models are compared on the same cases only (12-22, user): a case (cycle, lead, station, variable)
counts for the page when every model that forecasts that far (``MAX_LEAD``) has it. Until then the lead
curves mixed samples: CMC held one cycle more (12-17 12 UTC), and the 300 m limit took other stations
out of each model, so AIGFS was never scored at four hard coastal and mountain stations. ``sums`` keeps
every case of every model; ``paired_sums`` and ``paired_contingency`` hold the common ones.

A guest (``GUESTS``, 12-22: WeatherNext 3) has only some of the days and variables, so it never decides what
the others are compared on: their sums are the same with and without it. ``guests`` in the daily record holds,
per guest, the common cases that it has too, for every model, so the page can compare all of them on those.

Single stations (12-26, user: rankings per station): ``Sums.stations`` holds the same common cases of each station of
the page's list, so a station's scores follow every rule above and the stations add up to the total.
"""
from datetime import datetime, timedelta, timezone
import math
import statistics

from .. import policy
from . import openmeteo, sonde_check

LAPSE_RATE = 0.0065
MAX_DZ_M = 600.0
GROSS_T_K = 15.0
# Last verified lead of each model (240 h at most, user 12-18).
MODEL_MAX_LEAD = {"ecmwf": 240, "aifs": 240, "gfs": 240, "aigfs": 240, "cmc": 240, "icon": 180, "ukmo": 168, "kim": 240}
MAX_LEAD = 240
GUESTS = (openmeteo.MODEL,)
SURFACE_LEADS = tuple(range(6, MAX_LEAD + 1, 6))
UPPER_LEADS = tuple(range(12, MAX_LEAD + 1, 12))
THRESHOLDS = (0.1, 1.0, 5.0, 10.0)
STATION_THRESHOLDS = (1.0,)  # the one the page shows
CYCLES = ("00", "12")
SURFACE_VARS = ("t2m", "t2m_raw", "td2m", "wind10", "mslp", "precip6")
UPPER_VARS = ("z500", "q700", "t850", "wind850", "wind_top")
TREND_VAR, TREND_LEADS = "z500", ("72", "120", "168")  # the page's month-by-month chart (12-26, user)
VARIABLES = {
    "t2m": {"name": "2m 기온(고도 보정)", "unit": "°C", "group": "surface"},
    "t2m_raw": {"name": "2m 기온(보정 전)", "unit": "°C", "group": "surface"},
    "td2m": {"name": "2m 이슬점", "unit": "°C", "group": "surface"},
    "mslp": {"name": "해면기압", "unit": "hPa", "group": "surface"},
    "wind10": {"name": "10m 바람", "unit": "m/s", "group": "surface", "vector": True},
    "precip6": {"name": "6시간 누적강수량", "unit": "mm", "group": "surface", "precip": 6},
    "t850": {"name": "850hPa 기온", "unit": "°C", "group": "upper"},
    "z500": {"name": "500hPa 고도", "unit": "gpm", "group": "upper"},
    "q700": {"name": "700hPa 비습", "unit": "g/kg", "group": "upper"},
    "wind850": {"name": "850hPa 바람", "unit": "m/s", "group": "upper", "vector": True},
    "wind_top": {"name": "200/300hPa 바람", "unit": "m/s", "group": "upper", "vector": True},
}


def parse_cycle(cycle):
    return datetime.strptime(cycle, "%Y%m%d%H").replace(tzinfo=timezone.utc)


def expected_models(lead, models=tuple(MODEL_MAX_LEAD)):
    """The models a common case at ``lead`` needs: those that forecast that far."""
    return frozenset(model for model in models if lead <= MODEL_MAX_LEAD.get(model, MAX_LEAD))


class Sums:
    """Sums of every case, in ``paired`` of the cases all ``models`` share (None: no pairing), and in
    ``guests`` of those that a guest has too. ``stations`` (surface) and ``sondes`` (upper air): {station id: Sums} with
    only ``paired`` and ``guests``."""

    def __init__(self, models=tuple(MODEL_MAX_LEAD), stations=(), thresholds=THRESHOLDS, sondes=()):
        self.sums, self.table = {}, {}
        self.models, self.thresholds = models, thresholds
        self.paired = None if models is None else Sums(None, thresholds=thresholds)
        self.guests = {} if models is None else {guest: Sums(None, thresholds=thresholds) for guest in GUESTS}
        self.stations = {station: Sums(models, thresholds=STATION_THRESHOLDS) for station in stations}
        self.sondes = {station: Sums(models) for station in sondes}

    def case(self, hour, var, lead, errors, pairs=None, own=None):
        """One station (``own``: its own Sums or None) and time: ``errors`` {model: error} (winds: (speed error, |dV|)), for precipitation also ``pairs`` {model:
        (forecast, observed)}."""
        regular = [model for model in errors if model not in GUESTS]
        targets = [(self, errors)]
        if self.paired is not None and regular and expected_models(lead, self.models) <= errors.keys():
            for common in (self, own):
                if common is not None:
                    targets.append((common.paired, regular))
                    targets += [(common.guests[guest], [*regular, guest]) for guest in GUESTS if guest in errors]
        for target, models in targets:
            for model in models:
                target.add(hour, model, var, lead, errors[model])
                if pairs:
                    target.contingency(hour, model, var, lead, *pairs[model])

    def add(self, hour, model, var, lead, error):
        cell = self.sums.setdefault(hour, {}).setdefault(model, {}).setdefault(var, {}).setdefault(str(lead), [0, 0.0, 0.0, 0.0])
        signed, size = error if isinstance(error, tuple) else (error, abs(error))
        cell[0] += 1
        cell[1] += signed
        cell[2] += size * size
        cell[3] += size

    def contingency(self, hour, model, var, lead, forecast, observed):
        for threshold in self.thresholds:
            key = f"{var}_{threshold:g}"
            cell = self.table.setdefault(hour, {}).setdefault(model, {}).setdefault(key, {}).setdefault(str(lead), [0, 0, 0, 0])
            f, o = forecast >= threshold, observed >= threshold
            cell[0 if f and o else 1 if f else 2 if o else 3] += 1

    def rounded(self):
        def walk(node):
            if isinstance(node, dict):
                return {key: walk(value) for key, value in node.items()}
            return [node[0]] + [round(value, 4) for value in node[1:]]
        return walk(self.sums)


def humidity(dewpoint_c, pressure_hpa):
    """Specific humidity (g/kg), Bolton: the same constants as ``upper.dewpoint_c``, which made the packs' dewpoint."""
    vapour = 6.112 * math.exp(17.67 * dewpoint_c / (dewpoint_c + 243.5))
    return 622.0 * vapour / (pressure_hpa - 0.378 * vapour)


def _median(values):
    values = [value for value in values if value is not None]
    return statistics.median(values) if values else None


def wind_error(u, v, u_obs, v_obs):
    """(speed error, size of the vector difference), or None if a component is missing."""
    if None in (u, v, u_obs, v_obs):
        return None
    return math.hypot(u, v) - math.hypot(u_obs, v_obs), math.hypot(u - u_obs, v - v_obs)


def _obs_uv(row):
    if row.get("ws") is None or row.get("wd") is None:
        return None, None
    rad = math.radians(row["wd"])
    return -row["ws"] * math.sin(rad), -row["ws"] * math.cos(rad)


def _value(series, name, k):
    values = series.get(name)
    return None if values is None or k is None or k >= len(values) else values[k]


def _window_sum(series, lead_list, lead, hours):
    """Forecast amount in (lead - hours, lead] from interval amounts, or None if a piece is missing."""
    total, covered = 0.0, 0
    for k, end in enumerate(lead_list):
        if lead - hours < end <= lead:
            value = _value(series, "precip", k)
            if value is None:
                return None
            total += value
            previous = lead_list[k - 1] if k else 0
            covered += end - previous
    return total if covered == hours else None


def _obs_window(asos, stn, valid, hours):
    total = 0.0
    for back in range(hours):
        row = asos.get((valid - timedelta(hours=back), stn))
        if row is None or row.get("rn") is None:
            return None
        total += row["rn"]
    return total


def surface_scores(sums, packs, stations, asos, *, max_dz=MAX_DZ_M, now=None):
    """``packs``: {(model, cycle): station pack}; ``stations``: {id: station}; ``asos``: obs lookup.
    A guest's value is used only ``openmeteo.PUBLIC_AFTER`` its valid time (``now``: the time of this run)."""
    for hour in CYCLES:
        cycles = {model: cycle for (model, cycle) in packs if cycle[8:] == hour}
        for lead in SURFACE_LEADS:
            for station_id, station in stations.items():
                stn = station["stn"]
                forecasts = {}
                for (model, cycle), pack in packs.items():
                    if cycle[8:] != hour:
                        continue
                    series = (pack.get("stations") or {}).get(station_id)
                    if series is None or lead not in pack["leads"]:
                        continue
                    if model in GUESTS and now is not None and (
                            parse_cycle(cycle) + timedelta(hours=lead) > now - openmeteo.PUBLIC_AFTER):
                        continue
                    k = pack["leads"].index(lead)
                    terrain = (series.get("grid") or {}).get("terrain_m")
                    elevation = station.get("elevation_m")
                    dz = None if terrain is None or elevation is None else terrain - elevation
                    if dz is not None and abs(dz) > max_dz:
                        continue
                    forecasts[model] = (cycle, pack, series, k, dz)
                if not forecasts:
                    continue
                valid = parse_cycle(next(iter(forecasts.values()))[0]) + timedelta(hours=lead)
                row = asos.get((valid, stn))
                if row is None:
                    continue
                t_obs = row.get("ta")
                if t_obs is not None:
                    middle = _median([_value(f[2], "t2m", f[3]) for model, f in forecasts.items() if model not in GUESTS])
                    if middle is not None and abs(middle - t_obs) > GROSS_T_K:
                        t_obs = None
                uo, vo = _obs_uv(row)
                errors, pairs = {}, {}
                def note(model, var, error):
                    errors.setdefault(var, {})[model] = error
                for model, (cycle, pack, series, k, dz) in forecasts.items():
                    t = _value(series, "t2m", k)
                    if t is not None and t_obs is not None:
                        note(model, "t2m_raw", t - t_obs)
                        if dz is not None:
                            note(model, "t2m", t + LAPSE_RATE * dz - t_obs)
                        elif model in GUESTS:
                            note(model, "t2m", t - t_obs)  # no grid elevation: compared as it is, and the page says so
                    td = _value(series, "td2m", k)
                    if td is not None and row.get("td") is not None and t_obs is not None:
                        note(model, "td2m", td - row["td"])
                    mslp = _value(series, "mslp", k)
                    if mslp is not None and row.get("ps") is not None:
                        note(model, "mslp", mslp - row["ps"])
                    u, v = _value(series, "u10", k), _value(series, "v10", k)
                    wind = wind_error(u, v, uo, vo)
                    if wind is not None:
                        note(model, "wind10", wind)
                    forecast = _window_sum(series, pack["leads"], lead, 6)
                    observed = _obs_window(asos, stn, valid, 6)
                    if forecast is not None and observed is not None:
                        note(model, "precip6", forecast - observed)
                        pairs.setdefault("precip6", {})[model] = forecast, observed
                for var, by_model in errors.items():
                    sums.case(hour, var, lead, by_model, pairs.get(var), sums.stations.get(station_id))


def upper_scores(sums, packs, sondes, positions, now=None):
    """``packs``: {(model, cycle): UpperPack}; ``sondes``: {(valid, stn): {level: obs}};
    ``positions``: {stn: (lat, lon)} launch sites for levels without a reported position. ``now`` as in
    ``surface_scores``."""
    cases = {}
    def note(model, var, error):
        cases.setdefault((hour, var, lead, stn), {})[model] = error
    for (model, cycle), pack in packs.items():
        hour = cycle[8:]
        start = parse_cycle(cycle)
        top = policy.top_level(cycle)
        for lead in UPPER_LEADS:
            if lead not in pack.leads:
                continue
            valid = start + timedelta(hours=lead)
            if model in GUESTS and now is not None and now < valid + openmeteo.PUBLIC_AFTER:
                continue
            for (when, stn), levels in sondes.items():
                if when != valid:
                    continue
                home = positions.get(stn)
                def at(level, name):
                    obs = levels.get(str(level)) or {}
                    lat, lon = obs.get("lat"), obs.get("lon")
                    if lat is None or lon is None:
                        if home is None:
                            return None
                        lat, lon = home
                    return pack.at(name, lead, lat, lon)
                obs850, obs700, obs500 = (levels.get(str(p)) or {} for p in (850, 700, 500))
                t850 = at(850, "t850")
                if t850 is not None and obs850.get("t") is not None:
                    note(model, "t850", t850 - obs850["t"])
                z500 = at(500, "z500")
                if z500 is not None and obs500.get("z") is not None:
                    note(model, "z500", z500 - obs500["z"])
                t700, td700 = at(700, "t700"), at(700, "td700")
                if None not in (t700, td700, obs700.get("td")):
                    note(model, "q700", humidity(min(td700, t700), 700.0) - humidity(obs700["td"], 700.0))
                for var, level, u, v in (("wind850", 850, "u850", "v850"), ("wind_top", top, "u_top", "v_top")):
                    found = levels.get(str(level)) or {}
                    wind = wind_error(at(level, u), at(level, v), found.get("u"), found.get("v"))
                    if wind is not None:
                        note(model, var, wind)
    for (hour, var, lead, stn), errors in cases.items():
        sums.case(hour, var, lead, errors, own=sums.sondes.get(sonde_check.STATION_IDS.get(stn)))


def daily_record(day, sums, models, *, generated_at):
    record = {"format": 1, "date": day, "generated_at": generated_at, "models": list(models),
              "sums": sums.rounded(), "contingency": sums.table,
              "paired_sums": sums.paired.rounded(), "paired_contingency": sums.paired.table}
    guests = {guest: {"date": day, "paired_sums": found.rounded(), "paired_contingency": found.table}
              for guest, found in sums.guests.items() if found.sums}
    return {**record, "guests": guests} if guests else record


def with_group(record, other, group):
    """``record`` with the scores of ``group`` taken from ``other``, a record of the same day, instead of its own."""
    def joined(own, found):
        result = {hour: {model: {name: value for name, value in cells.items()
                                 if (VARIABLES.get(name) or {"group": "surface"})["group"] != group}
                         for model, cells in models.items()} for hour, models in (own or {}).items()}
        for hour, models in (found or {}).items():
            for model, cells in models.items():
                for name, value in cells.items():
                    if (VARIABLES.get(name) or {"group": "surface"})["group"] == group:   # precip6_0.1 is a table's name
                        result.setdefault(hour, {}).setdefault(model, {})[name] = value
        return result
    parts = ("sums", "contingency", "paired_sums", "paired_contingency")
    result = {**record, "models": sorted({*record["models"], *other.get("models", [])}),
              **{part: joined(record.get(part), other.get(part)) for part in parts}}
    guests = {name: {**((record.get("guests") or {}).get(name) or {"date": record["date"]}), **{part: joined(*(((source.get("guests") or {}).get(name) or {}).get(part)
                                                              for source in (record, other))) for part in parts[2:]}}
              for name in sorted({*(record.get("guests") or {}), *(other.get("guests") or {})})}
    return {**result, "guests": guests} if guests else result


# --- summary ---------------------------------------------------------------------------------
RANK_LEADS = (6, 168)  # Day 1-7: every model reaches +168 h
MIN_STATION_SHARE = 0.8  # of the cases a single station needs to be ranked on a day


def pool(record, var, leads=RANK_LEADS, cycles=None, table=False):
    """{model: pooled [n, se, se2, sae] (or contingency)} of the common cases over leads in [low, high]
    and ``cycles``."""
    low, high = leads
    source = record.get("paired_contingency" if table else "paired_sums") or {}
    result = {}
    for hour, models in source.items():
        if cycles is not None and hour not in cycles:
            continue
        for model, variables in models.items():
            cells = variables.get(var) or {}
            for lead, cell in cells.items():
                if low <= int(lead) <= high:
                    total = result.setdefault(model, [0] * len(cell))
                    for position, value in enumerate(cell):
                        total[position] += value
    return {model: [round(value, 4) if isinstance(value, float) else value for value in cell]
            for model, cell in result.items()}


def rank_leads(var):
    """The Day 1-7 leads of ``var`` (upper air: 12-hourly)."""
    leads = UPPER_LEADS if VARIABLES[var]["group"] == "upper" else SURFACE_LEADS
    return [lead for lead in leads if lead <= RANK_LEADS[1]]


def complete_cycles(record, model, var):
    """Cycles in which ``model`` has every Day 1-7 lead of ``var`` but the record's ``lacking`` ones."""
    wanted = {str(lead) for lead in rank_leads(var) if lead not in (record.get("lacking") or {}).get(var, ())}
    sums = record.get("paired_sums") or {}
    return [hour for hour in CYCLES if wanted <= set(((sums.get(hour) or {}).get(model) or {}).get(var, {}))]


def summarize_day(record, models_by_group, whole=None):
    """Day 1-7 pooled sums per variable over the cycles every ranked model completed; ``ranked``
    lists the variables whose every model has those cycles (otherwise the day is not ranked).

    ``whole``: the record of all stations when ``record`` is one station's. The cycles are then the ones ranked
    there, and the station is ranked with ``MIN_STATION_SHARE`` of their cases: one missing observation must not
    cost it the day, and every model has the same cases anyway."""
    out = {"date": record["date"], "sums": {}, "contingency": {}, "ranked": []}
    for var, info in VARIABLES.items():
        models = models_by_group[info["group"]]
        common = None
        for model in models:
            done = set(complete_cycles(whole or record, model, var))
            common = done if common is None else common & done
        cycles = sorted(common or [])
        pooled = pool(record, var, cycles=cycles or None)
        if pooled:
            out["sums"][var] = pooled
        if cycles and all(model in pooled for model in models) and (
                whole is None or pooled[models[0]][0] >= MIN_STATION_SHARE * len(cycles) * len(rank_leads(var))):
            out["ranked"].append(var)
        if info.get("precip"):
            for threshold in THRESHOLDS:
                key = f"{var}_{threshold:g}"
                table = pool(record, key, cycles=cycles or None, table=True)
                if table:
                    out["contingency"][key] = table
    return out


def lead_sums(records, *, table=False):
    """{var: {model: {lead: sums}}} of the common cases over several daily records (both cycles)."""
    result = {}
    for record in records:
        source = record.get("paired_contingency" if table else "paired_sums") or {}
        for models in source.values():
            for model, variables in models.items():
                for var, cells in variables.items():
                    for lead, cell in cells.items():
                        target = result.setdefault(var, {}).setdefault(model, {}).setdefault(lead, [0] * len(cell))
                        for position, value in enumerate(cell):
                            target[position] += value
    for models in result.values():
        for leads in models.values():
            for lead, cell in leads.items():
                leads[lead] = [round(value, 4) if isinstance(value, float) else value for value in cell]
    return result


def month_sums(records):
    """{month of the init date: {model: {lead: sums}}} of ``TREND_VAR``: how the models change over the years."""
    months = {}
    for record in records:
        months.setdefault(record["date"][:6], []).append(record)
    result = {}
    for month, found in months.items():
        sums = lead_sums(found).get(TREND_VAR)
        if sums:
            result[month] = {model: {lead: cells[lead] for lead in TREND_LEADS if lead in cells} for model, cells in sums.items()}
    return result


# --- single stations -------------------------------------------------------------------------
def _by_lead(source):
    """A record's {hour: {model: {var: {lead: sums}}}} with both cycles added, in the same nesting (for ``lead_sums``)."""
    out = {}
    for var, models in lead_sums([{"paired_sums": source}]).items():
        for model, leads in models.items():
            out.setdefault(model, {})[var] = leads
    return {"all": out} if out else {}


def station_parts(record, stations, models, group="surface"):
    """({station: rank part}, {station: lead part}) of one init date. ``record``: the daily record of all stations,
    ``stations``: {station: Sums} of a ``group`` of variables, ``models``: its models. A rank part is a ``summarize_day`` of the station, a lead part a record that
    ``lead_sums`` reads; both hold the guests' own ones in ``guests``."""
    ranks, leads = {}, {}
    for station, own in stations.items():
        if not own.paired.sums:
            continue
        single = daily_record(record["date"], own, models, generated_at=None)
        def rank(part, whole, names):
            found = summarize_day(part, {"surface": [], "upper": [], group: names}, whole)
            return {name: found[name] for name in ("sums", "contingency", "ranked")}
        def lead(part):
            return {name: _by_lead(part[name]) for name in ("paired_sums", "paired_contingency")}
        ranks[station], leads[station] = rank(single, record, models), lead(single)
        for guest, part in single.get("guests", {}).items():
            whole = record["guests"][guest]
            ranks[station].setdefault("guests", {})[guest] = rank(part, whole, [*models, guest])
            leads[station].setdefault("guests", {})[guest] = lead(part)
    return ranks, leads
