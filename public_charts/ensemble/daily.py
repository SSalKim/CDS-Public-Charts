"""AIFS-ENS charts of the newest 00/12 UTC run (12-29, user: twice a day).

Its own job, apart from the chart runs: 61 leads of ~220 MB are fetched and drawn by the same few processes, and the
images are stored in packs as the other charts are. ensemble/index.json lists the runs, ensemble/{model}/{cycle}.{rev}.json
the charts of one run. A run that broke off is continued by the next start: only its missing charts are drawn.

The 5.5-day EPSgram, the 3 h and 6 h rain panels and the daily rain need mid/{lead}.npz for +3..+147 h (mid.py); without
them they are drawn from the raw leads, between other hours.
"""
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from datetime import datetime, timedelta, timezone
import functools
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import time

from .. import r2_keys

MODEL = "aifsens"
RECENT_HOURS = 20       # the newest run, or the one before it until its data are there
KEEP_HOURS = 72         # the bucket deletes packs after four days
WORKERS = 4             # the runner's CPUs
FETCHERS = 2            # of them, at most: a lead being fetched holds ~0.7 GB
PACK_IMAGES = 40
INDEX_SECONDS = 180
IMMUTABLE = "public, max-age=31536000, immutable"
INDEX_CACHE = "public, max-age=60"
EPSGRAMS = ("srf3", "mrf6", "lrf6")
RAIN = ("mp03", "mp06", "mpda", "days")
RAIN_CRITERIA = ("no5", "no1", "no2", "no3", "no4")
MEAN = ("mslp", "h500", "t850")
PROBABILITY = ("no1", "no2", "no3", "no4")
SPAGHETTI = tuple(f"hg{number:02}" for number in range(1, 9))
HEMISPHERE = ("mean", "hg01", "hg02", "hg03")


def stations():
    return json.loads((Path(__file__).parent/"stations.json").read_text(encoding="utf-8"))


def jobs(leads=None):
    """[(kind, argument, leads needed, [(product, variant, lead or station)])]: the charts one process draws in one go."""
    from .fetch import LEADS
    leads = list(LEADS if leads is None else leads)
    found = []
    for lead in leads:
        before = [lead-6] if lead > 6 else []
        found.append(("map", lead, before+[lead], [
            *(("stdv", name, lead) for name in MEAN), *(("spgt", name, lead) for name in SPAGHETTI),
            *(("nhem", name, lead) for name in HEMISPHERE), *(("prob", name, lead) for name in PROBABILITY if lead)]))
    if leads == list(LEADS):
        found += [("rain", (kind, criterion), leads, [(kind, criterion, 0)]) for kind in RAIN for criterion in RAIN_CRITERIA]
        found += [("eps", station["id"], leads, [(kind, "eps", int(station["id"])) for kind in EPSGRAMS]) for station in stations()]
    return found


def draw(kind, argument, charts, cycle, folder):
    """In a drawing process: [(chart, file)]."""
    from . import epsgram, maps
    done = []
    for chart in charts:
        product, variant, place = chart
        target = str(Path(folder)/f"{product}_{variant}_{place}.webp")
        if kind == "eps":
            station = next(one for one in stations() if one["id"] == argument)
            epsgram.epsgram(station, product, cycle, target)
        elif kind == "rain":
            maps.rain(product, variant, cycle, target)
        else:
            {"stdv": maps.stdv, "spgt": maps.spgt, "nhem": maps.nhem, "prob": maps.prob}[product](variant, place, cycle, target)
        done.append((chart, target))
    return done


def fetch_one(cycle, lead, between=False):
    from . import fetch
    from .canvas import work
    return fetch.fetch(cycle, lead, work()/f"raw/{lead:03}.npz", between=between)


def interpolate_one(cycle, start):
    from . import mid
    from .canvas import work
    mid.make(start, cycle, work())


def three_hourly(job):
    """Whether a chart of this job is drawn from the interpolated leads where they are there."""
    return job[0] == "eps" and any(chart[0] == "srf3" for chart in job[3]) or job[0] == "rain" and job[1][0] in ("mp03", "mp06", "days")


def fetch_maps():
    """Downloads the map files before the drawing processes start: they would read each other's half-written files."""
    from . import canvas, maps
    for kind in ("sido", "nk", "border", *canvas.MAP_KINDS):
        maps.lines(kind)


def station_series(cycle):
    from . import epsgram
    epsgram.series(cycle)


def start(folder):
    os.environ["PUBLIC_ENSEMBLE_WORK"] = str(folder)


class Output:
    """Stores finished images in packs and lists them."""

    def __init__(self, storage, cycle, emit, *, clock=time.monotonic, wall=lambda: datetime.now(timezone.utc)):
        self.storage, self.cycle, self.emit, self.clock, self.wall = storage, cycle, emit, clock, wall
        self.index = {"cycles": {}, **self.read(r2_keys.ENSEMBLE_INDEX)}
        entry = self.index["cycles"].get(cycle) or {}
        self.charts = {tuple(row[:3]): row[3] for row in
                       (self.read(r2_keys.ENSEMBLE_RUN(MODEL, cycle, entry["rev"])) if entry else {}).get("charts", [])}
        self.waiting, self.listed, self.written, self.packs = [], dict(self.charts), clock(), 0

    def read(self, key):
        body = self.storage.get(key)
        return json.loads(body) if body else {}

    def add(self, images):
        self.waiting += images
        while len(self.waiting) >= PACK_IMAGES:
            self.pack()
        if self.clock()-self.written >= INDEX_SECONDS:
            self.publish()

    def pack(self):
        images, self.waiting = self.waiting[:PACK_IMAGES], self.waiting[PACK_IMAGES:]
        bodies = [Path(name).read_bytes() for _, name in images]
        body = b"".join(bodies)
        day, digest = self.wall().strftime("%Y%m%d"), hashlib.sha256(body).hexdigest()[:16]
        self.storage.put(r2_keys.CHART_PACK(day, digest), body, cache_control=IMMUTABLE, content_type="application/octet-stream")
        offset = 0
        for (chart, name), image in zip(images, bodies):
            self.charts[chart] = f"{day}/{digest}/{offset}-{len(image)}"
            offset += len(image)
            Path(name).unlink()
        self.packs += 1

    def publish(self, *, complete=False):
        """The run's list first, then the index that names it; the list it replaces goes last."""
        while self.waiting and complete:
            self.pack()
        self.written = self.clock()
        entry = self.index["cycles"].get(self.cycle) or {}
        if self.charts == self.listed and bool(entry.get("complete")) == complete:
            return
        body = json.dumps({"model": MODEL, "cycle": self.cycle, "charts": [[*chart, self.charts[chart]] for chart in sorted(self.charts)]},
                          separators=(",", ":")).encode()
        revision = hashlib.sha256(body).hexdigest()[:16]
        self.storage.put(r2_keys.ENSEMBLE_RUN(MODEL, self.cycle, revision), body, cache_control=IMMUTABLE)
        self.index["cycles"][self.cycle] = {"rev": revision, "charts": len(self.charts), "complete": complete,
                                            "updated_at": self.wall().isoformat(timespec="seconds")}
        self.write_index()
        if entry and entry["rev"] != revision:
            self.storage.delete(r2_keys.ENSEMBLE_RUN(MODEL, self.cycle, entry["rev"]))
        self.listed = dict(self.charts)
        self.emit({"event": "ensemble_published", "cycle": self.cycle, "charts": len(self.charts), "packs": self.packs, "complete": complete})

    def write_index(self):
        self.storage.put(r2_keys.ENSEMBLE_INDEX, json.dumps(self.index, separators=(",", ":")).encode(), cache_control=INDEX_CACHE)

    def expire(self, now):
        first = (now-timedelta(hours=KEEP_HOURS)).strftime("%Y%m%d%H")
        old = {cycle: self.index["cycles"].pop(cycle) for cycle in sorted(self.index["cycles"]) if cycle < first}
        if old:
            self.write_index()
            for cycle, entry in old.items():
                self.storage.delete(r2_keys.ENSEMBLE_RUN(MODEL, cycle, entry["rev"]))


def candidate_cycles(now):
    """Newest first."""
    newest = now.replace(hour=now.hour//12*12, minute=0, second=0, microsecond=0)
    return [(newest-timedelta(hours=12*back)).strftime("%Y%m%d%H") for back in range(3)
            if now-(newest-timedelta(hours=12*back)) <= timedelta(hours=RECENT_HOURS)]


def produce(cycle, output, work, emit, *, pool, leads=None, deadline=None, clock=time.monotonic):
    """Draws the charts of ``cycle`` that are not stored yet. True when none is missing afterwards."""
    from . import mid
    from .fetch import LEADS
    todo = []
    for kind, argument, needed, charts in jobs(leads):
        missing = [chart for chart in charts if chart not in output.charts]
        if missing:
            todo.append((kind, argument, set(needed), missing))
    images = Path(work)/"images"
    images.mkdir(parents=True, exist_ok=True)
    fetching = sorted({lead for job in todo for lead in job[2]})
    between = mid.available() and any(three_hourly(job) for job in todo)
    middles = [start for start in mid.STARTS if between and not (Path(work)/f"mid/{start+3:03}.npz").exists()]
    inputs = {lead for start in middles for lead in mid.window(start)}
    ready = {lead for lead in fetching if (Path(work)/f"raw/{lead:03}.npz").exists()
             and (lead not in inputs or (Path(work)/f"net/{lead:03}.npz").exists())}
    fetching = [lead for lead in fetching if lead not in ready]
    running, failed, received, series = {}, [], 0, "none"
    while todo or fetching or middles or running:
        late = deadline is not None and clock() > deadline
        if late:
            todo, fetching, middles = [], [], []
        while len(running) < WORKERS:
            fetches = sum(name == "fetch" for name, _ in running.values())
            settled = not middles and not any(name == "middle" for name, _ in running.values())
            able = [job for job in todo if job[2] <= ready and (job[0] != "eps" or series == "done")
                    and (settled or not three_hourly(job))]
            middle = next((start for start in middles if set(mid.window(start)) <= ready), None)
            if fetching and fetches < FETCHERS:
                lead = fetching.pop(0)
                running[pool.submit(fetch_one, cycle, lead, lead in inputs)] = "fetch", lead
            elif middle is not None:
                middles.remove(middle)
                running[pool.submit(interpolate_one, cycle, middle)] = "middle", middle
            elif series == "none" and set(LEADS) <= ready and any(job[0] == "eps" for job in todo):
                series = "running"      # every station is cut from the same leads: read them once
                running[pool.submit(station_series, cycle)] = "series", None
            elif able:
                job = able[0]
                todo.remove(job)
                running[pool.submit(draw, job[0], job[1], job[3], cycle, str(images))] = "draw", job
            else:
                break
        if not running:
            break
        for future in wait(running, return_when=FIRST_COMPLETED).done:
            name, what = running.pop(future)
            try:
                result = future.result()
            except Exception as error:
                if name != "middle":    # without it the products of three_hourly are drawn from the raw leads
                    failed.append(what if name == "fetch" else name)
                emit({"event": "ensemble_failed", "cycle": cycle, "step": name, "what": str(what if name != "draw" else what[:2]),
                      "error": type(error).__name__, "message": str(error)[:200]})
                if name == "fetch":     # nothing that needs this lead can be drawn now
                    todo = [job for job in todo if what not in job[2]]
                    middles = [start for start in middles if what not in mid.window(start)]
                elif name == "series":
                    todo = [job for job in todo if job[0] != "eps"]
                continue
            if name == "fetch":
                ready.add(what)
                received += result
                emit({"event": "ensemble_lead", "cycle": cycle, "lead": what, "mb": round(result/1e6)})
            elif name == "middle":
                emit({"event": "ensemble_middle", "cycle": cycle, "lead": what+3})
            elif name == "series":
                series = "done"
            else:
                output.add(result)
    wanted = {chart for job in jobs(leads) for chart in job[3]}
    complete = leads is None and not failed and wanted <= output.charts.keys() | {chart for chart, _ in output.waiting}
    while output.waiting:
        output.pack()
    output.publish(complete=complete)
    emit({"event": "ensemble_done", "cycle": cycle, "charts": len(output.charts), "wanted": len(wanted), "failed": len(failed),
          "received_gb": round(received/1e9, 2)})
    return not failed and wanted <= output.charts.keys()


class Folder:
    """Stands in for the bucket in a dry run."""

    def __init__(self, root):
        self.root = Path(root)

    def get(self, key):
        r2_keys.check(key, "get")
        return (self.root/key).read_bytes() if (self.root/key).exists() else None

    def put(self, key, body, *, cache_control, content_type="application/json"):
        r2_keys.check(key, "put")
        (self.root/key).parent.mkdir(parents=True, exist_ok=True)
        (self.root/key).write_bytes(body)

    def delete(self, key):
        r2_keys.check(key, "delete")
        (self.root/key).unlink(missing_ok=True)


def run(storage, work, emit, *, now=None, cycle=None, leads=None, minutes=50, pool=None):
    """Returns the exit status."""
    from . import fetch
    now, started = now or datetime.now(timezone.utc), time.monotonic()
    for cycle in [cycle] if cycle else candidate_cycles(now):
        output = Output(storage, cycle, emit)
        if (output.index["cycles"].get(cycle) or {}).get("complete"):
            emit({"event": "ensemble_stored_already", "cycle": cycle})
            return 0
        try:
            fetch.complete(cycle)
        except fetch.NotReady as missing:
            emit({"event": "ensemble_waiting", "cycle": cycle, "detail": str(missing)})
            continue
        folder = Path(work)/cycle
        folder.mkdir(parents=True, exist_ok=True)
        start(folder)
        output.expire(now)
        produced = functools.partial(produce, cycle, output, folder, emit, leads=leads, deadline=started+minutes*60)
        if pool is not None:
            return 0 if produced(pool=pool) else 1
        fetch_maps()
        with ProcessPoolExecutor(WORKERS, mp_context=multiprocessing.get_context("spawn"), initializer=start, initargs=(folder,)) as own:
            return 0 if produced(pool=own) else 1
    return 0
