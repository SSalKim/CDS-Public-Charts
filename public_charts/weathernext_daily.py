"""WeatherNext 3 charts of every 00/12 UTC run to 240 h, for people who signed in (12-23, user).

One pass per start: a run whose data are complete gets its member averages once (a Cloud Run job in Google's
us-east1, the only part that costs money), then its charts are drawn here and stored in the private bucket.
Everything is kept per lead, so a later pass continues where one stopped and pays for nothing twice.

The user agreed to about 3 USD a month, 5 at most. usage.json counts what each run used, planned before it starts, and no run
starts that could take the month over MONTH_LIMIT_USD. The amounts are list prices after the free compute time;
Google's bill is the reference.
"""
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import functools
import hashlib
import json
import multiprocessing
from pathlib import Path
import re
import tempfile
import time
import traceback

import numpy as np

from . import policy, r2_keys, weathernext_charts, weathernext_cloud, weathernext_upper
from .gcs import GcsError
from .meteogram import collector, weathernext
from .meteogram.grid import UPPER_NAMES
from .meteogram.sources import UPPER_KEYS, upper_physical
from .verify import upper as verify_upper

MODEL = weathernext_cloud.MODEL
LAST_LEAD = 240
RECENT_HOURS = 20               # the newest run, or the one before it until its data are there; never older ones (user)
KEEP_DAYS = 7
KEEP_FIELD_DAYS = 2             # the averages after the guidance has them: charts can be drawn again without paying (0.25 GB a run)
# Verification scores a run for 12 days, but weathernext_past.py stores runs up to a month old: with 14 days here, the
# job of 12-26 deleted eight of them before they were scored. A pack is 0.2 MB and costs money to make again.
KEEP_UPPER_DAYS = 45
TRIES = 3                       # paid starts per run (user, 12-24; 2 before)
TASKS = 14                      # two leads each: half the start-up time of one each, five minutes in all
MONTH_LIMIT_USD = 5.             # user, 12-23
LEAD_SECONDS, LEAD_BYTES = 170, 10_000_000      # planned per lead, on the high side (measured 137 s, 8 MB)
WORKERS = 4                     # drawing processes: the runner's CPUs
INDEX_SECONDS = 60
PRIVATE = "private, no-store"
PRIVATE_IMAGE = "private, max-age=86400"


def daily_leads():
    """The leads with charts that are averaged."""
    return [lead for lead in weathernext_cloud.chart_leads() if lead <= LAST_LEAD]


def drawn_leads(cycle):
    """The leads with charts, those between the averages too (weathernext_middle)."""
    return [lead for lead in weathernext_charts.chart_leads(cycle) if lead <= LAST_LEAD]


def guidance_only_leads():
    """The model's other 6-hourly leads: only the weekly guidance's fields are averaged there (12-24, user)."""
    return [lead for lead in range(6, LAST_LEAD + 1, 6) if not weathernext_upper.charted(lead)]


def averaged_leads():
    """In the order of the tasks: the long chart leads are shared out first."""
    return daily_leads() + guidance_only_leads()


def planned(leads):
    """The use to expect, on the high side. A guidance-only lead takes its share of the objects' time and sends out next to nothing."""
    full, part = (len(weathernext_upper.wanted("2026122300", lead)) for lead in (12, 102))
    charts = sum(map(weathernext_upper.charted, leads))
    rest = len(leads) - charts
    return {"task_seconds": round(LEAD_SECONDS * (charts + rest * part / full)),
            "objects": weathernext_upper.MEMBERS * (charts * full + rest * part), "bytes": LEAD_BYTES * charts}


def candidate_cycles(now):
    """Newest first."""
    return [cycle for cycle in weathernext.candidate_cycles(now) if cycle[8:] in ("00", "12")
            and now - datetime.strptime(cycle, "%Y%m%d%H").replace(tzinfo=timezone.utc) <= timedelta(hours=RECENT_HOURS)]


def load(storage, key):
    body = storage.get(key)
    return json.loads(body) if body else {}


def put_private_json(storage, key, value):
    storage.put(key, json.dumps(value, separators=(",", ":")).encode(), cache_control=PRIVATE)


def utcnow():
    return datetime.now(timezone.utc)


def put_index(storage, index, cycle, *, wall=utcnow):
    """Stores the index with the times at which it first listed charts of ``cycle`` and first listed them all:
    from then on people see them. The viewer's timetable reads the times through private.js (12-24).
    They stay in the private bucket: a public status file would tell everyone that the model exists."""
    entry, moment = index["cycles"][cycle], wall().isoformat(timespec="seconds")
    if entry["charts"]:
        entry.setdefault("first_at", moment)
        if entry.get("complete"):
            entry.setdefault("last_at", moment)
    put_private_json(storage, r2_keys.STATE_CHART_INDEX(MODEL), index)


def check_members(bucket, cycle):
    """Every object the averages read exists: a gap would only show in a task that is already paid for. The members do
    not arrive in order (2026122312: the last lead of members 0 and 63 was there, 14 paid tasks met a 404), so
    after a look at those two each member's folder is listed, one request per field and member."""
    root = f"{weathernext_upper.BASE}{cycle[:8]}_{cycle[8:]}hr_01_preds/predictions.zarr/"
    level = len(weathernext_upper.LEVELS) - 1
    for name in weathernext_upper.FIELDS:
        for member in (0, weathernext_upper.MEMBERS - 1):
            folder = f"{root}{name}/c/{member}/{LAST_LEAD // 6 - 1}/{level}/"
            if not bucket.list(folder, delimiter=None)[1]:
                raise weathernext.NotReady(f"{name} of member {member} is missing")
    needed = {}
    for lead in averaged_leads():
        for name, height in weathernext_upper.wanted(cycle, lead):
            needed.setdefault(name, set()).add(f"{lead // 6 - 1}/{weathernext_upper.LEVELS.index(height)}/0/0")

    def missing(item):
        name, member = item
        folder = f"{root}{name}/c/{member}/"
        return name, member, len(needed[name] - {key.removeprefix(folder) for key, *_ in bucket.list(folder, delimiter=None)[1]})

    pool = ThreadPoolExecutor(weathernext.WORKERS)
    try:
        for name, member, count in pool.map(missing, [(name, member) for member in range(weathernext_upper.MEMBERS) for name in needed]):
            if count:
                raise weathernext.NotReady(f"{name} of member {member} is missing {count} objects")
    finally:
        pool.shutdown(cancel_futures=True)


def check_surface(store):
    """The statistics of the last chart hour exist."""
    for name in (*weathernext_charts.SURFACE, weathernext_charts.RAIN):
        folder = f"{store.root}{name}/c/{LAST_LEAD - 1}/"
        if not store.bucket.list(folder, delimiter=None)[1]:
            raise weathernext.NotReady(f"{name} is missing")


def average(cloud, storage, usage, cycle, commit, emit, now):
    """Pays for the averages that are not stored yet. False when the month's limit or the tries are used up."""
    missing = [lead for lead in averaged_leads() if storage.get(r2_keys.STATE_CHART_FIELDS(MODEL, cycle, lead), max_bytes=100_000_000) is None]
    if not missing:
        return True
    month = usage.setdefault(now.strftime("%Y-%m"), {})
    before = month.get(cycle, {"tries": 0, "task_seconds": 0, "objects": 0, "bytes": 0})
    plan = {"tries": before["tries"] + 1, **{name: before[name] + value for name, value in planned(missing).items()}}
    usd = weathernext_cloud.month_cost([*(run for name, run in month.items() if name != cycle), plan])
    if plan["tries"] > TRIES or usd > MONTH_LIMIT_USD:
        emit({"event": "charts_not_paid", "cycle": cycle, "tries": before["tries"], "month_usd": round(usd, 2)})
        return False
    month[cycle] = plan         # stays when the run fails: then its use is unknown
    put_private_json(storage, r2_keys.STATE_CHART_USAGE(MODEL), usage)
    total = weathernext_cloud.run(cloud, storage, cycle, commit, missing, emit, tasks=TASKS)
    month[cycle] = {"tries": plan["tries"], **{name: before[name] + total[name] for name in ("task_seconds", "objects", "bytes")}}
    put_private_json(storage, r2_keys.STATE_CHART_USAGE(MODEL), usage)
    emit({"event": "charts_month", "runs": len(month), "month_usd": round(weathernext_cloud.month_cost(list(month.values())), 2)})
    return True


def store_upper(storage, cycle):
    """The box around the Korean sondes, for verification: the other models' pack, but in the private bucket."""
    pack = None
    leads = [lead for lead in daily_leads() if lead % 12 == 0]
    for lead in leads:
        fields, _ = weathernext_upper.unpack(storage.get(r2_keys.STATE_CHART_FIELDS(MODEL, cycle, lead), max_bytes=100_000_000))
        rows, columns = verify_upper.box_slices(fields["latitude"], fields["longitude"], verify_upper.BOX)
        if pack is None:
            pack = verify_upper.UpperPack(MODEL, cycle, fields["latitude"][rows], fields["longitude"][columns], leads)
        pack.set_lead(lead, verify_upper.physical({name: fields[name][rows, columns] for name in verify_upper.source_keys(cycle)}, cycle))
    storage.put(r2_keys.STATE_GUEST_UPPER(MODEL, cycle), pack.encode(), cache_control=PRIVATE, content_type="application/gzip")


def guidance_leads(storage, cycle):
    """The pressure-level fields of the weekly guidance every 6 hours while the averages are kept; after that
    those of the verification's box, 12-hourly and without 925 hPa."""
    south, north, west, east = weathernext_upper.GUIDANCE_AREA
    if storage.get(r2_keys.STATE_CHART_FIELDS(MODEL, cycle, LAST_LEAD), max_bytes=100_000_000) is None:
        pack = verify_upper.UpperPack.decode(storage.get(r2_keys.STATE_GUEST_UPPER(MODEL, cycle)))
        names = [name for name in verify_upper.FIELD_NAMES if name in UPPER_NAMES]
        for k, lead in enumerate(pack.leads):
            yield lead, pack.latitude, pack.longitude, {name: pack.data[verify_upper.FIELD_NAMES.index(name), k] for name in names}
        return
    for lead in sorted({*averaged_leads(), *drawn_leads(cycle)}):
        body = storage.get(r2_keys.STATE_CHART_FIELDS(MODEL, cycle, lead), max_bytes=100_000_000)
        if body is None and (lead not in daily_leads()):
            continue            # averaged before 12-24, with the chart leads only, or drawn before 12-30, without the hours between
        fields, _ = weathernext_upper.unpack(body)
        latitude, longitude = fields["latitude"], fields["longitude"]
        at = np.ix_((latitude >= south) & (latitude <= north), (longitude >= west) & (longitude <= east))
        yield (lead, latitude[at[0].ravel()], longitude[at[1].ravel()],
               upper_physical({name: fields[name][at] for name in UPPER_KEYS}))


def keep_between(storage, cycle, lead, fields):
    """Stores what the guidance reads of an interpolated lead beside the averages."""
    south, north, west, east = weathernext_upper.GUIDANCE_AREA
    latitude, longitude = fields["latitude"], fields["longitude"]
    rows, columns = (latitude >= south) & (latitude <= north), (longitude >= west) & (longitude <= east)
    storage.put(r2_keys.STATE_CHART_FIELDS(MODEL, cycle, lead),
                weathernext_upper.pack({name: fields[name][np.ix_(rows, columns)] for name in UPPER_KEYS}, latitude[rows], longitude[columns],
                                       {"lead": lead, "interpolated": True}), cache_control=PRIVATE, content_type="application/octet-stream")


def fill_guidance(storage, index, emit):
    """Gives the guidance's files of every drawn run its pressure levels, once (12-24, user: snow needs 850 hPa). The
    surface values come from a job of their own: while they are missing, the averages wait for the next pass."""
    failed = False
    for cycle, entry in index["cycles"].items():
        if entry.get("guidance") or not (entry.get("complete") and entry.get("upper")):
            continue
        try:
            if not weathernext.add_upper(collector.R2Storage(storage), cycle, guidance_leads(storage, cycle)):
                emit({"event": "guidance_upper_waiting", "cycle": cycle})
                continue
        except Exception as error:
            failed = True
            emit({"event": "guidance_upper_failed", "cycle": cycle, "error": type(error).__name__, "at": places(error)})
            continue
        entry["guidance"] = True
        put_private_json(storage, r2_keys.STATE_CHART_INDEX(MODEL), index)
        emit({"event": "guidance_upper", "cycle": cycle})
    return failed


def image_name(cycle, lead, chart, body):
    """The stored name without its suffix. ``chart`` is "gph500_asia"; from policy.IMAGE_PREFIX_CUTOVER the names are
    those of the other models (r2.image_name)."""
    if cycle < policy.IMAGE_PREFIX_CUTOVER:
        return f"{lead:03}_{chart}"
    product, domain = chart.rsplit("_", 1)
    return f"wn3_{domain}_{product}_s{lead:03}_{cycle}_{hashlib.sha256(body).hexdigest()[:16]}"


def listed_name(name):
    """What the index says of a stored chart: the whole name, or before the cutover "gph500_asia"."""
    return name if name.startswith("wn3_") else name.split("_", 1)[1]


def stored_name(lead, listed):
    return listed if listed.startswith("wn3_") else f"{int(lead):03}_{listed}"


def draw(cycle, lead, asia, korea, totals, folder):
    """In a drawing process: [(stored name, file)]."""
    names = weathernext_charts.draw_lead(cycle, lead, asia, korea, totals, folder, weathernext_charts.REAL_TIME)
    charts = []
    for name in names:
        path = Path(folder) / name
        chart = name.removeprefix(f"{MODEL}_{cycle}_{lead:03}_").removesuffix(".webp")
        charts.append((image_name(cycle, lead, chart, path.read_bytes()), str(path)))
    return charts


def publish(storage, frames, cycle, index, emit, *, pool, clock=time.monotonic, wall=utcnow):
    """Draws and stores the leads of ``frames``; the index follows about once a minute."""
    entry = index["cycles"][cycle]
    written, waiting = clock(), []

    def upload(item):
        name, path = item
        storage.put(r2_keys.STATE_CHART_IMAGE(MODEL, cycle, name), Path(path).read_bytes(),
                    cache_control=PRIVATE_IMAGE, content_type="image/webp")
        Path(path).unlink()

    def store_first():
        nonlocal written
        lead, job = waiting.pop(0)
        charts = job.result()
        list(uploads.map(upload, charts))
        entry["charts"][str(lead)] = [listed_name(name) for name, _ in charts]
        emit({"event": "charts_lead", "cycle": cycle, "lead": lead, "charts": len(charts)})
        if clock() - written >= INDEX_SECONDS:
            put_index(storage, index, cycle, wall=wall)
            written = clock()

    with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(8) as uploads:
        for lead, *fields in frames:
            waiting.append((lead, pool.submit(draw, cycle, lead, *fields, folder)))
            while len(waiting) > WORKERS:       # each waiting lead holds its fields in memory
                store_first()
        while waiting:
            store_first()


def delete_fields(storage, cycle):
    for lead in sorted({*weathernext_cloud.chart_leads(), *guidance_only_leads(), *drawn_leads(cycle)}):
        storage.delete(r2_keys.STATE_CHART_FIELDS(MODEL, cycle, lead))


def expire(storage, index, now):
    """Forgets old runs in the index first, so that nobody is sent to an image that is gone."""
    last = (now - timedelta(days=KEEP_UPPER_DAYS)).replace(hour=0)
    for back in range(8):       # four days' worth, so that a few days without a run leave nothing behind
        storage.delete(r2_keys.STATE_GUEST_UPPER(MODEL, (last - timedelta(hours=12 * back)).strftime("%Y%m%d%H")))
    drawn = (now - timedelta(days=KEEP_FIELD_DAYS)).strftime("%Y%m%d%H")
    for cycle, entry in index["cycles"].items():
        if cycle < drawn and entry.get("averages") and entry.get("guidance"):
            delete_fields(storage, cycle)
            del entry["averages"]
            put_private_json(storage, r2_keys.STATE_CHART_INDEX(MODEL), index)
    first = (now - timedelta(days=KEEP_DAYS)).strftime("%Y%m%d%H")
    old = {cycle: index["cycles"].pop(cycle) for cycle in sorted(index["cycles"]) if cycle < first}
    if not old:
        return
    put_private_json(storage, r2_keys.STATE_CHART_INDEX(MODEL), index)
    for cycle, entry in old.items():
        for lead, charts in entry["charts"].items():
            for chart in charts:
                storage.delete(r2_keys.STATE_CHART_IMAGE(MODEL, cycle, stored_name(lead, chart)))
        if entry.get("averages") or not entry.get("guidance"):
            delete_fields(storage, cycle)


def places(error):
    """Where it was raised, in the drawing process too: file, line and function only, as the log is public."""
    found = []
    for one in (error, error.__cause__):
        found += [f"{Path(frame.filename).name}:{frame.lineno} {frame.name}" for frame in traceback.extract_tb(one and one.__traceback__)[-3:]]
    remote = getattr(error.__cause__, "tb", "")     # concurrent.futures' text of the other process's traceback
    return found + [f"{Path(name).name}:{line} {function}" for name, line, function in
                    re.findall(r'File "([^"]+)", line (\d+), in (\S+)', remote)[-4:]]


def run(cloud, storage, members, statistics, terrain, commit, emit, *, now=None, pool=None, cycles=None, wall=utcnow):
    """``members``, ``statistics``: the two Google buckets; ``terrain``: a function. Returns the exit status."""
    now = now or wall()
    index = {"cycles": {}, **load(storage, r2_keys.STATE_CHART_INDEX(MODEL))}
    usage, failed, ground = load(storage, r2_keys.STATE_CHART_USAGE(MODEL)), False, None
    for cycle in cycles or candidate_cycles(now):
        entry = index["cycles"].get(cycle)
        if entry and entry.get("complete"):
            continue
        started = time.monotonic()
        try:
            # The members are complete about 40 minutes before the statistics: their averages do not wait (12-24, user).
            if not (entry and entry.get("upper")):
                check_members(members, cycle)
                entry = index["cycles"].setdefault(cycle, {"charts": {}})      # before anything is stored, for expire()
                if not average(cloud, storage, usage, cycle, commit, emit, now):
                    continue
                store_upper(storage, cycle)
                entry["upper"] = entry["averages"] = True
            store = weathernext.Store(statistics, cycle)
            check_surface(store)
            leads = [lead for lead in drawn_leads(cycle) if str(lead) not in entry["charts"]]
            if leads:
                ground = ground or terrain()
                frames = weathernext_charts.lead_fields(storage, store, ground, cycle, leads, emit,
                                                        keep=functools.partial(keep_between, storage, cycle))
                publish(storage, frames, cycle, index, emit, pool=pool, wall=wall)
            entry["complete"] = True
            put_index(storage, index, cycle, wall=wall)
            emit({"event": "charts_cycle", "cycle": cycle, "leads": len(entry["charts"]), "seconds": round(time.monotonic() - started)})
        except weathernext.NotReady as missing:
            emit({"event": "charts_waiting", "cycle": cycle, "detail": str(missing)})
            if cycle in index["cycles"]:
                put_index(storage, index, cycle, wall=wall)     # averaged already; private.js lists no run without charts
        except (Exception, SystemExit) as error:
            failed = True
            known = isinstance(error, (GcsError, ValueError, SystemExit))
            emit({"event": "charts_failed", "cycle": cycle, "error": type(error).__name__,
                  "detail": str(error)[:300] if known else "", "at": places(error)})
            if cycle in index["cycles"]:
                put_index(storage, index, cycle, wall=wall)     # the leads drawn so far
    failed = fill_guidance(storage, index, emit) or failed
    expire(storage, index, now)
    return 1 if failed else 0


def main(env, emit, *, work, cycle=None):
    from . import gcs, r2
    info = gcs.key_info((env.get("GCP_SA_KEY") or "").strip())
    cloud = weathernext_cloud.cloud_from_env(env)
    connection = gcs.session(info, weathernext.WORKERS)
    members = gcs.Bucket(connection, weathernext_upper.BUCKET, cloud.project, cloud.scrub)
    statistics = gcs.Bucket(connection, weathernext.BUCKET, None, cloud.scrub)
    weathernext_charts.fetch_maps()
    with ProcessPoolExecutor(WORKERS, mp_context=multiprocessing.get_context("spawn")) as pool:
        return run(cloud, r2.state_client_from_env(env), members, statistics, lambda: weathernext_charts.terrain(work),
                   env["GITHUB_SHA"], emit, pool=pool, cycles=[cycle] if cycle else None)
