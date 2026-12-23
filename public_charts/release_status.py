"""Record when KMA publishes the charts the viewer shows straight from KMA.

The viewer's timetable cannot read KMA response headers from the browser, so a background
thread reads the Last-Modified time of each recent run's first and last lead image and keeps
``status/releases.json`` on R2 current. Runs already known to be complete are not asked again.
While a run is being published, ``latest`` holds the furthest lead out so far, found by a binary
search over leads every model publishes (12-hourly, 6-hourly for KIM LDAPS); KMA publishes leads
in order, so a few image requests per run and check are enough. ``latest_at`` is when that lead
appeared (its Last-Modified), so the viewer can tell a slow run that is still advancing from a
stalled one.

Hosts (12-23). Whether an image is out is asked of dmdw.kma.go.kr only: it answers in about 0.15 s
and says 404 at once for a missing chart (the viewer loads from it for the same reason). Until
12-23 every question went to data.kma.go.kr with a 5 s read limit; data.kma.go.kr takes seconds
for a chart nobody has fetched lately, which is every new lead since viewers read dmdw, and a
timeout read as "not out yet": on 12-22 12Z the timetable stopped at KIM RDAPS +96 h and GDAPS
+204 h while KMA had published both runs further. data.kma.go.kr blocks clients that ask too much
(user, 12-23), and dmdw gives no upload time (user's recollection; never trusted here), so
data.kma.go.kr is asked only for the Last-Modified of each run's first and last lead, one request
at a time, backing off after failures (``DataGate``). Until that time is known the run keeps the
time it was seen on dmdw, marked ``first_seen``/``last_seen``, and the measured timetable
(schedule_history) takes only Last-Modified times. ``latest_at`` is when that lead was first seen.
A failed answer (timeout, connection error, 403/429/5xx, redirect) is never read as "not out yet":
it concludes nothing, is logged (``kma_release_requests``), and the lead is asked again at the
next check, which comes every ACTIVE_INTERVAL_SECONDS while a run is being published.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import threading
import time

import requests

from . import r2_keys
from .kma_gate import image_header_valid

STATUS_KEY = r2_keys.STATUS_RELEASES
STATUS_CACHE = "public, max-age=30"
SCHEMA = 1
BASE = "https://data.kma.go.kr/CHT"
MIRROR = "https://dmdw.kma.go.kr/map/data/CHT"
# Seconds between checks, and between rewrites of an unchanged file (the viewer treats a file
# older than 20 minutes as stale and falls back to its own checks).
INTERVAL_SECONDS = 120
ACTIVE_INTERVAL_SECONDS = 60
STAMP_RETRY_SECONDS = 600
# At most this many dmdw questions per check, and these many at once.
MIRROR_MAX_PER_CHECK = 40
REFRESH_SECONDS = 600
LOOKBACK_HOURS = 36
# KMA's earliest chart arrives about 3 h after the cycle time.
MIN_AGE_HOURS = 2
PROBE_WORKERS = 2
# model: (KMA folder, file name, {cycle hour: (first lead, last lead)}, progress step). The leads
# are the ones the viewer shows from KMA: UKUM 156/168 h and ECMWF 252-360 h come from R2 instead.
# The progress step divides every lead KMA publishes for that chart, so each probed lead exists.
STREAMS = {
    "kim_gdps": ("KIMG", "kim_gdps_erly_asia_gph500_ft06_pa4_s{hour:03}_{cycle}.png",
                 {0: (0, 288), 6: (0, 84), 12: (0, 288), 18: (0, 84)}, 12),
    "kim_rdps": ("KIMR1", "kim_rdps_erly_asia_gph500_s{hour:03}_{cycle}.png",
                 {0: (0, 120), 6: (0, 72), 12: (0, 120), 18: (0, 72)}, 12),
    "kim_ldps": ("KIML", "kim_ldps_erly_hkor_gph500_s{hour:03}_{cycle}.png",
                 {0: (0, 48), 6: (0, 48), 12: (0, 48), 18: (0, 48)}, 6),
    "ukmo": ("GDPS", "ukum_erly_asia_gph500_s{hour:03}_{cycle}.png", {0: (0, 144), 12: (0, 144)}, 12),
    "ecmwf": ("ECMW", "ecmw_lc40_asia_gph500_s{hour:03}_{cycle}.gif", {0: (0, 240), 12: (0, 240)}, 12),
}


def utcnow():
    return datetime.now(timezone.utc)


def image_url(model, cycle, hour):
    folder, template, *_ = STREAMS[model]
    return f"{BASE}/{folder}/{cycle[:6]}/{cycle[6:8]}/{template.format(hour=hour, cycle=cycle)}"


class ProbeFailed(Exception):
    """No answer either way (not "missing"): the image may well be out. ``reasons`` like "dmdw:http429"."""

    def __init__(self, reasons):
        super().__init__(", ".join(reasons))
        self.reasons = list(reasons)


MISSING_STATUS = {404, 410}


def ask(url, *, session=requests, timeout=(3, 5)):
    """("ok", Last-Modified or None) | ("missing", None) | ("failed", reason) from one host."""
    started = time.monotonic()
    try:
        with session.get(url, headers={"Range": "bytes=0-63", "User-Agent": "CDS-KMA-release-times/1.0"},
                         stream=True, timeout=timeout, allow_redirects=False) as response:
            status = response.status_code
            if status in MISSING_STATUS:
                return "missing", None
            if status not in (200, 206):
                return "failed", f"http{status}"
            if not image_header_valid(response.raw.read(64)):
                return "missing", None   # KMA answers a missing chart with a page on some paths
            value = response.headers.get("Last-Modified")
    except requests.Timeout:
        return "failed", f"timeout{time.monotonic() - started:.0f}s"
    except requests.RequestException as error:
        return "failed", type(error).__name__
    try:
        moment = parsedate_to_datetime(value) if value else None
    except (TypeError, ValueError):
        moment = None
    return "ok", moment.astimezone(timezone.utc).isoformat() if moment else None


def mirror_url(url):
    return MIRROR + url[len(BASE):] if url.startswith(BASE + "/") else url


class Counter:
    """Requests per host and outcome, reported once per check."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        with self.lock:
            counts, self.counts = getattr(self, "counts", {}), {}
        return counts

    def add(self, host, outcome):
        with self.lock:
            bucket = self.counts.setdefault(host, {})
            bucket[outcome] = bucket.get(outcome, 0) + 1

    def total(self, host):
        with self.lock:
            return sum(self.counts.get(host, {}).values())


class DataGate:
    """data.kma.go.kr: one request at a time, and after N failures in a row none for 2**N minutes
    (at most 30), so a slow or blocking server is not asked harder."""

    def __init__(self, *, clock=time.monotonic):
        self.lock = threading.Lock()
        self.clock, self.failures, self.until = clock, 0, 0.

    def __call__(self, request):
        with self.lock:
            if self.clock() < self.until:
                return "failed", "backoff"
            outcome, value = request()
            if outcome == "failed":
                self.failures += 1
                self.until = self.clock() + min(30, 2 ** self.failures) * 60
            else:
                self.failures, self.until = 0, 0.
            return outcome, value


class Prober:
    """``exists(url)``: dmdw only. ``upload_time(url)``: data.kma.go.kr Last-Modified, gated."""

    def __init__(self, *, session=requests, now=utcnow, counter=None, gate=None):
        self.session, self.now = session, now
        self.counter = counter or Counter()
        self.gate = gate or DataGate()

    def exists(self, url):
        """Time first seen (now) when dmdw has the image, None when it has not; ProbeFailed otherwise."""
        if self.counter.total("dmdw") >= MIRROR_MAX_PER_CHECK:
            raise ProbeFailed(["dmdw:limit"])
        outcome, value = ask(mirror_url(url), session=self.session, timeout=(3, 5))
        self.counter.add("dmdw", outcome if outcome != "failed" else value)
        if outcome == "ok":
            return self.now().isoformat()
        if outcome == "missing":
            return None
        raise ProbeFailed([f"dmdw:{value}"])

    def upload_time(self, url):
        """The image's Last-Modified on data.kma.go.kr, or None when it cannot be had now."""
        outcome, value = self.gate(lambda: ask(url, session=self.session, timeout=(3, 15)))
        self.counter.add("data", outcome if outcome != "failed" else value)
        return value if outcome == "ok" else None


def recent_runs(now, *, lookback_hours=LOOKBACK_HOURS, min_age_hours=MIN_AGE_HOURS):
    """(run key, model, cycle, first, last) for each stream's cycles old enough to have started."""
    start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=lookback_hours)
    result = []
    for model, (_, _, cycles, _) in STREAMS.items():
        moment = start
        while moment <= now - timedelta(hours=min_age_hours):
            if moment.hour in cycles:
                cycle = moment.strftime("%Y%m%d%H")
                first, last = cycles[moment.hour]
                result.append((f"{model}/{cycle}", model, cycle, first, last))
            moment += timedelta(hours=1)
    return result


class ReleaseStatus:
    def __init__(self, client, *, probe=None, stamp=None, wall=utcnow, clock=time.monotonic, emit=None,
                 interval=INTERVAL_SECONDS, refresh=REFRESH_SECONDS, history=None, prober=None):
        """``probe(url)``: time first seen or None (ProbeFailed when unknown); ``stamp(url)``: the
        upload time (Last-Modified) or None. Both default to a Prober (dmdw, then data.kma.go.kr)."""
        self.prober = prober or (Prober() if probe is None or stamp is None else None)
        self.probe = probe or self.prober.exists
        self.stamp = stamp or self.prober.upload_time
        self.client, self.wall, self.clock = client, wall, clock
        # schedule_history.ScheduleHistory: the KMA runs' first/last times feed the measured
        # timetable, saved with this file (same cadence, same thread).
        self.history = history
        self.emit = emit or (lambda item: print(json.dumps(item), flush=True))
        self.interval, self.refresh = interval, refresh
        self.runs = {}
        self.stamp_due = 0.
        self.last_write = None
        self.stop = threading.Event()
        self.thread = None

    @classmethod
    def from_env(cls, env=None, **kwargs):
        from . import r2
        return cls(r2.client_from_env(env), **kwargs)

    def load(self):
        """Start from the published file so finished runs are not asked again after a restart."""
        payload = self.client.get(STATUS_KEY)
        if not payload:
            return
        status = json.loads(payload)
        if status.get("schema") != SCHEMA or not isinstance(status.get("runs"), dict):
            return
        known = {key for key, *_ in recent_runs(self.wall())}
        for key, entry in status["runs"].items():
            if key in known and isinstance(entry, dict):
                self.runs[key] = {name: entry[name] for name in ("first", "last", "latest", "latest_at", "leads",
                                                                 "first_seen", "last_seen") if name in entry}
        # The run before this one may have written the file minutes ago: rewrite it on a change or when
        # it is due, not once more because this process is new.
        try:
            age = (self.wall() - datetime.fromisoformat(status["generated_at"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            return
        if 0 <= age < self.refresh:
            self.last_write = self.clock() - age

    def check(self):
        """Ask KMA about every unfinished recent run; return True when anything changed."""
        runs = recent_runs(self.wall())
        known = {key for key, *_ in runs}
        changed = any(key not in known for key in self.runs)
        self.runs = {key: entry for key, entry in self.runs.items() if key in known}
        pending = [run for run in runs if not self.runs.get(run[0], {}).get("last")]
        # Runs whose first/last time is still the moment seen on dmdw: ask data.kma.go.kr again, at most
        # every STAMP_RETRY_SECONDS, so a lead data.kma.go.kr does not have yet is not asked every check.
        retry_stamps = self.clock() >= self.stamp_due
        if retry_stamps:
            self.stamp_due = self.clock() + STAMP_RETRY_SECONDS
        unstamped = [run for run in runs if retry_stamps and run not in pending and
                     (self.runs.get(run[0], {}).get("first_seen") or self.runs.get(run[0], {}).get("last_seen"))]
        failures = []

        def seen(url):
            try:
                return self.probe(url)
            except ProbeFailed as error:
                # Concludes nothing: the lead is unknown and asked again at the next check.
                failures.extend(error.reasons)
                return None

        def timed(entry, kind, url, observed):
            moment = self.stamp(url)
            if moment:
                entry[kind] = moment
                entry.pop(f"{kind}_seen", None)
            elif not entry.get(kind) or entry.get(f"{kind}_seen"):
                entry[kind], entry[f"{kind}_seen"] = entry.get(kind) or observed, True

        def ask_run(run):
            key, model, cycle, first, last = run
            entry = dict(self.runs.get(key, {}))
            retry = [kind for kind in ("first", "last") if retry_stamps and entry.get(f"{kind}_seen")]
            if not entry.get("last"):
                finished = seen(image_url(model, cycle, last))
                if finished:
                    timed(entry, "last", image_url(model, cycle, last), finished)
                    entry.pop("latest", None)
                    entry.pop("latest_at", None)
            if not entry.get("first"):
                started = seen(image_url(model, cycle, first))
                if started:
                    timed(entry, "first", image_url(model, cycle, first), started)
            for kind, hour in (("first", first), ("last", last)):
                if kind in retry and entry.get(f"{kind}_seen"):
                    timed(entry, kind, image_url(model, cycle, hour), entry[kind])
            if entry.get("first") and not entry.get("last"):
                known = entry.get("latest", first)
                known_at = entry.get("latest_at") if "latest" in entry else entry["first"]
                entry["latest"], entry["latest_at"] = self.latest_lead(model, cycle, first, last, known, known_at,
                                                                       probe=seen)
            if entry:
                entry["leads"] = [first, last]
            return key, entry

        if self.prober:
            self.prober.counter.reset()
        with ThreadPoolExecutor(max_workers=PROBE_WORKERS, thread_name_prefix="kma-release-times") as pool:
            for key, entry in pool.map(ask_run, pending + unstamped):
                if entry and entry != self.runs.get(key):
                    self.runs[key] = entry
                    changed = True
        report = self.prober.counter.reset() if self.prober else {}
        if report or failures:
            self.emit({"event": "kma_release_requests", "requests": report,
                       **({"failures": len(failures)} if failures else {})})
        return changed

    def active(self):
        """True while a recent run has started but not finished (KMA is publishing it)."""
        return any(entry.get("first") and not entry.get("last") for entry in self.runs.values())

    def latest_lead(self, model, cycle, first, last, known, known_at, *, probe=None):
        """(hour, time first seen) of the furthest lead out, searching only above ``known``.

        ``probe`` answers None both for a missing lead and for one that did not answer, so a lead
        that did not answer only ends this search early: the next check asks again from ``known``."""
        probe = probe or self.probe
        step = STREAMS[model][3]
        rungs = sorted({known} | {hour for hour in range(first, last, step) if hour > known})
        low, high, found_at = 0, len(rungs) - 1, known_at
        while low < high:
            middle = (low + high + 1) // 2
            moment = probe(image_url(model, cycle, rungs[middle]))
            if moment:
                # low only ever moves to a lead that answered, so this is rungs[low]'s time.
                low, found_at = middle, moment
            else:
                high = middle - 1
        return rungs[low], found_at

    def write(self):
        body = json.dumps({"schema": SCHEMA, "generated_at": self.wall().isoformat(),
                           "runs": dict(sorted(self.runs.items()))},
                          separators=(",", ":"), sort_keys=True).encode()
        self.client.put(STATUS_KEY, body, cache_control=STATUS_CACHE)
        self.last_write = self.clock()
        self.emit({"event": "kma_release_status_published", "runs": len(self.runs),
                   "complete": sum(1 for entry in self.runs.values() if entry.get("last")), "bytes": len(body)})
        if self.history is not None:
            for key, entry in self.runs.items():
                model, cycle = key.split("/")
                first, last = entry.get("leads") or STREAMS[model][2][int(cycle[8:])]
                for kind in ("first", "last"):
                    # Only KMA's own upload time feeds the measured timetable, not when we saw it.
                    if entry.get(kind) and not entry.get(f"{kind}_seen"):
                        self.history.note(model, cycle, first, last, "kma", kind, entry[kind])
            try:
                self.history.save()
            except Exception as error:   # the timetable falls back to its built-in windows
                self.emit({"event": "schedule_history_failed", "error": type(error).__name__,
                           "message": str(error)[:200]})

    def tick(self):
        changed = self.check()
        if changed or self.last_write is None or self.clock() - self.last_write >= self.refresh:
            self.write()

    def _loop(self):
        try:
            self.load()
        except Exception as error:
            self.emit({"event": "kma_release_status_failed", "stage": "load", "error": type(error).__name__})
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception as error:
                self.emit({"event": "kma_release_status_failed", "stage": "tick", "error": type(error).__name__,
                           "message": str(error)[:200]})
            self.stop.wait(min(self.interval, ACTIVE_INTERVAL_SECONDS) if self.active() else self.interval)

    def start(self):
        self.thread = threading.Thread(target=self._loop, name="kma-release-status", daemon=True)
        self.thread.start()
        return self

    def close(self, timeout=15):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=timeout)
