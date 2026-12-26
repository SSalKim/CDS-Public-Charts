"""Upper-air verification packs of WeatherNext 3's past runs (12-26, user), as ``weathernext_daily.store_upper`` makes them
for the runs with charts.

Only the fields of ``verify.upper`` are averaged, at the ranked leads: a quarter of a chart lead's objects and no
transfer to speak of, about 0.015 USD a run. The packs go to the private bucket, where the verification reads its guests.
A dry run pays nothing: it looks whether Google still has the members. What the runs used is counted in the
month's ``usage.json`` under one name, and no run starts that could take the month over its limit.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import re
import threading

from . import r2_keys, weathernext_cloud, weathernext_upper
from .meteogram import weathernext
from .verify import scores, upper as verify_upper
from .weathernext_daily import MONTH_LIMIT_USD, PRIVATE, load, put_private_json

MODEL = weathernext_cloud.MODEL
LEADS = tuple(lead for lead in scores.UPPER_LEADS if lead <= scores.RANK_LEADS[1])
TASKS = 7                       # two leads each
AT_ONCE = 4                     # runs; 28 tasks together, the first daily run had 38
TASK_PLAN = 200                 # seconds, on the high side
USAGE = "past"
STOP_AFTER = 3                  # failed runs: then the cause is not one run's


def cycles_between(first, last):
    if not (re.fullmatch(r"\d{8}(00|12)", first) and re.fullmatch(r"\d{8}(00|12)", last)) or first > last:
        raise SystemExit("weathernext-past needs --cycle FIRST-LAST, each YYYYMMDDHH of a 00 or 12 UTC run")
    at, end, found = datetime.strptime(first, "%Y%m%d%H"), datetime.strptime(last, "%Y%m%d%H"), []
    while at <= end:
        found.append(at.strftime("%Y%m%d%H"))
        at += timedelta(hours=12)
    return found


def look(bucket, cycle):
    """The names of the fields whose first or last member lacks an object that would be read."""
    root = f"{weathernext_upper.BASE}{cycle[:8]}_{cycle[8:]}hr_01_preds/predictions.zarr/"
    needed = {}
    for lead in LEADS:
        for name, level in weathernext_upper.wanted(cycle, lead, verify=True):
            needed.setdefault(name, set()).add(f"{lead // 6 - 1}/{weathernext_upper.LEVELS.index(level)}/0/0")
    missing = []
    for name, objects in needed.items():
        for member in (0, weathernext_upper.MEMBERS - 1):
            folder = f"{root}{name}/c/{member}/"
            if objects - {key.removeprefix(folder) for key, *_ in bucket.list(folder, delimiter=None)[1]}:
                missing.append(name)
                break
    return missing


def store_pack(storage, cycle, keys):
    pack = None
    for lead, key in keys.items():
        fields, _ = weathernext_upper.unpack(storage.get(key, max_bytes=10_000_000))
        rows, columns = verify_upper.box_slices(fields["latitude"], fields["longitude"], verify_upper.BOX)
        if pack is None:
            pack = verify_upper.UpperPack(MODEL, cycle, fields["latitude"][rows], fields["longitude"][columns], LEADS)
        pack.set_lead(lead, verify_upper.physical({name: fields[name][rows, columns] for name in verify_upper.source_keys(cycle)}, cycle))
    if pack.filled() != list(LEADS):
        raise ValueError("The pack has missing values")
    storage.put(r2_keys.STATE_GUEST_UPPER(MODEL, cycle), pack.encode(), cache_control=PRIVATE, content_type="application/gzip")


class Budget:
    """The month's use of these runs, planned before a run starts and corrected after it."""

    def __init__(self, storage, now):
        self.storage, self.month, self.lock = storage, now.strftime("%Y-%m"), threading.Lock()

    def change(self, **amounts):
        """Adds to the entry; False, and nothing added, when that could take the month over its limit."""
        with self.lock:
            usage = load(self.storage, r2_keys.STATE_CHART_USAGE(MODEL))    # read anew: the daily job writes it too
            month = usage.setdefault(self.month, {})
            own = {"tries": 0, "task_seconds": 0, "objects": 0, "bytes": 0, **month.get(USAGE, {})}
            month[USAGE] = {name: value + amounts.get(name, 0) for name, value in own.items()}
            usd = weathernext_cloud.month_cost(list(month.values()))
            if amounts["task_seconds"] > 0 and usd > MONTH_LIMIT_USD:
                return False
            put_private_json(self.storage, r2_keys.STATE_CHART_USAGE(MODEL), usage)
            self.usd = usd
            return True


def planned(cycle):
    objects = weathernext_upper.MEMBERS * sum(len(weathernext_upper.wanted(cycle, lead, verify=True)) for lead in LEADS)
    return {"tries": 1, "task_seconds": TASKS * TASK_PLAN, "objects": objects, "bytes": 1_000_000}


def average(cloud, name, storage, budget, cycle, commit, emit):
    plan = planned(cycle)
    if not budget.change(**plan):
        raise SystemExit("The month's limit would be passed")
    total = weathernext_cloud.run(cloud, storage, cycle, commit, list(LEADS), lambda event: None if event["event"] in ("upper_lead", "upper_run")
                                  else emit(event), tasks=TASKS, name=name, key=r2_keys.STATE_GUEST_FIELDS, verify=True)
    budget.change(tries=0, **{part: total[part] - plan[part] for part in ("task_seconds", "objects", "bytes")})
    keys = {lead: r2_keys.STATE_GUEST_FIELDS(MODEL, cycle, lead) for lead in LEADS}
    store_pack(storage, cycle, keys)
    for key in keys.values():
        storage.delete(key)
    return total


def run(cloud, storage, members, cycles, commit, emit, *, dry_run=True, now=None):
    """Returns the exit status. No value of a forecast is printed."""
    cycles = [cycle for cycle in cycles if storage.get(r2_keys.STATE_GUEST_UPPER(MODEL, cycle)) is None]
    with ThreadPoolExecutor(weathernext.WORKERS) as pool:
        gaps = dict(zip(cycles, pool.map(lambda cycle: look(members, cycle), cycles)))
    emit({"event": "past_look", "cycles": len(cycles), "whole": sum(not names for names in gaps.values()),
          "gaps": {cycle: names for cycle, names in gaps.items() if names}})
    cycles = [cycle for cycle in cycles if not gaps[cycle]]
    if dry_run or not cycles:
        return 0
    budget, name, failed, totals = Budget(storage, now or datetime.now(timezone.utc)), cloud.prepare(), [], []

    def one(cycle):
        if len(failed) >= STOP_AFTER:
            return None
        try:
            return average(cloud, name, storage, budget, cycle, commit, emit)
        except (Exception, SystemExit) as error:
            failed.append(cycle)
            known = isinstance(error, (ValueError, SystemExit))
            emit({"event": "past_failed", "cycle": cycle, "error": type(error).__name__, "detail": str(error)[:300] if known else ""})
            return None

    with ThreadPoolExecutor(AT_ONCE) as pool:
        for job in as_completed([pool.submit(one, cycle) for cycle in cycles]):
            if job.result():
                totals.append(job.result())
                emit({"event": "past_done", "runs": len(totals), "of": len(cycles)})
    emit({"event": "past_cost", "runs": len(totals), "failed": sorted(failed), "month_usd": round(getattr(budget, "usd", 0), 3),
          **{part: round(sum(total[part] for total in totals), 3) for part in ("usd", "task_seconds", "objects", "bytes")}})
    return 1 if len(totals) < len(cycles) else 0


def main(env, emit, *, cycles, dry_run):
    from . import gcs, r2
    info = gcs.key_info((env.get("GCP_SA_KEY") or "").strip())
    cloud = weathernext_cloud.cloud_from_env(env)
    members = gcs.Bucket(gcs.session(info, weathernext.WORKERS), weathernext_upper.BUCKET, cloud.project, cloud.scrub)
    return run(cloud, r2.state_client_from_env(env), members, cycles_between(*(cycles.split("-") + [cycles])[:2]),
               env["GITHUB_SHA"], emit, dry_run=dry_run)
