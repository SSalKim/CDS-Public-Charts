"""Which models have fitted each station lately, for the weekly guidance (12-22, user).

Built from the permanent station forecasts (``archive``) and observations over the last ``WINDOW_DAYS``
init dates. The forecast is the value the guidance draws at the same grid point. Its elevation box (off
by default) shifts the temperatures by (model terrain - station elevation) x 0.0065 K/m, so the two
temperature elements are scored both ways: ``t2m``/``extremes`` as the grid gives them and
``t2m_corrected``/``extremes_corrected`` with the shift (none where a height is unknown, as drawn).

- Only cases (init time, lead, element) every model of the group has are used, as in ``scores``.
- Leads are grouped as the guidance is read: Day 1-3, 4-7 and 8-10. A model that ends before a group
  does (UKMO 168 h, ICON 180 h) is not in it. An init date counts once its whole group is verified.
- A group is compared only from ``MIN_DAYS`` init dates on. On 12-18..20 the best and second model of a
  station differed by 0.13 degC (median) with a spread of 0.33 degC between cycles, which needs about 27
  cycles, or 14 days, to tell apart; the best model of the first three cycles was the best of the next
  three at 45 % of the stations.
- ``near`` marks the models that cannot be told from the best one: the difference is below the element's
  ``floor`` or inside the 95 % range of a delete-one-block jackknife. Neighbouring init dates verify
  against the same weather, so a block is ``BLOCK_DAYS`` init dates, not one case.
- With a ``guest`` (``scores.GUESTS``, 12-22, user) it is one more model of every group, so only init dates that
  it has count. That goes to a file of its own, which the guidance reads only where the guest is turned on; the
  file above is the same with and without it.
"""
from datetime import datetime, timedelta, timezone

import numpy as np

from . import archive, openmeteo, scores

FORMAT = 1
WINDOW_DAYS = 30
MIN_DAYS = 14
BLOCK_DAYS = 3
MIN_RAIN_PERIODS = 5
RAIN_MM = 1.0
GROUPS = (("d1_3", 6, 72), ("d4_7", 78, 168), ("d8_10", 174, 240))
MODELS = tuple(scores.MODEL_MAX_LEAD)
# score: mean absolute error, or for rain the share of hits among forecast or observed events (CSI).
ELEMENTS = {"t2m": {"name": "기온", "unit": "°C", "floor": 0.1},
            "extremes": {"name": "아침최저·낮최고", "unit": "°C", "floor": 0.1},
            "wind": {"name": "10 m 풍속", "unit": "m/s", "floor": 0.1},
            "rain": {"name": "강수(6시간 1 mm)", "unit": "", "floor": 0.03, "higher": True}}
CORRECTED = "_corrected"  # suffix of the elements scored with the elevation correction
SCORED = {**{name: name for name in ELEMENTS}, **{name + CORRECTED: name for name in ("t2m", "extremes")}}
# Student t, 97.5 %, by degrees of freedom.
T975 = (12.71, 4.30, 3.18, 2.78, 2.57, 2.45, 2.36, 2.31, 2.26, 2.23)


def group_models(high, guest=None):
    return [model for model in MODELS if scores.MODEL_MAX_LEAD[model] >= high] + ([guest] if guest else [])


def with_guest(record, guest, packs):
    """``record`` with the guest's station forecasts beside the others. ``packs``: {hour: station pack}."""
    cycles = {hour: {**models, guest: archive.model_record(record["date"] + hour, packs[hour], record["stations"])}
              if hour in packs else models for hour, models in record["cycles"].items()}
    return {**record, "cycles": cycles}


class Observations:
    """ASOS values of the stations at the 6-hourly times, and the daily minimum/maximum."""

    def __init__(self, stns):
        self.position = {str(stn): n for n, stn in enumerate(stns)}
        self.hours, self.days = {}, {}
        self.last = None

    def add_hours(self, record):
        start = datetime.strptime(record["date"], "%Y%m%d").replace(tzinfo=timezone.utc)
        columns = [record["columns"].index(name) for name in ("ta", "ws", "rn")]
        for hour, rows in record["hours"].items():
            values = np.full((3, len(self.position)), np.nan)
            for stn, n in self.position.items():
                row = rows.get(stn)
                if row is not None:
                    values[:, n] = [np.nan if row[c] is None else row[c] for c in columns]
            when = start + timedelta(hours=int(hour))
            self.hours[when] = values
            self.last = max(self.last or when, when)

    def add_day(self, record):
        columns = [record["columns"].index(name) for name in ("mrng_tmn", "dytm_tmx")]
        values = np.full((2, len(self.position)), np.nan)
        for stn, n in self.position.items():
            row = record["stations"].get(stn)
            if row is not None:
                values[:, n] = [np.nan if row[c] is None else row[c] for c in columns]
        self.days[record["date"]] = values

    def at(self, when, column):
        values = self.hours.get(when)
        return np.full(len(self.position), np.nan) if values is None else values[column]

    def rain(self, when):
        """The 6 h amount ending at ``when`` (NaN when an hour is missing)."""
        return np.sum([self.at(when - timedelta(hours=back), 2) for back in range(6)], axis=0)


def _array(record, hour, model, name, width):
    """[station, position] of one stored field in physical units."""
    result = np.full((len(record["stations"]), width), np.nan)
    entry = (record["cycles"].get(hour) or {}).get(model)
    if entry is not None:
        for row, values in zip(result, entry[name]):
            values = values[:width]
            row[:len(values)] = [np.nan if value is None else value for value in values]
    return result * archive.SCALES[name]


def _shift(record, hour, models, elevations):
    """[model, station] degC the elevation correction adds."""
    terrain = np.array([[np.nan if value is None else value for value in record["cycles"][hour][model]["terrain"]]
                        for model in models], dtype=float)
    return np.nan_to_num((terrain - elevations) * scores.LAPSE_RATE)


def day_sums(record, low, high, observed, elevations, guest=None):
    """{scored element: [model, station, sums]} of one init date, or None while it is not fully verified.

    Sums are [cases, sum |e|, sum e], for rain [hits, false alarms, misses, sum e]; ``rain_times`` holds
    the observed rain periods {station: {time}}."""
    models = group_models(high, guest)
    start = datetime.strptime(record["date"], "%Y%m%d").replace(tzinfo=timezone.utc)
    if any(model not in (record["cycles"].get(hour) or {}) for hour in scores.CYCLES for model in models):
        return None
    # A guest's values may be used only some time after their valid time.
    settled = start + timedelta(hours=12 + high) + (openmeteo.PUBLIC_AFTER if guest else timedelta(0))
    if observed.last is None or observed.last < settled:
        return None
    stations = len(record["stations"])
    result = {name: np.zeros((len(models), stations, 4 if name == "rain" else 3)) for name in SCORED}
    rain_times = [set() for _ in range(stations)]
    leads = record["leads"]

    def add(name, error):
        """``error``: [model, station]; only stations where every model has one."""
        common = np.isfinite(error).all(axis=0)
        error = np.where(common, error, 0.0)
        result[name] += np.stack([np.broadcast_to(common, error.shape), np.abs(error), error], axis=-1)

    for hour in scores.CYCLES:
        init = start + timedelta(hours=int(hour))
        shift = _shift(record, hour, models, elevations)
        field = {name: np.stack([_array(record, hour, model, name, len(leads)) for model in models])
                 for name in ("t2m", "u10", "v10", "precip6")}
        for k, lead in enumerate(leads):
            if not low <= lead <= high:
                continue
            valid = init + timedelta(hours=lead)
            error = field["t2m"][:, :, k] - observed.at(valid, 0)
            add("t2m", error)
            add("t2m" + CORRECTED, error + shift)
            add("wind", np.hypot(field["u10"][:, :, k], field["v10"][:, :, k]) - observed.at(valid, 1))
            forecast, amount = field["precip6"][:, :, k], observed.rain(valid)
            common = np.isfinite(forecast).all(axis=0) & np.isfinite(amount)
            wet, rained = common & (forecast >= RAIN_MM), common & (amount >= RAIN_MM)
            result["rain"] += np.stack([wet & rained, wet & ~rained, ~wet & rained,
                                        np.where(common, forecast - amount, 0.0)], axis=-1)
            for n in np.flatnonzero(rained):
                rain_times[n].add(valid)
        first = init + archive.KST
        for column, name in enumerate(archive.PERIODS):
            days = 12
            values = np.stack([_array(record, hour, model, name, days) for model in models])
            for day in range(days):
                end = day * 24 - first.hour + archive.PERIODS[name][1]
                if not low <= end <= high:
                    continue
                stats = observed.days.get((first + timedelta(days=day)).strftime("%Y%m%d"))
                if stats is None:
                    return None  # its daily statistics are not in yet
                error = values[:, :, day] - stats[column]
                add("extremes", error)
                add("extremes" + CORRECTED, error + shift)
    return {"sums": result, "rain_times": rain_times}


def score_of(name, sums):
    """[..., sums] -> score (NaN without cases)."""
    with np.errstate(invalid="ignore", divide="ignore"):
        if name == "rain":
            return sums[..., 0] / (sums[..., 0] + sums[..., 1] + sums[..., 2])
        return sums[..., 1] / sums[..., 0]


def near_best(name, blocks, total):
    """(score [model], near [model]) of one station. ``blocks``: [block, model, sums]."""
    info = ELEMENTS[name]
    score = score_of(name, total)
    if not np.isfinite(score).all():
        return score, None
    best = int(np.argmax(score) if info.get("higher") else np.argmin(score))
    gap = np.abs(score - score[best])
    without = score_of(name, total - blocks)  # [block, model]: leave one block out
    difference = without - without[:, best:best + 1]
    difference = difference[np.isfinite(difference).all(axis=1)]
    count = len(difference)
    if count < 2:
        return score, np.ones(len(score), dtype=bool)
    spread = np.sqrt((count - 1) / count * ((difference - difference.mean(axis=0)) ** 2).sum(axis=0))
    limit = T975[count - 2] if count - 2 < len(T975) else 2.0 + 2.5 / count
    return score, (gap < info["floor"]) | (gap <= limit * spread)


def ready_date(eligible, high):
    """KST date on which the ``MIN_DAYS``-th init date will be verified to ``high`` h, counting on one
    init date a day after the last eligible one."""
    if not eligible:
        return None
    last = datetime.strptime(eligible[-1], "%Y%m%d").replace(tzinfo=timezone.utc)
    final = last + timedelta(days=max(0, MIN_DAYS - len(eligible)), hours=12 + high)
    return (final + archive.KST + timedelta(hours=12)).strftime("%Y%m%d")  # the run after its obs


def build(records, observed, stations, *, generated_at, guest=None):
    """``records``: archive records of the window, oldest first; ``stations``: [{id, stn, elevation_m}] in the order
    of ``observed``. Stations the records do not hold are left out."""
    models_of = {name: group_models(high, guest) for name, _, high in GROUPS}
    elevations = np.array([np.nan if station.get("elevation_m") is None else station["elevation_m"]
                           for station in stations], dtype=float)
    out = {"format": FORMAT, "updated_at": generated_at, "window_days": WINDOW_DAYS, "min_days": MIN_DAYS,
           "min_rain_periods": MIN_RAIN_PERIODS, "rain_mm": RAIN_MM, "elements": ELEMENTS, "groups": {}, "stations": {}}
    for group, low, high in GROUPS:
        models, days, eligible = models_of[group], [], []
        for record in records:
            if all(model in (record["cycles"].get(hour) or {}) for hour in scores.CYCLES for model in models):
                eligible.append(record["date"])
            aligned = align(record, stations)
            sums = day_sums(aligned, low, high, observed, elevations, guest)
            if sums is not None:
                days.append((record["date"], sums))
        ready = len(days) >= MIN_DAYS
        out["groups"][group] = {"leads": [low, high], "models": models, "days": len(days), "ready": ready,
                                "from": days[0][0] if days else None, "to": days[-1][0] if days else None,
                                "ready_on": None if ready else ready_date(eligible, high)}
        if not ready:
            continue
        origin = datetime.strptime(days[0][0], "%Y%m%d")
        block_of = [(datetime.strptime(day, "%Y%m%d") - origin).days // BLOCK_DAYS for day, _ in days]
        for scored, name in SCORED.items():
            info = ELEMENTS[name]
            every = np.stack([sums["sums"][scored] for _, sums in days])
            blocks = np.stack([every[[b == block for b in block_of]].sum(axis=0) for block in sorted(set(block_of))])
            total = blocks.sum(axis=0)
            for n, station in enumerate(stations):
                entry = out["stations"].setdefault(station["id"], {}).setdefault(group, {})
                if name == "rain":
                    periods = len(set().union(*(sums["rain_times"][n] for _, sums in days)))
                    if periods < MIN_RAIN_PERIODS:
                        entry[scored] = {"periods": periods}
                        continue
                score, near = near_best(name, blocks[:, :, n], total[:, n])
                if near is None:
                    continue
                order = sorted(range(len(models)), key=lambda m: -score[m] if info.get("higher") else score[m])
                entry[scored] = {"order": [models[m] for m in order], "score": [round(float(score[m]), 2) for m in order],
                                 "near": [int(near[m]) for m in order]}
                if name == "rain":
                    entry[scored]["periods"] = periods
                else:
                    cases = total[:, n, 0]
                    entry[scored]["bias"] = [round(float(total[m, n, 2] / cases[m]), 2) for m in order]
    return out


def align(record, stations):
    """``record`` with its stations in the order of ``stations`` (a station it lacks has no values)."""
    if record["stations"] == [station["id"] for station in stations]:
        return record
    at = {station_id: n for n, station_id in enumerate(record["stations"])}
    pick = [at.get(station["id"]) for station in stations]
    def rows(values):
        return [[] if n is None else values[n] for n in pick]
    cycles = {hour: {model: {"terrain": [None if n is None else entry["terrain"][n] for n in pick],
                              **{name: rows(entry[name]) for name in archive.SCALES}} for model, entry in models.items()}
              for hour, models in record["cycles"].items()}
    return {**record, "stations": [station["id"] for station in stations], "cycles": cycles}
