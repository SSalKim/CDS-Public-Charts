"""Past upper-air forecasts for the scores (12-26, user: do not wait 30 days for the first full ranking).

Three steps, so the hourly observation runs are never blocked (``verify_backfill.yml``):

  obs    radiosonde days into a folder (one KMA call a day)
  cut    one model's packs of the 00/12 UTC cycles into the same folder, newest first; no R2 write
  score  the days through ``job.Verifier``, the only step that writes to R2

Sources: the archives the daily job reads too (ECMWF 0.1 deg open data, AIFS, GFS, CMC, UKMO) and the KIM box
API. ICON (DWD keeps a day) and AIGFS (NOMADS keeps ten) come from Open-Meteo's archive (``om_archive``). On cycles we
have ourselves AIGFS is the same data, and ICON's nearest native cell gives the RMSE of our 0.125 deg field within
0.02 K, 0.11 m/s and 0.3 gpm (12-26). AIGFS on the graphcastgfs bucket is another run and is not used.

KIM costs one KMA call per variable and level, 8 a lead. ``CountedSession`` ends the work at the given number of
calls, answered or not (12-26, user: this backfill in one go, 30 days are 6,720 calls). The workflow gives this step the main account's key only.
"""
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import shutil
import time

import numpy as np

from .. import apihub_aux, policy, sources as base
from . import obs, om_archive, scores, upper

LAST_LEAD = scores.RANK_LEADS[1]
LEADS = [lead for lead in scores.UPPER_LEADS if lead <= LAST_LEAD]
ATTEMPTS = 4
PATIENCE = 8
ASOS_CHUNK_DAYS = obs.ASOS_CHUNK_DAYS


class BudgetSpent(RuntimeError):
    """The next call would pass the allowed number of calls."""


class CountedSession:
    """``get`` of ``session`` at most ``limit`` times; a call without an answer counts too."""

    def __init__(self, session, limit):
        self.session, self.limit, self.calls = session, limit, 0

    def get(self, *args, **kwargs):
        if self.calls >= self.limit:
            raise BudgetSpent(f"{self.calls} calls made")
        self.calls += 1
        return self.session.get(*args, **kwargs)

    def close(self):
        self.session.close()


def days_between(first, last):
    start, end = (datetime.strptime(day, "%Y%m%d") for day in (first, last))
    if end < start:
        raise ValueError("The last day is before the first")
    return [(start + timedelta(days=n)).strftime("%Y%m%d") for n in range((end - start).days + 1)]


def cycles_of(days, part=1, parts=1):
    """The 00/12 UTC cycles, newest first, so that a spent budget costs the oldest days; every ``parts``-th day."""
    return [day + hour for day in days[::-1][part - 1::parts] for hour in scores.CYCLES[::-1]]


def obs_path(folder, day, kind="sonde"):
    return Path(folder) / kind / f"{day}.json"


def pack_path(folder, model, cycle):
    return Path(folder) / "packs" / model / f"{cycle}.bin.gz"


# How many jobs share a model's days.
PARTS = {"upper": {"kim": 1, "ecmwf": 1, "cmc": 1, "aifs": 1, "gfs": 1, "icon": 1, "aigfs": 1, "ukmo": 3},
         "surface": {"kim": 1, "weathernext": 1, "cmc": 1, "icon": 1, "ecmwf": 1, "aifs": 1, "gfs": 1, "aigfs": 1, "ukmo": 3}}


def plan(group, only=()):
    """The matrix of the workflow's cut job, the slowest first; ``only``: these models."""
    unknown = set(only) - set(PARTS[group])
    if unknown:
        raise ValueError(f"No {group} archive for {sorted(unknown)}")
    return [{"model": model, "part": f"{part}/{parts}"} for model, parts in PARTS[group].items()
            if not only or model in only for part in range(1, parts + 1)]


# --- observations ----------------------------------------------------------------------------
def patiently(fetch, sleep):
    """``fetch()``, tried for some minutes more when the server does not answer: from GitHub that happens in spells."""
    for attempt in range(PATIENCE):
        try:
            return fetch()
        except obs.NoAnswer:
            if attempt == PATIENCE - 1:
                raise
            sleep(45)


def fetch_sondes(session, auth_key, days, folder, *, emit=None, sleep=time.sleep):
    """The sonde days that the forecasts of ``days`` end on; a day without any ascent stops the work. Days already
    in ``folder`` (from an earlier run) stay. One day a call: it is 5 MB, and three pass ``obs.MAX_BYTES``."""
    last = datetime.strptime(days[-1], "%Y%m%d") + timedelta(hours=LAST_LEAD + 12)
    for day in days_between(days[0], last.strftime("%Y%m%d")):
        if obs_path(folder, day).exists():
            continue
        value = patiently(lambda: obs.sonde_day(session, auth_key, day, emit=emit, sleep=sleep), sleep)
        if not value["hours"]:
            raise obs.ObsError(f"no radiosonde on {day}")
        path = obs_path(folder, day)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(obs.dumps(value), encoding="utf-8")


def fetch_asos(session, auth_key, days, folder, *, emit=None, sleep=time.sleep):
    """The hourly station observations of the same days, ``ASOS_CHUNK_DAYS`` a call; a missing hour stops the work. Days
    already in ``folder`` stay."""
    last = datetime.strptime(days[-1], "%Y%m%d") + timedelta(hours=LAST_LEAD + 12)
    wanted = days_between(days[0], last.strftime("%Y%m%d"))
    for first in range(0, len(wanted), ASOS_CHUNK_DAYS):
        chunk = wanted[first:first + ASOS_CHUNK_DAYS]
        if all(obs_path(folder, day, "asos").exists() for day in chunk):
            continue
        found = patiently(lambda: obs.asos_days(session, auth_key, chunk[0], chunk[-1], emit=emit, sleep=sleep), sleep)
        for day in chunk:
            needed = {f"{hour:02}" for hour in range(24) if f"{day}{hour:02}" <= last.strftime("%Y%m%d%H")}
            if not needed <= set((found.get(day) or {}).get("hours", {})):
                raise obs.ObsError(f"hours of {day} are missing")
            path = obs_path(folder, day, "asos")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(obs.dumps(found[day]), encoding="utf-8")


def load_observations(folder, kind):
    return {path.stem: json.loads(path.read_text(encoding="utf-8")) for path in sorted((Path(folder) / kind).glob("*.json"))}


def load_sondes(folder):
    return load_observations(folder, "sonde")


def load_stations(folder):
    return json.loads((Path(folder) / "stations.json").read_text(encoding="utf-8"))["stations"]


# --- Open-Meteo ------------------------------------------------------------------------------
def lattice(model):
    step = 0.25 if model == "aigfs" else 0.125
    axis = lambda low, high: np.round(np.arange(low, high + step / 2, step), 5)
    return axis(upper.BOX["south"], upper.BOX["north"]), axis(upper.BOX["west"], upper.BOX["east"])


def sonde_points(cycle, sondes):
    """[(lead, level, lat, lon)] of every reported level the forecast is compared with."""
    start, top = scores.parse_cycle(cycle), policy.top_level(cycle)
    return [(lead, level, levels[str(level)]["lat"], levels[str(level)]["lon"])
            for lead in LEADS for (valid, _), levels in sondes.items() if valid == start + timedelta(hours=lead)
            for level in (850, 700, 500, top)
            if (levels.get(str(level)) or {}).get("lat") is not None and levels[str(level)].get("lon") is not None]


def corners(lat, lon, point):
    """((j, i), ...) of the four lattice points ``UpperPack.at`` reads for ``point``, or () outside the box."""
    y, x = point
    if not (lat[0] <= y <= lat[-1] and lon[0] <= x <= lon[-1]):
        return ()
    j = min(max(int(np.searchsorted(lat, y, side="right")) - 1, 0), len(lat) - 2)
    i = min(max(int(np.searchsorted(lon, x, side="right")) - 1, 0), len(lon) - 2)
    return (j, i), (j, i + 1), (j + 1, i), (j + 1, i + 1)


def variables(level, cycle):
    names = {850: ("temperature", "wind_u_component", "wind_v_component"), 700: ("temperature", "relative_humidity"),
             500: ("geopotential_height",)}.get(level, ("wind_u_component", "wind_v_component"))
    return [f"{name}_{level}hPa" for name in names]


def level_fields(level, hourly, k):
    """{pack field: value} of one location and time; {} when a value is missing."""
    values = []
    for name in variables(level, None):
        value = float(hourly[name][k])
        if not math.isfinite(value):
            return {}
        values.append(value)
    if level == 500:
        return {"z500": values[0]}
    if level == 700:
        t, gamma = values[0], math.log(min(max(values[1], 0.1), 100.0) / 100.0) + 17.67 * values[0] / (values[0] + 243.5)
        return {"t700": t, "td700": 243.5 * gamma / (17.67 - gamma)}
    return dict(zip(("t850", "u850", "v850") if level == 850 else ("u_top", "v_top"), values))


def open_meteo_pack(session, model, cycle, sondes, *, cells=None, sleep=time.sleep):
    """A pack with values only at the four grid points around each sounding's position. ICON: averaged from the four
    native cells of our own remapping."""
    lat, lon = lattice(model)
    wanted, points = [], set()
    for lead, level, y, x in sonde_points(cycle, sondes):
        for j, i in corners(lat, lon, (y, x)):
            point = float(lat[j]), float(lon[i])
            wanted.append((lead, level, j, i, point))
            points.add(point)
    mix = om_archive.icon_mix(cells, sorted(points)) if model == "icon" else {point: [(point, 1.0)] for point in points}
    places = {place for parts in mix.values() for place, _ in parts}
    names = [name for level in (850, 700, 500, policy.top_level(cycle)) for name in variables(level, cycle)]
    answers = om_archive.fetch(session, model, cycle, sorted(places), names, cells=cells, sleep=sleep)
    pack = upper.UpperPack(model, cycle, lat, lon, LEADS, meta={"attribution": om_archive.ATTRIBUTION})
    start = int(scores.parse_cycle(cycle).timestamp())
    at = {(when - start) / 3600: k for k, when in enumerate(next(iter(answers.values()))["time"])}
    for lead, level, j, i, point in wanted:
        if lead not in at:
            continue
        hourly = {name: [sum(answers[place][name][at[lead]] * weight for place, weight in mix[point])] for name in variables(level, cycle)}
        for name, value in level_fields(level, hourly, 0).items():
            pack.data[upper.FIELD_NAMES.index(name), LEADS.index(lead), j, i] = value
    return pack


# --- packs -----------------------------------------------------------------------------------
def archive_pack(source, model, cycle, *, sleep=time.sleep):
    pack = None
    for lead in LEADS:
        for attempt in range(ATTEMPTS):
            try:
                lat, lon, fields = source.lead(cycle, lead)
                break
            except BudgetSpent:
                raise
            except Exception:
                if attempt == ATTEMPTS - 1:
                    raise
                sleep(10 * (attempt + 1))  # the ECMWF bucket answers 503 now and then
        if pack is None:
            pack = upper.UpperPack(model, cycle, lat, lon, LEADS)
        pack.set_lead(lead, fields)
    return pack


def icon_ground(work):
    return om_archive.recent(lambda cycle: om_archive.icon_cells(base.HttpCache(Path(work) / "icon-cells"), cycle), datetime.now(timezone.utc))


def cut(model, cycles, folder, *, work, session, kim_calls=0, emit=print, sleep=time.sleep, source_factory=None):
    """Packs of ``cycles`` into ``folder``. A cycle that fails is left out (its day is then not ranked); returns the
    cycles written."""
    past = model in om_archive.MODELS
    sondes = obs.sonde_lookup(load_sondes(folder).values()) if past else {}
    cells = icon_ground(work) if model == "icon" else None
    counted = CountedSession(session, kim_calls) if model == "kim" else None
    written = []
    for cycle in cycles:
        root = Path(work) / f"{model}-{cycle}"
        began = time.monotonic()
        try:
            if past:
                pack = open_meteo_pack(session, model, cycle, sondes, cells=cells, sleep=sleep)
            else:
                source = (source_factory or upper.UpperSource)(model, base.HttpCache(root))
                if counted is not None:
                    from ..meteogram.kim_api import KimApi
                    source._kim, source._kim_names = KimApi(counted, apihub_aux.small_key(), sleep=sleep), {}
                pack = archive_pack(source, model, cycle, sleep=sleep)
        except BudgetSpent as error:
            emit({"event": "backfill_budget_spent", "model": model, "cycle": cycle, "calls": counted.calls, "reason": str(error)})
            break
        except Exception as error:
            emit({"event": "backfill_failed", "model": model, "cycle": cycle, "error": type(error).__name__,
                  "detail": str(error)[:120] if past else "", "calls": counted.calls if counted else None})
            continue
        finally:
            shutil.rmtree(root, ignore_errors=True)
        path = pack_path(folder, model, cycle)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pack.encode())
        written.append(cycle)
        emit({"event": "backfill_pack", "model": model, "cycle": cycle, "seconds": round(time.monotonic() - began),
              "calls": counted.calls if counted else None})
    return written


# --- scores ----------------------------------------------------------------------------------
def whole_cycles(verifier, day, models, path_of):
    """{(model, cycle): path} of the day's cycles that every model has. The others are left out: no archive has two
    ICON runs and one AIGFS run of November and December. As in the daily job, one cycle is enough to rank a day."""
    paths = {}
    for cycle in (day + hour for hour in scores.CYCLES):
        own = {(model, cycle): path_of(model, cycle) for model in models}
        lacking = sorted(model for (model, _), path in own.items() if not path.exists())
        if lacking:
            verifier.emit({"event": "backfill_cycle_left_out", "cycle": cycle, "missing": lacking})
        else:
            paths.update(own)
    return paths


def score(verifier, folder, days):
    """Score ``days`` with the packs of ``folder`` and write the summary (``whole_cycles``).

    A day the daily job is still scoring gets its packs in R2 instead, where that job reads them until the day is
    final. Any other day keeps the surface scores it has."""
    sondes = load_sondes(folder)

    def load(index):
        verifier.add_sondes(index, sondes)
        verifier.past_packs = lambda model, cycle: (
            upper.UpperPack.decode(path.read_bytes()) if (path := pack_path(folder, model, cycle)).exists() else None)
        for day in days:
            paths = whole_cycles(verifier, day, upper.MODELS, lambda model, cycle: pack_path(folder, model, cycle))
            done = index["daily"].get(day)
            if not paths:
                verifier.emit({"event": "backfill_day_left_out", "day": day})
                continue
            if done and not done.get("final"):
                for (model, cycle), path in paths.items():
                    verifier.add_upper(index, model, cycle, path.read_bytes())
                verifier.score_day(index, day, final=False)
            else:
                verifier.score_day(index, day, final=True, uppers={key: upper.UpperPack.decode(path.read_bytes())
                                                                  for key, path in paths.items()})
    return verifier.run(("summary",), before=load)
