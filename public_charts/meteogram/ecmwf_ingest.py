"""Single ECMWF 00/12 UTC downloader (12-19, user): fetch each KMA APIHUB Asia gb1 file as soon as it
is published, decode it once and stage the results on R2 (``ecmwf_stage``) for the Meteogram collector
and the chart pipeline, which would otherwise each download the same ~68 MB file.

Files are published one after another from ~5.8 h after the cycle (h0 14:47 KST for 00Z on 12-18, the
last of ~145 within ~2 h), so the job downloads strictly one at a time (three parallel streams collapsed
to 0.1-0.5 MB/s on 12-18), in lead order, waiting ``POLL_SECONDS`` when the next lead is not out yet.
When it is behind (a chart lead is out while an earlier hourly lead is still to fetch) the chart leads go
first and the hourly ones, which only the Meteogram reads, fill the waits (``next_lead``): on 12-24 12Z
APIHUB gave 3.6 MB/s instead of 8-9 and the charts of +162h came 40 min late behind files they do not use.
A run stays up to its time budget (GitHub's per-job limit is generous, the Worker keeps one run waiting
behind the running one); a heartbeat in ``done.json`` tells consumers the ingest is alive.

Hemisphere files (12-22, user): the charts' 0.25 deg nhem files (``stage.NHEM_LEADS``, 11 a cycle, 166 MB)
are fetched here too, each as soon as the Asia file of its lead is staged, in the ~2 min before the next
lead is published. Whatever goes wrong with one never fails or marks an Asia lead: after ``LEAD_ATTEMPTS``
failures it is listed as given up and the chart run downloads it itself, as it did before.

Writes only ``stage/ecmwf/`` keys, never meteogram/index.json, so it needs no lock with the collector.

Connection failures (12-21, user: charts later than the open data): APIHUB often answers with connect
timeouts for minutes. They used to share the quota backoff (60/120/300 s), so one burst cost 5-25 min
(12-20 00Z: h0 waited 05:43-06:10 UTC), and on 12-21 00Z one runner timed out on every request from
06:31 to 07:26 UTC while the next run, on a fresh runner, fetched h150-h360 at once. Now a connection
failure is retried after ``NETWORK_RETRY_SECONDS``; once the cycle has started publishing, failures
lasting ``NETWORK_STUCK_SECONDS`` end the run so the queued run starts on another machine.

"Started publishing" used to mean "a lead is staged", so a cycle blocked from its first lead never left
the runner: on 12-22 12Z every connection failed from 17:37 UTC, h0 came out ~17:47, and the run kept
timing out until the user cancelled it at 18:02; the queued run, on a new runner, staged h0 and h1 40 s
after it started. Now it also counts once ``FIRST_FILE_HOURS`` have passed since the cycle, when h0 is
due; before that a connection gap only waits. The limit is 3 min (user, 12-23): the gaps that ended by
themselves since 12-21 lasted 1-4 min, the one that did not 25+ min, and a new runner costs about a minute.
When APIHUB itself is down every runner fails, so each run that leaves records it in the cycle's
done.json (``handovers``) and the next waits twice as long before leaving (3, 6, 12, then 24 min), until
a lead is staged again. A run leaves only when another ingest run is queued to take over
(``successor_queued``, GitHub API); without one it keeps trying.

Blocked runners (12-24): on 12-23 12Z three runners in a row never connected while another job, on another
runner, and the user's PC did; the doubled wait and a missing queued run held the cycle for 20 min, and the
next runner fetched +123h at once. So a run that has had no HTTP answer at all leaves after
``BLOCKED_RUNNER_SECONDS``, for the first ``QUICK_HANDOVERS`` in a row (the doubling starts after those, for
a real outage), and a run without a successor starts one itself (``start_successor``).

Trickling files (12-25): on 12-24 12Z run 104 got files in 4-10 s and others in 4-8 min, then sat on +174h for
13 min, while the user's PC had it in 8 s. The third attempt of a download was never cut and reported nothing,
so no other runner took over. Now it is cut like the others, and after ``SLOW_ROW`` downloads in a row that
were too slow the run hands over, up to ``SLOW_HANDOVERS`` runs in a row.

No file holds the others (12-25, user): after two hand-overs the third run used to let every last attempt run
on, to its end: on 12-25 00Z nhem h288 took 610 s and nhem h360 549 s with the next files behind them, while a
chart run got h360 with a new request in 22 s. Now a download that was too slow is set aside for
``ASIDE_SECONDS`` and the other files go first (``download``, ``next_lead``). Only a file that stays slow
(``SLOW_TRIES`` downloads, or as many different files in a row) gets more time per request, doubling from
``PATIENCE_SECONDS``, so a server that is slow for everyone still delivers. A hemisphere file too slow
``LEAD_ATTEMPTS`` times is left to the chart run like any other that fails. The numbers come from simulated
cycles (mean delay of the +252..360h charts, before and after): slow runners 4.5 and 1.8 min, a mix of slow
runners and slow files 7.2 and 5.3, only files that stay slow for 15 min on every runner 2.8 and 3.7.
"""
from datetime import datetime, timedelta, timezone
import json
import os
import socket
import tempfile
import time

from .. import ecmwf_stage as stage
from .. import policy, sources as base
from . import ecmwf_kma, sources as mg

START_HOURS = 5.0          # begin polling this long after the cycle (first file ~5.8 h)
GIVE_UP_HOURS = 9.0        # a lead still missing this long after its cycle is marked failed
POLL_SECONDS = 10.0
BACKOFF_SECONDS = (60.0, 120.0, 300.0)   # after a deferred answer (quota 403, 5xx, timeouts)
HEARTBEAT_SECONDS = 120.0
NETWORK_RETRY_SECONDS = 15.0    # after a connect/read timeout or a dropped connection (not quota, not 5xx)
NETWORK_STUCK_SECONDS = 180.0   # connection failures this long once the cycle publishes end the run
NETWORK_STUCK_MAX_SECONDS = 1440.0   # ... doubled after each run past QUICK_HANDOVERS, up to this
BLOCKED_RUNNER_SECONDS = 60.0   # the same limit for a run that never had an HTTP answer
QUICK_HANDOVERS = 5             # runs in a row that may leave the same cycle before the wait doubles
SLOW_ROW = 2                    # downloads in a row (of three attempts each) cut for trickling that end the run
SLOW_HANDOVERS = 2              # runs in a row that may leave for that; the next one stays
ASIDE_SECONDS = 30.0            # other files go before one that was just cut, for this long
SLOW_TRIES = 3                  # downloads cut at apihub_ecmwf.SLOW_AFTER_SECONDS before a file gets more time
PATIENCE_SECONDS = 240.0        # ... then one request of this length (nhem: by its size), doubling each time
PATIENCE_MAX_SECONDS = 600.0    # a run may overrun its 55 min by one download; the job is killed at 70
NORMAL_SECONDS = 60.0           # a download that took this long although it had patience: slow for everyone
FIRST_FILE_HOURS = 5.75         # h0 is out by then (05:47 UTC for 00Z on 12-21 and 12-22)
HOST = "apihub-pub.kma.go.kr"
SLOW_REASON = "kma_ecmwf_SlowTransfer"
LEAD_ATTEMPTS = 3
TRUNCATED_RETRY_SECONDS = 30.0
KEEP_HOURS = 36            # staged cycles older than this are deleted
LOOKBACK_HOURS = 20


def cycles(now):
    """00/12 UTC cycles whose files may be out, newest first, within ``LOOKBACK_HOURS``, without those left to
    the open data (``policy.ECMWF_OPEN_CYCLES``)."""
    latest = (now - timedelta(hours=START_HOURS)).replace(minute=0, second=0, microsecond=0)
    result, current = [], latest
    while current >= now - timedelta(hours=LOOKBACK_HOURS):
        cycle = current.strftime("%Y%m%d%H")
        if current.hour in (0, 12) and cycle not in policy.ECMWF_OPEN_CYCLES:
            result.append(cycle)
        current -= timedelta(hours=1)
    return result


def parse(cycle):
    return datetime.strptime(cycle, "%Y%m%d%H").replace(tzinfo=timezone.utc)


def successor_queued(env=None):
    """True when another ecmwf_ingest run is queued or waiting, False when none is, None when unknown
    (no token or no answer): then the run leaves as before, since the Worker keeps one queued."""
    env = os.environ if env is None else env
    token, repo = env.get("GITHUB_TOKEN"), env.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return None
    import requests
    try:
        for status in ("queued", "waiting", "pending"):
            response = requests.get(f"https://api.github.com/repos/{repo}/actions/workflows/ecmwf_ingest.yml/runs",
                                    params={"status": status, "per_page": 5}, timeout=(5, 10),
                                    headers={"Authorization": f"Bearer {token}",
                                             "Accept": "application/vnd.github+json"})
            if response.status_code != 200:
                return None
            own = env.get("GITHUB_RUN_ID")
            if any(str(run.get("id")) != own for run in response.json().get("workflow_runs", [])):
                return True
        return False
    except (requests.RequestException, ValueError):
        return None


def start_successor(env=None):
    """Queue another ingest run (needs ``actions: write``); True when GitHub accepted it."""
    env = os.environ if env is None else env
    token, repo = env.get("GITHUB_TOKEN"), env.get("GITHUB_REPOSITORY")
    if not token or not repo or env.get("DRY_RUN") == "true":
        return False
    import requests
    try:
        response = requests.post(f"https://api.github.com/repos/{repo}/actions/workflows/ecmwf_ingest.yml/dispatches",
                                 json={"ref": "main", "inputs": {"dry_run": "false"}}, timeout=(5, 10),
                                 headers={"Authorization": f"Bearer {token}",
                                          "Accept": "application/vnd.github+json"})
        return response.status_code in (200, 204)
    except requests.RequestException:
        return False


def stuck_limit(handed, connected):
    """Seconds of connection failures after which a run leaves; ``handed``: runs that left before it."""
    if handed < QUICK_HANDOVERS:
        return NETWORK_STUCK_SECONDS if connected else BLOCKED_RUNNER_SECONDS
    return min(NETWORK_STUCK_SECONDS * 2 ** (handed - QUICK_HANDOVERS), NETWORK_STUCK_MAX_SECONDS)


def network_failure(reason):
    """True for a request that got no HTTP answer at all (``kma_ecmwf_<requests exception>``)."""
    reason = str(reason)
    return reason.startswith("kma_ecmwf_") and not reason.startswith(("kma_ecmwf_http_", "kma_ecmwf_quota"))


def decode_errors():
    """eccodes' error base class: a file cut short raises PrematureEndOfFileError from the decoder."""
    try:
        from gribapi.errors import GribInternalError
    except (ImportError, RuntimeError):   # no eccodes library: nothing can raise it
        return ()
    return (GribInternalError,)


def addresses(host=HOST):
    """The host's resolved addresses, logged with connection failures (a dead address in rotation?)."""
    try:
        return sorted({item[4][0] for item in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
    except OSError:
        return []


class Ingest:
    def __init__(self, storage, files, *, now=lambda: datetime.now(timezone.utc), sleep=time.sleep,
                 clock=time.monotonic, emit=print, upper_leads=(), successor=None, start=None):
        self.storage, self.files, self.now, self.sleep, self.clock = storage, files, now, sleep, clock
        # successor(): True when another ingest run is queued to take over (None: unknown).
        self.successor = successor or successor_queued
        self.start = start or start_successor   # queues one when there is none
        self.emit, self.upper_leads = emit, set(upper_leads)
        self.state = {}      # cycle -> {"leads": set, "failed": set}
        self.attempts = {}
        self.nhem_attempts, self.isen_attempts = {}, {}
        self.last_beat = {}
        self.working = None         # the cycle whose files are being downloaded (``tick``)
        files.tick = self.tick
        self.unpublished = {}       # (cycle, chart lead) -> clock() when it was asked for ahead of its turn
        self.delay, self.deferrals = POLL_SECONDS, 0
        self.network_since = None   # clock() of the first connection failure in a row
        self.connected = False      # APIHUB has answered this run at least once
        self.stuck = False
        self.slow = {}              # (cycle, lead, grid) -> its downloads cut for trickling
        self.aside = {}             # (cycle, lead, grid) -> clock() until which other files go first
        self.slow_row, self.slow_since = [], None   # such downloads since the last complete one, and from when
        self.needed = -1            # patience level the last complete download took (``download``)
        self.stays = False          # runners before this one left for slow files: it keeps the cycle
        self.progress = {}          # cycle -> datetime of the last staged lead
        self.summary = {"staged": 0, "failed": 0, "cycles": [], "nhem": 0, "isen": 0}

    # --- state ------------------------------------------------------------------------------
    def load(self, cycle):
        if cycle not in self.state:
            body = self.storage.get(stage.done_key(cycle))
            record = json.loads(body.decode("utf-8")) if body else {}
            leads = set(record.get("leads", ()))
            # A list written before the ingest collected nhem: the charts fetched those leads themselves.
            given_up = record["nhem_failed"] if "nhem" in record else leads & set(stage.NHEM_LEADS)
            handovers = record.get("handovers") if isinstance(record.get("handovers"), dict) else {}
            # A cycle staged before the isentropic inputs existed has none listed: they are fetched afterwards.
            self.state[cycle] = {"leads": leads, "failed": set(), "nhem": set(record.get("nhem", ())),
                                 "nhem_failed": set(given_up), "handovers": dict(handovers),
                                 "isen": set(record.get("isen", ())), "isen_failed": set(record.get("isen_failed", ()))}
            try:
                self.progress[cycle] = datetime.fromisoformat(record["progress"])
            except (KeyError, TypeError, ValueError):
                pass
        return self.state[cycle]

    def beat(self, cycle, complete=False):
        record = self.state[cycle]
        self.storage.put(stage.done_key(cycle), stage.state_body(cycle, record["leads"], record["failed"],
                                                                  complete, self.now(), self.progress.get(cycle),
                                                                  record["nhem"], record["nhem_failed"],
                                                                  record.get("handovers") or None,
                                                                  *((record["isen"], record["isen_failed"])
                                                                    if stage.isentropic_leads(cycle) else ())),
                         cache_control=stage.FRESH, content_type="application/json")
        self.last_beat[cycle] = self.clock()

    def tick(self):
        """Heartbeat from inside a download. One file can take minutes, and a list older than
        ``stage.FRESH_SECONDS`` reads as a dead ingest: on 12-24 12Z the Meteogram then downloaded 31 of the
        files itself, up to four at once, while this job waited for one."""
        cycle = self.working
        if cycle is None or self.clock() - self.last_beat.get(cycle, -1e9) < HEARTBEAT_SECONDS:
            return
        try:
            self.beat(cycle)
        except Exception as error:   # a heartbeat that could not be written never costs the download
            self.last_beat[cycle] = self.clock()
            self.emit({"event": "ecmwf_ingest_beat_failed", "cycle": cycle, "error": type(error).__name__})

    # --- one file ---------------------------------------------------------------------------
    def download(self, cycle, lead, grid="asia"):
        """``files.get`` that never lets one trickling file hold the others: it is cut and set aside, and gets
        more time only when it, or every file, stays slow."""
        key, asked = (cycle, lead, grid), self.clock()
        level = max(self.needed, max(self.slow.get(key, 0), len(set(self.slow_row))) - SLOW_TRIES)
        self.files.patient = False
        self.files.patience = None if level < 0 else self.patience(level, grid)
        try:
            path = self.files.get(cycle, lead) if grid == "asia" else self.files.get(cycle, lead, grid)
        except base.SourceDeferred as error:
            if str(getattr(error, "reason", error)) == SLOW_REASON:
                self.slow[key] = self.slow.get(key, 0) + 1
                self.aside[key] = self.clock() + ASIDE_SECONDS
                self.slow_since = asked if self.slow_since is None else self.slow_since
                self.slow_row.append(key)
            raise
        self.slow_row, self.slow_since = [], None
        self.needed = level if self.clock() - asked > NORMAL_SECONDS else -1    # slow for the next one too?
        return path

    @staticmethod
    def patience(level, grid):
        """Seconds one request may trickle at this level (0, 1, ...)."""
        from ..apihub_ecmwf import FILE_BYTES
        return min(PATIENCE_SECONDS * 2 ** level * FILE_BYTES[grid] / FILE_BYTES["asia"], PATIENCE_MAX_SECONDS)

    def waits(self, cycle, lead, grid="asia"):
        """A file that was just cut: the others first."""
        return self.aside.get((cycle, lead, grid), self.clock()) > self.clock()

    # --- one lead ---------------------------------------------------------------------------
    def stage_lead(self, cycle, lead):
        """Download, decode and upload one lead; NotReady when KMA has not published it."""
        started = self.clock()
        path = self.download(cycle, lead)
        downloaded = self.clock()
        size = os.path.getsize(path)
        try:
            # The charts first (user 12-21: the charts matter more than the Meteogram).
            chart = self.stage_chart(path, cycle, lead) if stage.chart_lead(lead) else None
            previous = mg.previous_lead("ecmwf", cycle, lead)
            fields = ecmwf_kma.decode(path, lead, previous, meteogram_upper=True,
                                      upper=ecmwf_kma.upper_names(cycle) if lead in self.upper_leads else None)
            blob = stage.pack(stage.crop(fields), cycle, lead)
            self.storage.put(stage.lead_key("mg", cycle, lead), blob, cache_control=stage.IMMUTABLE,
                             content_type="application/octet-stream", max_bytes=stage.MAX_BYTES)
            isentropic = self.stage_isentropic(path, cycle, lead) if lead in stage.isentropic_leads(cycle) else None
        finally:
            os.unlink(path)
        self.emit({"event": "ecmwf_ingest_lead", "cycle": cycle, "lead": lead, "bytes": size,
                   "download_seconds": round(downloaded - started, 1),
                   "process_seconds": round(self.clock() - downloaded, 1), "stage_bytes": len(blob),
                   "chart": chart, "isentropic": isentropic, "published_after_cycle_min": round((self.now() - parse(cycle)).total_seconds() / 60)})

    def stage_chart(self, path, cycle, lead):
        """The chart decode for the Korea diagnostics; a failure here never fails the lead."""
        try:
            from .. import apihub_ecmwf
            fields = apihub_ecmwf.decode(path, "asia", cycle, lead)
            blob = stage.pack(fields, cycle, lead)
            self.storage.put(stage.lead_key("asia", cycle, lead), blob, cache_control=stage.IMMUTABLE,
                             content_type="application/octet-stream", max_bytes=stage.MAX_BYTES)
            return len(blob)
        except Exception as error:
            self.emit({"event": "ecmwf_ingest_chart_skipped", "cycle": cycle, "lead": lead,
                       "error": type(error).__name__, "detail": str(error)[:160]})
            return None

    def stage_isentropic(self, path, cycle, lead):
        """The isentropic charts' inputs; a failure never fails the lead, whose file is fetched again later."""
        try:
            self.state[cycle]["isen"].add(self.put_isentropic(path, cycle, lead)[0])
            return True
        except Exception as error:
            self.emit({"event": "ecmwf_ingest_isen_skipped", "cycle": cycle, "lead": lead,
                       "error": type(error).__name__, "detail": str(error)[:160]})
            return False

    def put_isentropic(self, path, cycle, lead):
        from .. import isentropic
        blob = stage.pack(isentropic.stage_fields(path), cycle, lead)
        self.storage.put(stage.lead_key("isen", cycle, lead), blob, cache_control=stage.IMMUTABLE,
                         content_type="application/octet-stream", max_bytes=stage.MAX_BYTES)
        return lead, len(blob)

    def isen_pending(self, cycle):
        record = self.state[cycle]
        return [lead for lead in stage.isentropic_leads(cycle) if lead in record["leads"]
                and lead not in record["isen"] and lead not in record["isen_failed"]]

    def stage_isen(self, cycle, deadline):
        """Fetch the Asia files again whose isentropic inputs are missing, after every other lead of the cycle."""
        record = self.state[cycle]
        for lead in self.isen_pending(cycle):
            if self.clock() >= deadline:
                return
            started = self.clock()
            self.files.patient, self.files.patience = True, None   # nothing waits behind these files
            try:
                path = self.files.get(cycle, lead)
                try:
                    _, size = self.put_isentropic(path, cycle, lead)
                finally:
                    os.unlink(path)
            except Exception as error:
                reason = str(getattr(error, "reason", error))[:160]
                deferred = isinstance(error, base.NotReady)    # quota, server or connection: ask again next pass
                count = self.isen_attempts[cycle, lead] = self.isen_attempts.get((cycle, lead), 0) + (not deferred)
                self.emit({"event": "ecmwf_ingest_isen_error", "cycle": cycle, "lead": lead, "attempt": count,
                           "error": type(error).__name__, "detail": reason})
                if count >= LEAD_ATTEMPTS:
                    record["isen_failed"].add(lead)
                    self.beat(cycle)
                return
            record["isen"].add(lead)
            self.summary["isen"] += 1
            self.beat(cycle)
            self.emit({"event": "ecmwf_ingest_isen", "cycle": cycle, "lead": lead, "stage_bytes": size,
                       "seconds": round(self.clock() - started, 1)})

    def nhem_pending(self, cycle):
        """The hemisphere files to fetch: those not tried yet, then those cut for trickling, longest ago first."""
        record = self.state[cycle]
        return sorted((lead for lead in stage.NHEM_LEADS if lead in record["leads"]
                       and lead not in record["nhem"] and lead not in record["nhem_failed"]),
                      key=lambda lead: self.aside.get((cycle, lead, "nhem"), float("-inf")))

    def stage_nhem(self, cycle, deadline):
        """Fetch the hemisphere files whose Asia lead is staged; never raises for a failed one."""
        from .. import apihub_ecmwf
        record = self.state[cycle]
        for lead in self.nhem_pending(cycle):
            if self.now() - parse(cycle) > timedelta(hours=GIVE_UP_HOURS):
                self.give_up_nhem(cycle, lead, "late")
                continue
            if self.clock() >= deadline:
                return
            if self.waits(cycle, lead, "nhem") and self.missing(cycle):
                continue
            started = self.clock()
            try:
                path = self.download(cycle, lead, "nhem")
                downloaded = self.clock()
                try:
                    size = os.path.getsize(path)
                    blob = stage.pack(apihub_ecmwf.decode(path, "nhem", cycle, lead), cycle, lead)
                finally:
                    os.unlink(path)
                self.storage.put(stage.lead_key("nhem", cycle, lead), blob, cache_control=stage.IMMUTABLE,
                                 content_type="application/octet-stream", max_bytes=stage.MAX_BYTES)
            except Exception as error:
                if isinstance(error, base.NotReady) and not isinstance(error, base.SourceDeferred):
                    self.aside.clear()
                    return  # published in order, a little after the Asia file: ask again next pass
                reason = str(getattr(error, "reason", error))[:160]
                if reason.startswith(("kma_ecmwf_http_403", "kma_ecmwf_quota")):
                    return  # the daily quota: the Asia leads wait for the reset the same way
                count = self.nhem_attempts[cycle, lead] = self.nhem_attempts.get((cycle, lead), 0) + 1
                self.emit({"event": "ecmwf_ingest_nhem_error", "cycle": cycle, "lead": lead, "attempt": count,
                           "error": type(error).__name__, "detail": reason})
                if count >= LEAD_ATTEMPTS:
                    self.give_up_nhem(cycle, lead, reason)
                return
            record["nhem"].add(lead)
            self.progress[cycle] = self.now()
            self.summary["nhem"] += 1
            self.beat(cycle)
            self.emit({"event": "ecmwf_ingest_nhem", "cycle": cycle, "lead": lead, "bytes": size,
                       "download_seconds": round(downloaded - started, 1),
                       "process_seconds": round(self.clock() - downloaded, 1), "stage_bytes": len(blob)})

    def give_up_nhem(self, cycle, lead, reason):
        self.state[cycle]["nhem_failed"].add(lead)
        self.emit({"event": "ecmwf_ingest_nhem_gave_up", "cycle": cycle, "lead": lead, "reason": reason})
        self.beat(cycle)

    # --- loop -------------------------------------------------------------------------------
    def missing(self, cycle):
        record = self.state[cycle]
        return [lead for lead in mg.leads("ecmwf", cycle)
                if lead not in record["leads"] and lead not in record["failed"]]

    def next_lead(self, cycle, tried):
        """The lead to ask for now, or None: the first missing one, but a published chart lead goes before the
        hourly leads only the Meteogram reads. An unpublished one is asked for again after ``POLL_SECONDS``.
        One that was just cut for trickling comes after the others."""
        missing = [lead for lead in self.missing(cycle) if lead not in tried]
        missing = [lead for lead in missing if not self.waits(cycle, lead)] or missing
        chart = next((lead for lead in missing if stage.chart_lead(lead)), None)
        asked = self.unpublished.get((cycle, chart))
        if chart is not None and (asked is None or self.clock() - asked >= POLL_SECONDS):
            return chart
        return missing[0] if missing else None

    def hand_over(self, cycle, handed, event):
        """Leave the cycle to another runner; False when nobody would take over: this run keeps trying (the
        Worker queues one within 10 min)."""
        queued = self.successor()
        if queued is False and self.start():
            queued = "started"
        if queued is False:
            self.emit({**event, "event": "ecmwf_ingest_network_stuck_staying"})
            return False
        self.stuck = True
        self.state[cycle]["handovers"] = {"count": handed + 1, "at": self.now().isoformat(timespec="seconds")}
        self.beat(cycle)
        self.emit({**event, "event": "ecmwf_ingest_network_stuck", "handovers": handed + 1,
                   "successor_queued": queued})
        return True

    def pass_cycle(self, cycle, deadline):
        """Stage every published lead of ``cycle`` in order; returns True when all are staged or given up."""
        record = self.load(cycle)
        self.working = cycle
        self.stage_nhem(cycle, deadline)
        tried = set()    # leads that failed in this pass: asked for again in the next one
        while (lead := self.next_lead(cycle, tried)) is not None:
            if self.clock() >= deadline:
                return False
            handed = int(record.get("handovers", {}).get("count", 0))
            if handed >= SLOW_HANDOVERS and not self.stays:
                self.stays, self.needed = True, int(record["handovers"].get("level", -1))
            try:
                self.stage_lead(cycle, lead)
            except base.SourceDeferred as error:
                # Quota (HTTP 403), server errors, timeouts: never a lead failure. Stop this pass and wait.
                reason = str(getattr(error, "reason", error))[:80]
                event = {"event": "ecmwf_ingest_deferred", "cycle": cycle, "lead": lead, "reason": reason}
                if reason == SLOW_REASON:
                    # Connected, but the file trickles: on to the next one, or to another runner when they all do.
                    self.connected, self.network_since = True, None
                    self.delay = POLL_SECONDS
                    event.update(failing_seconds=round(self.clock() - self.slow_since),
                                 slow_in_a_row=len(self.slow_row), addresses=addresses())
                    if len(self.slow_row) >= SLOW_ROW and not self.stays and self.hand_over(cycle, handed, event):
                        return False
                    self.emit({**event, "wait_seconds": 0})
                    continue
                if network_failure(reason):
                    # No answer at all: retry soon instead of the quota backoff.
                    self.delay = NETWORK_RETRY_SECONDS
                    if self.network_since is None:
                        self.network_since = self.clock()
                    failing = self.clock() - self.network_since
                    event.update(failing_seconds=round(failing), addresses=addresses())
                    publishing = record["leads"] or self.now() - parse(cycle) >= timedelta(hours=FIRST_FILE_HOURS)
                    limit = stuck_limit(handed, self.connected)
                    if publishing and failing >= limit and self.hand_over(cycle, handed,
                                                                          {**event, "limit_seconds": limit}):
                        return False
                else:
                    # HTTP 403/429/5xx: wait longer each time, so a spent quota costs a few tiny requests.
                    self.connected = True
                    self.network_since = None
                    self.delay = BACKOFF_SECONDS[min(self.deferrals, len(BACKOFF_SECONDS) - 1)]
                    self.deferrals += 1
                    until = getattr(self.files, "blocked_until", None)
                    if until is not None:   # quota spent: nothing to ask before the reset
                        self.delay = max(self.delay, (until - self.now()).total_seconds())
                self.emit({**event, "wait_seconds": self.delay})
                return False
            except base.NotReady:
                self.connected = True
                self.network_since = None
                self.aside.clear()   # nothing newer to fetch meanwhile
                self.delay, self.deferrals = POLL_SECONDS, 0
                if self.now() - parse(cycle) > timedelta(hours=GIVE_UP_HOURS):
                    record["failed"].add(lead)
                    self.emit({"event": "ecmwf_ingest_gave_up", "cycle": cycle, "lead": lead})
                    continue
                if stage.chart_lead(lead) and any(
                        earlier < lead and earlier not in record["leads"] and earlier not in record["failed"]
                        and earlier not in tried for earlier in mg.leads("ecmwf", cycle)):
                    self.unpublished[cycle, lead] = self.clock()   # not behind: an hourly lead's turn
                    continue
                return False  # files are published in order: later leads are not out either
            except (ecmwf_kma.KmaEcmwfError, ValueError, OSError, KeyError, *decode_errors()) as error:
                count = self.attempts[cycle, lead] = self.attempts.get((cycle, lead), 0) + 1
                self.emit({"event": "ecmwf_ingest_error", "cycle": cycle, "lead": lead, "attempt": count,
                           "error": type(error).__name__, "detail": str(error)[:160]})
                if count >= LEAD_ATTEMPTS:
                    record["failed"].add(lead)
                    self.summary["failed"] += 1
                    self.beat(cycle)
                elif isinstance(error, decode_errors()):
                    # A cut file is most likely still being written: ask for this lead again, later.
                    self.delay = TRUNCATED_RETRY_SECONDS
                    return False
                tried.add(lead)
                continue
            self.connected = True
            record["leads"].add(lead)
            if self.needed < 0:
                record["handovers"] = {}    # connected again: the next stuck run waits the shortest time
            else:   # slow for everyone: the next run need not find out again
                record["handovers"] = {"count": max(handed, SLOW_HANDOVERS), "level": self.needed,
                                       "at": self.now().isoformat(timespec="seconds")}
            self.progress[cycle] = self.now()
            self.network_since = None
            self.delay, self.deferrals = POLL_SECONDS, 0
            self.summary["staged"] += 1
            self.beat(cycle)
            if lead in stage.NHEM_LEADS:
                self.stage_nhem(cycle, deadline)
        self.stage_isen(cycle, deadline)
        # A lead that failed in this pass is asked for again before the cycle counts as complete.
        return not (tried - record["failed"] or self.nhem_pending(cycle) or self.isen_pending(cycle))

    def run(self, deadline, order=None):
        order = order or cycles(self.now())
        self.cleanup()
        for cycle in order:
            self.load(cycle)
        pending = [cycle for cycle in order if not self.done(cycle)]
        while pending and self.clock() < deadline and not self.stuck:
            for cycle in list(pending):
                if self.pass_cycle(cycle, deadline):
                    self.beat(cycle, complete=True)
                    pending.remove(cycle)
                    self.emit({"event": "ecmwf_ingest_complete", "cycle": cycle,
                               "leads": len(self.state[cycle]["leads"]), "failed": sorted(self.state[cycle]["failed"])})
                if self.stuck:
                    break
            if not pending or self.clock() >= deadline or self.stuck:
                break
            for cycle in pending:
                if self.clock() - self.last_beat.get(cycle, -1e9) >= HEARTBEAT_SECONDS:
                    self.beat(cycle)
            self.sleep(max(0.0, min(self.delay, deadline - self.clock())))
        self.summary["cycles"] = [{"cycle": cycle, "leads": len(self.state[cycle]["leads"]),
                                   "failed": len(self.state[cycle]["failed"])} for cycle in order]
        if self.stuck:
            # Leave now: the run the Worker keeps queued starts on another runner (another address).
            self.summary["stopped"] = "network_stuck"
        self.emit({"event": "ecmwf_ingest_summary", **self.summary})
        return self.summary

    def done(self, cycle):
        """All leads staged already (a previous run finished the cycle)."""
        record = self.state[cycle]
        return all(lead in record["leads"] for lead in mg.leads("ecmwf", cycle)) and not (
            self.nhem_pending(cycle) or self.isen_pending(cycle))

    def cleanup(self):
        """Delete staged cycles older than KEEP_HOURS (their done.json lists what to remove)."""
        limit = self.now() - timedelta(hours=KEEP_HOURS)
        day = limit.replace(hour=limit.hour // 12 * 12, minute=0, second=0, microsecond=0)
        for step in range(4):
            cycle = (day - timedelta(hours=12 * step)).strftime("%Y%m%d%H")
            body = self.storage.get(stage.done_key(cycle))
            if not body:
                continue
            try:
                record = json.loads(body.decode("utf-8"))
            except ValueError:
                record = {}
            leads = record.get("leads", [])
            for lead in leads:
                for kind in ("mg", "asia"):
                    self.storage.delete(stage.lead_key(kind, cycle, lead))
            for kind in ("nhem", "isen"):
                for lead in record.get(kind, []):
                    self.storage.delete(stage.lead_key(kind, cycle, lead))
            self.storage.delete(stage.done_key(cycle))
            self.emit({"event": "ecmwf_ingest_expired", "cycle": cycle, "leads": len(leads)})
