"""Bounded renderer processes; only the caller owns Drive and Git publication."""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from contextlib import ExitStack
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import gc
import faulthandler
from functools import wraps
import multiprocessing
import os
from pathlib import Path
import shutil
import signal
import statistics
import sys
import time
import traceback
from queue import Queue, Empty, Full
from threading import Event, Thread, RLock
from urllib.parse import urlsplit

from . import apihub_ecmwf, policy
from .resources import WorkerMemoryBudget, trim_memory
from . import input_cache

_EVENTS = _CANCELLED = None
_TASK_FLAGS = None
_TASK_SLOT = None
# A task running this long is reported by the coordinator. Workers no longer dump their own
# stacks from a watchdog thread: walking a busy renderer's frames crashed it (runs 355, 415).
SLOW_TASK_SECONDS = 180
# A worker that dies takes its pool down; rebuild the pool this many times per run.
MAX_POOL_RESTARTS = 2
# Any source server can slow down. On 2026-12-02 12Z DWD's fell to tens of KB/s with ~320 ICON
# read timeouts (3 the day before). An ICON render then stopped in its surface phase while
# fetching earlier steps, held a render worker for 1-7 minutes and retried: run 1248 lost 29
# render-worker minutes this way while GFS and AIGFS leads waited 10-25 minutes. Every model
# therefore fetches its surface and earlier-step inputs on a prepare worker, and a render worker
# is claimed only once all inputs are local. UKMO's own pipeline gathers its inputs in the render.
SURFACE_PREFETCH_EXCLUDED = frozenset({"ukmo"})
# Charts start as soon as their own inputs are in (12-21, user). The upper-air charts need only the
# lead's base fields, so a prepare worker waits at most this long for the surface inputs (earlier
# steps, the Korea diagnostics chain) before it hands the lead over for its upper-air charts; the
# surface fetch goes on in the background and the lead comes back for the rest after
# SURFACE_RETRY_SECONDS. On 2026-12-21 00Z ECMWF h252 had its base at 16:11 KST but waited for the
# h240 step (42 min) and published at 17:03. The second prepare of a lead waits for everything, so a
# render worker still only ever draws from local inputs. Typical surface prefetch: ICON 9-14 s,
# ECMWF APIHUB 15-125 s (12-21 logs).
SURFACE_WAIT_SECONDS = 20.0
SURFACE_RETRY_SECONDS = 10.0
SURFACE_DEFERRED_MARKER = "surface-deferred"
# A model whose prepare is taking, or last took, longer than this, or last hit a transient source
# error, leaves the last free prepare worker to a quicker model that has a lead waiting. Median
# prepare times with surface and window inputs (2026-12-01/02 logs): GFS/AIGFS/AIFS ~10 s (p90
# ~30 s), CMC ~12 s, UKMO ~30-40 s, ICON ~85 s and 3 minutes or more on DWD's slow day, so ICON
# usually leaves that worker to the others. A fixed bound, not each model's usual time: usual
# times vary too much (GFS fell to 0.7 MB/s on a normal day, ICON's normal 1.1 MB/s was 0.5 on
# the slow one) to tell a slow server apart reliably, and a model judged slow only gives up the
# last worker while others wait, never its own leads.
SLOW_PREPARE_SECONDS = 60
# A slow model stops stepping aside once one of its operational leads has waited this long after
# discovery. On 2026-12-03 the four render slots stayed full for 45 minutes, so the last prepare
# worker was the only one ever free and ICON 12Z (all inputs seen at 16:12) got no lead after 16:37.
YIELD_LIMIT_SECONDS = 600
# Recent successful leads per pool and model that show whether one pool is clearly slower than the other.
FRONT_WINDOW = 6
FRONT_SAMPLES = 3
# A pool works from the tail once the other one's median lead time is under FRONT_MARGIN of its own, and goes
# back to the front when that share reaches FRONT_RELEASE.
FRONT_MARGIN = 0.75
FRONT_RELEASE = 0.9
# Source errors that say this runner could not fetch an input that is there, in the time it had.
TRANSFER_REASONS = frozenset({"source_transfer_budget","source_mirrors_transient"})
# Recent helper leads of a model that show how long it takes, before a lead is handed over to it.
HANDOVER_SAMPLES = 2
# A lead handed over to the helper is left to it this long; then the GitHub runner may take it again.
HANDOVER_SECONDS = 120
SOURCE_DELAY_ERRORS = frozenset({"SourceDeferred", "DiagnosticDeferred"})


def prepare_was_slow(seconds, error):
    """A prepare that ran long, or stopped on a transient source error or a work budget."""
    return seconds > SLOW_PREPARE_SECONDS or bool(error) and error.get("type") in SOURCE_DELAY_ERRORS


def last_worker_yielders(running, slow_sources, prepare_workers, now):
    """Models that leave the last free prepare worker to a quicker one.

    running: (model, started_at) of every prepare in flight.
    """
    if prepare_workers < 2 or prepare_workers - len(running) != 1:
        return frozenset()
    return frozenset(slow_sources) | {model for model,started in running if now-started > SLOW_PREPARE_SECONDS}


def child_path(root, *parts):
    root = Path(root).resolve()
    target = root.joinpath(*parts)
    if target.is_symlink() or not target.resolve().is_relative_to(root) or target.resolve() == root:
        raise ValueError("Unsafe renderer scratch path")
    return target


def cleanup_raw(work):
    root = child_path(work, "raw-cache")
    for name in ("grib-cache", "fields", "extended-fields", "ukmo-native", "images"):
        target = child_path(root, name)
        if target.exists():
            shutil.rmtree(target)


def model_workspace(work, model):
    if model not in policy.RETENTION:
        raise ValueError("Unknown renderer model")
    return child_path(work, "render-workers", model)


def check_task_cancelled():
    if ((_CANCELLED is not None and _CANCELLED.is_set()) or
            _TASK_FLAGS is not None and _TASK_SLOT is not None and _TASK_FLAGS[_TASK_SLOT]):
        from .sources import SourceDeferred
        raise SourceDeferred("task_revoked")


def release_memory():
    """Hand freed heap back to the OS between tasks.

    Render processes live for the whole run. glibc keeps freed arrays in its heap, so a worker
    that rendered a UKMO lead stayed near 1.6 GiB while it then rendered 550 MiB AIFS leads,
    and the memory budget learned those inflated peaks. malloc_trim returns the free pages.
    """
    gc.collect()
    return trim_memory()


def invoke_task(slot, function, *args):
    global _TASK_SLOT
    _TASK_SLOT=slot
    try:
        return function(*args)
    finally:
        _TASK_SLOT=None
        release_memory()


def initialize_renderer(events=None, cancelled=None, task_flags=None, work=None):
    global _EVENTS, _CANCELLED, _TASK_FLAGS
    _EVENTS, _CANCELLED = events, cancelled
    _TASK_FLAGS=task_flags
    from . import sources
    sources.check_cancelled=check_task_cancelled
    if events is not None:
        events.cancel_join_thread()
    # Print the crashing thread's stack if a native library kills the worker.
    faulthandler.enable(all_threads=False)
    for name in list(os.environ):
        if name.startswith(("PUBLIC_CHARTS_DRIVE_", "PUBLIC_CHARTS_DRIVE2_", "PUBLIC_CHARTS_ICON_DRIVE_")) or name in {"GH_TOKEN", "GITHUB_TOKEN", "ACTIONS_RUNTIME_TOKEN"}:
            os.environ.pop(name, None)
    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[name] = "1"
    from . import grib_stage
    grib_stage.spool_from_env()     # the compute helper only
    if work is not None:
        os.environ["PUBLIC_CHARTS_FIELD_CACHE_DIR"] = str(child_path(input_cache.storage_work(work),"raw-cache","partial-fields"))
        # One decoded APIHUB ECMWF cache for every lead on this machine (apihub_ecmwf.SHARED_ENV).
        # One interpolation of each 6 h window, too.
        from . import ai3h
        os.environ[ai3h.SHARED_ENV] = str(child_path(input_cache.storage_work(work),"raw-cache","ai3h"))
        from .apihub_ecmwf import SHARED_ENV
        os.environ[SHARED_ENV] = str(child_path(input_cache.storage_work(work),"raw-cache","apihub-ecmwf"))
    if os.environ.get("MPLCONFIGDIR"):
        os.environ["MPLCONFIGDIR"] = str(Path(os.environ["MPLCONFIGDIR"]) / str(os.getpid()))


def lead_workspace(work, target):
    return child_path(model_workspace(work, target["model"]), "leads", target["cycle"], f'{target["hour"]:03}')


def cleanup_staging(work, models):
    for model in models:
        for name in ("staged", "leads"):
            scratch = child_path(model_workspace(work, model), name)
            if scratch.exists():
                shutil.rmtree(scratch)


def input_status(info):
    modified = []
    for source in info.get("sources", []):
        try:
            stamp = parsedate_to_datetime(source.get("last_modified") or "")
            if stamp.tzinfo is not None:
                modified.append(stamp.astimezone(timezone.utc))
        except (ValueError, TypeError, OverflowError):
            pass
    return {"observed_at": info["observed_at"], "seconds": info.get("seconds", 0),
            "source_last_modified_at": max(modified).isoformat() if modified else None}


def error_record(exception):
    from .sources import NotReady
    error = {"type": type(exception).__name__, "pending": isinstance(exception, NotReady)}
    if getattr(exception,"reason",None):
        error["reason"] = exception.reason
    if not error["pending"]:
        frames = traceback.extract_tb(exception.__traceback__)
        error["location"] = [{"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
                             for frame in frames if Path(frame.filename).parent.name == "public_charts"][-3:]
        response = getattr(exception, "response", None)
        if response is not None:
            error.update(http_status=response.status_code, source_host=urlsplit(response.url or "").hostname)
    return error


def report_worker(phase, target):
    if _EVENTS is None:
        return
    while _CANCELLED is None or not _CANCELLED.is_set():
        try:
            _EVENTS.put(("worker",target,{"phase":phase,"pid":os.getpid()}),timeout=.2)
            return
        except Full:
            pass
    raise RuntimeError("Chart calculation stopped")


def prepare_lead(target, work):
    """Bounded disk-backed lookahead; no image allocation or Drive credentials."""
    from .sources import NotReady, collect, korea_grid
    from .producer import prefetch_surface
    from . import grib_stage
    grib_stage.recorder_from_env()  # charts -> meteogram stage (12-21); None without R2 or with GRIB_STAGE=off
    root = child_path(lead_workspace(work, target), "raw-cache")
    report_worker("prepare",target)
    started = time.monotonic()
    surface_started = None
    try:
        restored=input_cache.restore(work,target,root)
        korea_staged = policy.korea_staged(target["model"], target["cycle"], target["hour"])
        if korea_staged:
            from .apihub_ecmwf import stage_only
            stage_only(root)
            if korea_grid(target["model"], target["cycle"], root) is None:
                raise NotReady("ECMWF Korea charts need the APIHUB cycle")
        arrays, metadata, statistics = collect(target["model"], target["cycle"], target["hour"], root,
                                                include_precipitation=False,
                                                upper_level=300 if "gph300" in policy.products(target["cycle"]) else 200,
                                                deadline=started+180, grid="asia" if korea_staged else None)
        if not korea_staged and korea_grid(target["model"], target["cycle"], root):
            try:
                # An APIHUB ECMWF Korea map is drawn from the 0.1 deg asia file (producer.korea_fields): read
                # it here too. A lead the ECMWF ingest is still staging is read again by the render.
                collect(target["model"], target["cycle"], target["hour"], root, include_precipitation=False,
                        upper_level=300 if "gph300" in policy.products(target["cycle"]) else 200,
                        deadline=started+180, grid="asia")
            except NotReady:
                pass
        input_cache.save(work,target,root)
        status = input_status({"observed_at": datetime.now(timezone.utc).isoformat(),
                               "seconds": round(time.monotonic() - started, 3),
                               "sources": metadata.get("sources", [])})
        surface_pending = None
        if target["model"] not in SURFACE_PREFETCH_EXCLUDED:
            surface_started = time.monotonic()
            marker = child_path(lead_workspace(work, target), SURFACE_DEFERRED_MARKER)
            surface_pending = prefetch_or_defer(
                lambda: prefetch_surface(target["model"], target["cycle"], target["hour"], root, arrays,
                                         child_path(input_cache.storage_work(work), "raw-cache", "checkpoints")),
                None if marker.exists() else SURFACE_WAIT_SECONDS)
            if surface_pending is not None:
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(surface_pending, encoding="utf-8")
        del arrays
        result = {"error": None, "inputs": status, "pid":os.getpid(), "requests": statistics.get("requests", 0),
                  "bytes": statistics.get("bytes", 0),"reused_prepared":restored,
                  "field_cache_hits":statistics.get("field_cache_hits",0)}
        if surface_pending is not None:
            result["surface_pending"] = surface_pending
        if surface_started is not None:
            result["surface_seconds"] = round(time.monotonic() - surface_started, 3)
        return result
    except Exception as exception:
        error = error_record(exception)
        if surface_started is not None and error["pending"]:
            # Upper-air inputs are ready; only this lead's surface inputs wait, as after a render.
            error["phase"] = "surface"
        return {"error": error,"pid":os.getpid()}
    finally:
        grib_stage.flush()  # uploads in a background thread; never delays the lead
        gc.collect()


def prepare_isentropic(target, work):
    """Lookahead of a lead that lacks only its isentropic charts: their staged inputs, nothing else."""
    from .isentropic import staged_inputs
    report_worker("prepare",target)
    started = time.monotonic()
    try:
        staged_inputs(target["cycle"], target["hour"], child_path(lead_workspace(work, target), "raw-cache"))
        return {"error": None, "pid":os.getpid(), "requests": 1, "bytes": 0, "field_cache_hits": 0,
                "reused_prepared": True,    # too small to say how much memory a full preparation takes
                "inputs": {"observed_at": datetime.now(timezone.utc).isoformat(), "source_last_modified_at": None,
                           "seconds": round(time.monotonic() - started, 3)}}
    except Exception as exception:
        error = error_record(exception)
        if error["pending"]:
            error["phase"] = "surface"
        return {"error": error,"pid":os.getpid()}


def prefetch_or_defer(fetch, wait_seconds):
    """Run ``fetch`` (a lead's surface prefetch). Returns None once it is done; a reason when the
    upper-air charts should go ahead without it: policy.SURFACE_LOADING after ``wait_seconds`` (the fetch
    goes on in a background thread and fills the same caches), or the reason of a pending
    (NotReady) error. ``wait_seconds`` None waits for the end and raises as before."""
    from .sources import NotReady
    if wait_seconds is None:
        fetch()
        return None
    outcome = {}

    def run():
        try:
            fetch()
        except BaseException as exception:   # kept for the caller; a late background error is dropped
            outcome["error"] = exception
        finally:
            outcome["done"] = True

    worker = Thread(target=run, name="chart-surface-prefetch", daemon=True)
    worker.start()
    worker.join(wait_seconds)
    if not outcome.get("done"):
        return policy.SURFACE_LOADING
    error = outcome.get("error")
    if error is None:
        return None
    if isinstance(error, NotReady):
        return getattr(error, "reason", None) or "surface_not_ready"
    raise error


def hand_over(target, raw, staged):
    """The interpolation (ai3h) the weekly guidance needs from this lead, kept beside the images: a process
    without R2 access sends both to the coordinator."""
    from . import ai3h
    found = ai3h.hand_over(raw/"grib-cache", target["model"], target["cycle"], target["hour"])
    if found is None:
        return None
    path = child_path(staged, "interpolation.npz")
    shutil.copyfile(found[1], path)
    return {"hour": found[0], "path": str(path)}


def stage_lead(target, work, existing, force=False, raw_override=None, renderer=None, preparation=None):
    """Keep validated WebPs until the coordinator uploads them; never write Drive."""
    from .producer import produce_lead
    from .sources import NotReady
    from . import grib_stage
    grib_stage.recorder_from_env()

    model, cycle, hour = target["model"], target["cycle"], target["hour"]
    expected = policy.expected_keys(model, cycle, hour)
    model_root = model_workspace(work, model)
    workspace = lead_workspace(work, target) if not raw_override else model_root
    raw = Path(raw_override) if raw_override else child_path(workspace, "raw-cache")
    checkpoints = (Path(raw_override) / "checkpoints" if raw_override else
                   child_path(input_cache.storage_work(work), "raw-cache", "checkpoints"))
    staged = child_path(model_root, "staged", cycle, f"{hour:03}")
    staged.mkdir(parents=True, exist_ok=True)
    artifacts = []
    report_worker("render",target)
    started = time.monotonic()
    inputs = {}

    def send(kind, payload):
        if _EVENTS is None:
            return
        while _CANCELLED is None or not _CANCELLED.is_set():
            check_task_cancelled()
            try:
                _EVENTS.put((kind, target, payload), timeout=.2)
                return
            except Full:
                pass
        raise RuntimeError("Chart publication stopped")

    def progress(phase, info):
        if phase not in {"base", "surface", "window", "total"}:
            send("diagnostic", {"event": phase, **info})
            return
        status = preparation["inputs"] if phase == "base" and preparation else input_status(info)
        inputs[phase] = status
        send("inputs", {"phase": phase, **status})

    def emit(product, domain, path, alias_of=None, coarse=False):
        if policy.key(model, cycle, hour, product, domain) not in expected:
            raise ValueError("Unexpected staged product")
        phase = ("base" if product in policy.products(cycle) else "total" if product.startswith("acrain")
                 else "window" if product.startswith("acptot") or product == "surfce" and domain == "hkor" and policy.winter(model,cycle)
                 else "surface")
        artifact = {"product": product, "domain": domain, "alias_of": alias_of, **({"coarse": True} if coarse else {}),
                    "created_at": datetime.now(timezone.utc).isoformat(), **inputs.get(phase, {})}
        if alias_of:
            artifact["path"] = None
        else:
            source = Path(path)
            destination = child_path(staged, source.name)
            if source.suffix != ".webp" or source.is_symlink():
                raise ValueError("Unexpected staged image")
            shutil.copyfile(source, destination)
            artifact["path"] = str(destination)
        artifacts.append(artifact)
        send("artifact", artifact)

    result, error, handed, fields = {}, None, None, None
    try:
        kwargs = {"force": force, "checkpoint_root": checkpoints}
        if renderer is None:
            kwargs["progress"] = progress
            if preparation and preparation.get("surface_pending"):
                # The prepare worker is still fetching the surface inputs: draw the upper-air charts now.
                kwargs["with_surface"] = False
        result = (renderer or produce_lead)(model, cycle, hour, raw, set(existing), emit, **kwargs)
        if result.get("pending") and not result.get("complete"):
            error = {"type": "NotReady", "pending": True, "phase": "surface"}
            if result.get("pending_reason"):
                error["reason"] = result["pending_reason"]
            if kwargs.get("with_surface") is False:
                # Why the surface was left out: still loading, or a source not out yet (usual retry).
                error["reason"] = preparation["surface_pending"]
    except Exception as exception:
        error = error_record(exception)
    finally:
        grib_stage.flush()
        if grib_stage.RECORDER is None:
            handed = hand_over(target, raw, staged)
            if grib_stage.SPOOL is not None:
                fields = grib_stage.SPOOL.take(model, cycle, hour, staged)
        if not raw_override:
            input_cache.save(work,target,raw)
            if error is None:
                cleanup_raw(workspace)
        gc.collect()
    return {"artifacts": artifacts, "result": result, "error": error, **({"hand_over": handed} if handed else {}),
            **({"fields": fields} if fields else {}),
            "render_seconds": round(time.monotonic() - started, 3), "pid": os.getpid(),
            "prefetch_seconds": preparation["inputs"]["seconds"] if preparation else 0}


def _queue_locked(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self.lock:
            return method(self, *args, **kwargs)
    return call


class LeadQueue:
    """Fair model rotation and disjoint lead claims for both compute nodes."""

    def __init__(self, targets, existing, max_leads, force=False, *, published=None):
        self.lock, self.issued = RLock(), set()
        self.queues = {}
        for target in targets:
            self.queues.setdefault(target["model"], deque()).append(target)
        self.order = deque(self.queues)
        self.counts = dict.fromkeys(self.queues, 0)
        self.existing, self.max_leads, self.force = existing, max_leads, force
        self.published = set(existing if published is None else published)
        self.expected_cache = {}
        self.blocked, self.misses = set(), {}
        self.failures, self.model_attempts = {}, dict.fromkeys(self.queues, 0)
        self.failed_leads = {}
        self.source_monitor = False
        self.source_ready = set()
        self.source_ready_at = {}
        self.attempts = 0
        self.retry_after = {}
        # Models whose images R2 refuses rest until this time (storage_failures.py).
        self.resting = {}
        self.local_retry_until = {}
        # Leads the helper already failed or let expire stay with the GitHub runner for this run.
        self.remote_excluded = set()
        self.model_parallel_limit = 1
        self.retry_seconds = 600
        self.readiness_gate = False
        self.ready_cycles = {(key.split("/")[0], key.split("/")[1]) for key in existing}
        # Model cycles this run has started work on.
        self.run_cycles = set()
        # Models both pools work on: a pool measured clearly slower takes their latest ready lead, so its
        # leads are the late ones. Until then both work from the front. The GitHub runner used to start at the
        # tail, from the time the helper was a faster laptop: with two equal runners its finished late leads
        # waited behind the few the helper prepares at once (AIFS 18Z on 2026-12-29, up to 10 minutes).
        self.tail_models = frozenset()
        # Recent seconds from claim to finish of successful leads, by pool and model, and the slower pool
        # ("local" or "remote") of the models where one is.
        self.claimed_at = {}
        self.lead_seconds = {"local":{},"remote":{}}
        self.tail_pool = {}
        # Models whose leads the helper takes over when the GitHub runner cannot fetch their inputs. On
        # 2026-12-24 a runner with a slow line to DWD kept ICON +48 h for 32 minutes: each failed try kept
        # the lead from the helper for 3 more minutes while the next try started after one, and the leads
        # the helper had finished waited behind it for the publish order's full 10 minutes.
        self.takeover_models = frozenset()
        # Seconds of a lead's earlier unfinished tries by (pool, lead), and the leads handed over: until when
        # the GitHub runner leaves them to the helper.
        self.spent_seconds, self.handed_over = {}, {}

    def expected(self, target):
        identity = target["model"],target["cycle"],target["hour"]
        if identity not in self.expected_cache:
            self.expected_cache[identity] = frozenset(policy.expected_keys(*identity))
        return self.expected_cache[identity]

    @_queue_locked
    def priority(self, target):
        # ECMWF Korea charts of KMA's leads come after every other chart: KMA's image is already there.
        korea = policy.korea_staged(target["model"],target["cycle"],target["hour"])
        return (2 if korea else int(self.expected(target) <= self.published),-int(target["cycle"]))

    @staticmethod
    def _helper_may_draw(identity):
        """Korea charts of KMA's leads and cycles read from the APIHUB stay with the GitHub runner."""
        return not policy.korea_only(*identity) and not apihub_ecmwf.covers(*identity[:2])

    def _candidates(self, active, preparing,remote=False):
        if self.attempts >= self.max_leads * len(self.queues) * 4:
            return
        now = time.monotonic()
        for index,model in enumerate(self.order):
            if self.resting.get(model,0) > now:
                continue
            active_count = sum(item == model if isinstance(item,str) else item[0] == model for item in active)
            limit = self.model_parallel_limit
            if preparing:
                limit += 1
            if (active_count >= limit or self.counts[model] + active_count >= self.max_leads
                    or self.model_attempts[model] >= self.max_leads * 4):
                continue
            for target in self.queues[model]:
                cycle, hour = target["cycle"], target["hour"]
                identity = model, cycle, hour
                if remote and (self.local_retry_until.get(identity,0)>now or identity in self.remote_excluded
                               or not self._helper_may_draw(identity)):
                    continue
                if not remote and model in self.takeover_models and self.handed_over.get(identity,0) > now:
                    continue
                if identity in self.issued:
                    continue
                if self.source_monitor and identity not in self.source_ready:
                    continue
                if (self.readiness_gate and (model, cycle) not in self.ready_cycles
                        and any(item[:2] == (model, cycle) for item in self.issued)):
                    continue
                if (model, cycle) in self.blocked or identity in self.blocked or identity in active:
                    continue
                if max(self.retry_after.get((model,cycle),0),
                       self.retry_after.get((model,cycle,hour),0)) > now:
                    continue
                if not self.force and self.expected(target) <= self.existing:
                    continue
                yield self.priority(target),index,model,target

    @_queue_locked
    def next(self, active, *, preparing=False,remote=False,only=None,yield_models=(),models=None,shared=()):
        """yield_models step aside while another model has a lead of the same or higher priority,
        unless one of their operational leads has already waited YIELD_LIMIT_SECONDS since discovery.

        models limits the choice to those models. Within a priority, models outside shared come
        first; a model with leads handed over to the helper does not count as shared. A pool takes a
        model's earliest ready lead, or the latest one of a tail_models model on which front_pools()
        measured it clearly slower than the other pool."""
        candidates = self._candidates(active,preparing,remote)
        if models is not None:
            candidates = (item for item in candidates if item[2] in models)
        if only is not None:
            candidates = (item for item in candidates if item[0][0] == 0 and item[-1] == only)
        if yield_models:
            candidates = list(candidates)
            now = time.monotonic()
            waited = {item[2] for item in candidates if item[0][0] == 0 and now-self.source_ready_at.get(
                (item[2],item[3]["cycle"],item[3]["hour"]),now) >= YIELD_LIMIT_SECONDS}
            yield_models = frozenset(yield_models)-waited
        if yield_models:
            others = [item[0][0] for item in candidates if item[2] not in yield_models]
            yielding = [item[0][0] for item in candidates if item[2] in yield_models]
            if others and yielding and min(others) <= min(yielding):
                candidates = [item for item in candidates if item[2] not in yield_models]
        shared = frozenset(shared)-{model for model,_,_ in self.handed_over}
        pool = "remote" if remote else "local"
        tail = {model for model in self.tail_models if self.tail_pool.get(model) == pool}
        chosen = min(candidates,key=lambda item:(item[0],item[2] in shared,item[1],
                                                 -item[3]["hour"] if item[2] in tail else item[3]["hour"]),default=None)
        if chosen is None:
            return None
        _,index,model,target = chosen
        self.order.rotate(-index-1)
        self.queues[model].remove(target)
        self.attempts += 1
        self.model_attempts[model] += 1
        self.issued.add((model,target["cycle"],target["hour"]))
        if not remote:
            self.handed_over.pop((model,target["cycle"],target["hour"]),None)
        self.claimed_at[model,target["cycle"],target["hour"]] = ("remote" if remote else "local",time.monotonic())
        self.run_cycles.add((model,target["cycle"]))
        return target

    @_queue_locked
    def lead_time_medians(self, model):
        return {f"{pool}_median_seconds":round(statistics.median(times)) if (times := self.lead_seconds[pool].get(model)) else None
                for pool in ("local","remote")}

    @_queue_locked
    def slowest_lead(self, pool, model):
        """Seconds of the slowest recent finished lead of model in pool ("local" or "remote"), or None."""
        return max(self.lead_seconds[pool].get(model) or (),default=None)

    @_queue_locked
    def front_pools(self):
        """{model: pool that takes the front, or "both"} for tail_models; a slower pool takes the latest lead.

        Both start at the front. With FRONT_SAMPLES recent leads of the model from each, the pool whose
        median is clearly longer (FRONT_MARGIN) goes to the tail, until it is about as fast (FRONT_RELEASE)."""
        for model in self.tail_models:
            medians = {}
            for pool in ("local","remote"):
                times = self.lead_seconds[pool].get(model,())
                if len(times) >= FRONT_SAMPLES:
                    medians[pool] = statistics.median(times)
            if len(medians) < 2:
                continue
            fast,slow = sorted(medians,key=medians.get)
            if medians[fast] < FRONT_MARGIN*medians[slow]:
                self.tail_pool[model] = slow
            elif self.tail_pool.get(model) == fast or medians[fast] >= FRONT_RELEASE*medians[slow]:
                self.tail_pool.pop(model,None)
        other = {"local":"remote","remote":"local"}
        return {model:other.get(self.tail_pool.get(model),"both") for model in self.tail_models}

    @_queue_locked
    def operational_waiting(self, active=()):
        return any(priority[0] == 0 for priority,_,_,_ in self._candidates(active,True))

    @_queue_locked
    def fresh_cycle_waiting(self, active=()):
        """True when new work is ready for a model cycle that has nothing published and that
        this run has not started, such as a model's first leads arriving together."""
        return any(priority[0] == 0 and (model,target["cycle"]) not in self.ready_cycles
                   and (model,target["cycle"]) not in self.run_cycles
                   for priority,_,model,target in self._candidates(active,True))

    @_queue_locked
    def helper_candidates(self, limit=6, models=None):
        candidates = (item for item in self._candidates((),True,True)
                      if item[0][0] == 0 and (models is None or item[2] in models))
        return [dict(item[-1]) for item in sorted(candidates,key=lambda item:(item[0],item[1]))[:limit]]

    @_queue_locked
    def unfinished_leads(self):
        """{(model, cycle): {hour: expected keys}} of leads either pool is working on, and of
        leads whose source is ready but that have no image yet and are not deferred or blocked."""
        now = time.monotonic()
        leads = {}
        for model,cycle,hour in self.issued:
            leads.setdefault((model,cycle),{})[hour] = self.expected({"model":model,"cycle":cycle,"hour":hour})
        if self.source_monitor:
            for targets in self.queues.values():
                for target in targets:
                    model,cycle,hour = identity = target["model"],target["cycle"],target["hour"]
                    if (identity not in self.source_ready or identity in self.blocked
                            or (model,cycle) in self.blocked or self.resting.get(model,0) > now
                            or max(self.retry_after.get((model,cycle),0),self.retry_after.get(identity,0)) > now):
                        continue
                    expected = self.expected(target)
                    if not expected & self.existing:
                        leads.setdefault((model,cycle),{})[hour] = expected
        return leads

    @_queue_locked
    def mark_published(self, keys):
        self.published.update(keys)

    def _hand_over(self, target, pool, spent, error):
        """Pass a lead whose inputs the GitHub runner could not fetch on to a helper that has shown it is quicker:
        its usual time for a whole lead of the model is no more than the runner has already spent on this one."""
        identity = target["model"],target["cycle"],target["hour"]
        usual = self.lead_seconds["remote"].get(target["model"],())
        if (pool != "local" or error.get("reason") not in TRANSFER_REASONS
                or target["model"] not in self.takeover_models or identity in self.remote_excluded
                or self.tail_pool.get(target["model"]) == "remote" or not self._helper_may_draw(identity)
                or len(usual) < HANDOVER_SAMPLES or spent < statistics.median(usual)):
            return False
        # The input is there, so the lead stays ready, and no retry pause of the runner holds it back.
        self.handed_over[identity] = time.monotonic()+HANDOVER_SECONDS
        self.local_retry_until.pop(identity,None)
        queued = self.queues.setdefault(target["model"],deque())
        if target not in queued:
            queued.appendleft(target)
        return True

    @_queue_locked
    def finished(self, target, error):
        model, cycle = target["model"], target["cycle"]
        self.issued.discard((model, cycle, target["hour"]))
        pool,claimed = self.claimed_at.pop((model,cycle,target["hour"]),(None,None))
        if pool is not None:
            # A lead's time covers every try that worked on it, not only the one that finished it.
            work = pool,(model,cycle,target["hour"])
            spent = self.spent_seconds.pop(work,0)
            if not error or error.get("reason") in TRANSFER_REASONS | {policy.SURFACE_LOADING}:
                spent += time.monotonic()-claimed
            if error:
                self.spent_seconds[work] = spent
            else:
                self.lead_seconds[pool].setdefault(model,deque(maxlen=FRONT_WINDOW)).append(spent)
        if not error:
            self.counts[model] += 1
            self.handed_over.pop((model,cycle,target["hour"]),None)
        elif error["pending"] and pool is not None and self._hand_over(target,pool,spent,error):
            return
        elif error["pending"]:
            key = model, cycle
            if error.get("phase") == "surface" and error.get("reason") == policy.SURFACE_LOADING:
                # Upper-air charts are out and the surface inputs are still arriving on a prepare
                # worker: take the lead again shortly instead of waiting for the next plan refresh.
                self.retry_after[model,cycle,target["hour"]] = time.monotonic() + SURFACE_RETRY_SECONDS
                queued = self.queues.setdefault(model, deque())
                if target not in queued:
                    queued.appendleft(target)
                return
            if self.source_monitor or error.get("phase") == "surface":
                self.retry_after[model,cycle,target["hour"]] = time.monotonic() + self.retry_seconds
                if self.source_monitor and error.get("phase") != "surface":
                    self.source_ready.discard((model,cycle,target["hour"]))
                return
            self.misses[key] = self.misses.get(key, 0) + 1
            if target["hour"] == 0 or self.misses[key] >= 2:
                self.retry_after[key] = time.monotonic() + self.retry_seconds
        else:
            key = model, cycle, target["hour"]
            self.failures[key] = self.failures.get(key, 0) + 1
            self.retry_after[key] = time.monotonic() + self.retry_seconds
            if self.failures[key] >= 2:
                self.blocked.add(key)
            cycle_key = model, cycle
            self.failed_leads.setdefault(cycle_key,set()).add(target["hour"])
            if len(self.failed_leads[cycle_key]) >= 3:
                self.blocked.add(cycle_key)

    @_queue_locked
    def rest(self, name, seconds):
        """Leave a model ("gfs") or one lead ("gfs/2026122212/048") alone for a while."""
        model,*lead = name.split("/")
        until = time.monotonic()+seconds
        if lead:
            self.retry_after[model,lead[0],int(lead[1])] = until
        else:
            self.resting[model] = until

    @_queue_locked
    def not_stored(self, target, keys):
        """Drawn, but R2 did not take these images: the lead is still to do."""
        self.existing.difference_update(keys)
        identity = target["model"],target["cycle"],target["hour"]
        self.retry_after[identity] = max(self.retry_after.get(identity,0),time.monotonic()+self.retry_seconds)

    @_queue_locked
    def prefer_local_retry(self,target,*,seconds=None):
        self.handed_over.pop((target["model"],target["cycle"],target["hour"]),None)
        if seconds is not None or target["model"]=="icon":
            self.local_retry_until[target["model"],target["cycle"],target["hour"]]=time.monotonic()+(seconds or 180)

    @_queue_locked
    def exclude_remote(self,target):
        self.handed_over.pop((target["model"],target["cycle"],target["hour"]),None)
        self.remote_excluded.add((target["model"],target["cycle"],target["hour"]))

    @_queue_locked
    def local_models(self,remote_identities=()):
        """Models the GitHub runner itself is working on."""
        return {item[0] for item in self.issued if item not in remote_identities}

    @_queue_locked
    def monitor_targets(self, lookahead=4):
        groups, now = {}, time.monotonic()
        for targets in self.queues.values():
            for target in targets:
                model,cycle,hour = target["model"],target["cycle"],target["hour"]
                if self.resting.get(model,0) > now:
                    continue
                key = model,cycle,hour
                if (key in self.issued or key in self.source_ready or key in self.blocked
                        or (model,cycle) in self.blocked
                        or self.expected(target) <= self.existing):
                    continue
                group=groups.setdefault((model,cycle,self.priority(target)[0]),[])
                if len(group) < lookahead:
                    group.append(dict(target))
        # Each cycle gets a chance before probing the next lead of a busy model.
        candidates = [(index,target) for index in range(lookahead) for group in groups.values()
                      if index < len(group) for target in [group[index]]]
        return [target for _,target in sorted(candidates,key=lambda item:(self.priority(item[1]),item[0]))]

    @_queue_locked
    def source_observed(self, target):
        key=target["model"],target["cycle"],target["hour"]
        self.source_ready.add(key)
        self.source_ready_at.setdefault(key,time.monotonic())

    @_queue_locked
    def discovery_status(self,target):
        seen=self.source_ready_at.get((target["model"],target["cycle"],target["hour"]))
        return {"discovery_to_assignment_seconds":round(max(0,time.monotonic()-seen),3)} if seen is not None else {}

    @_queue_locked
    def refresh(self, targets):
        self.queues = {}
        for target in targets:
            self.queues.setdefault(target["model"], deque()).append(target)
            self.counts.setdefault(target["model"],0)
            self.model_attempts.setdefault(target["model"],0)
        # Keep the rotation: resetting it at every refresh let the first models in the plan take
        # every pick while a later model's ready leads waited (CMC 12Z on 2026-12-04, 39 min).
        kept = [model for model in self.order if model in self.queues]
        self.order = deque(kept+[model for model in self.queues if model not in kept])
        now = time.monotonic()
        self.retry_after = {key:deadline for key,deadline in self.retry_after.items() if deadline > now}
        self.misses = {key:count for key,count in self.misses.items() if key in self.retry_after}

    @_queue_locked
    def rendered(self, target, staged):
        if staged["artifacts"]:
            self.ready_cycles.add((target["model"],target["cycle"]))
        self.existing.update(policy.key(target["model"], target["cycle"], target["hour"],
                                        item["product"], item["domain"]) for item in staged["artifacts"])

    @_queue_locked
    def reclaim(self, target, *, unstarted=False):
        if unstarted:
            self.attempts = max(0,self.attempts-1)
            self.model_attempts[target["model"]] = max(0,self.model_attempts.get(target["model"],0)-1)
        self.issued.discard((target["model"], target["cycle"], target["hour"]))
        self.claimed_at.pop((target["model"], target["cycle"], target["hour"]),None)
        if not self.expected(target) <= self.existing:
            self.queues.setdefault(target["model"],deque()).appendleft(target)

    @_queue_locked
    def known(self, target):
        return sorted(self.expected(target) & self.existing)

    @_queue_locked
    def missing(self, target):
        return self.expected(target)-self.existing


def oom_kills():
    """Kernel OOM-killer count, so a pool failure can say whether memory ran out."""
    try:
        for line in Path("/proc/vmstat").read_text().splitlines():
            if line.startswith("oom_kill "):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def exit_record(pid, process, timeout=5):
    # The pool's manager thread reaps the same children; while it holds the wait, exitcode
    # can read None for a process that is already dead, so read again until it settles.
    deadline = time.monotonic() + timeout
    while True:
        process.join(timeout=.1)
        code = process.exitcode
        if code is not None or time.monotonic() >= deadline:
            break
    record = {"pid": pid, "exitcode": code}
    if isinstance(code, int) and code < 0:
        try:
            record["signal"] = signal.Signals(-code).name
        except ValueError:
            pass
    return record


def execute_leads(queue, work, workers, consume, *, force=False, raw_override=None,
                  renderer=None, started=None, refresh=None, refresh_seconds=120,
                  can_schedule=None, idle_seconds=120, streaming=False, prefetch=False,
                  prefetcher=None, progress=None, on_idle=None, cleanup_staged=True, keep_alive=None, can_finish=None,
                  memory_budget=None, can_prepare=None, target_valid=None, prepare_workers=2,
                  helper_memory_wait=None):
    """consume runs only on the main process, including after renderer failures."""
    if workers not in (1, 2, 3, 4, 5) or workers > 1 and raw_override:
        raise ValueError("Use one to five workers; a local cache override requires one")
    if renderer is not None and prefetcher is None:
        prefetch = False
    # Preparation is mostly network wait, so a slow source (CMC, ICON) must not hold every
    # slot while fast sources queue behind it. The memory budget still gates each start.
    if prepare_workers not in (1, 2, 3, 4):
        raise ValueError("Use one to four bounded preparation workers")
    prepare_workers = prepare_workers if prefetch else 0
    cleanup_models = set(queue.queues)
    memory_budget = memory_budget or WorkerMemoryBudget(workers)
    memory_budget.configure_pipeline(workers,prepare_workers)
    queue.model_parallel_limit = workers+max(0,prepare_workers-1)
    if prefetch:
        queue.retry_seconds = 60
        queue.readiness_gate = True
    context = multiprocessing.get_context("spawn")
    events = context.Queue(maxsize=(workers+prepare_workers) * 8) if streaming else None
    cancelled = context.Event()
    task_flags = context.Array("b",workers+prepare_workers,lock=False)
    try:
        if workers == 1 and not refresh and not streaming and not prefetch:
            while (target := queue.next(set())) is not None:
                if can_schedule and not can_schedule():
                    break
                if started:
                    started(target, 1)
                result = stage_lead(target, work, queue.existing, force, raw_override, renderer)
                consume(target, result)
                queue.finished(target, result["error"])
            return
        queue.existing = set(queue.existing)
        ready, stop = Queue(maxsize=workers), Event()

        def deliver(value):
            while not stop.is_set():
                try:
                    ready.put(value, timeout=.2)
                    return
                except Full:
                    pass

        def schedule():
            try:
                with ExitStack() as pools:
                    pool_options = {"mp_context":context,"initializer":initialize_renderer,
                                    "initargs":(events,cancelled,task_flags,work)}
                    sizes = {"render": workers, "prepare": prepare_workers if prefetch else 0}
                    executors = {kind: pools.enter_context(ProcessPoolExecutor(max_workers=size,**pool_options))
                                 for kind,size in sizes.items() if size}
                    processes = {kind: {} for kind in executors}
                    restarts = {kind: 0 for kind in executors}
                    oom_baseline = oom_kills()
                    pending, active, prepared, announced, finished = {}, set(), deque(), set(), set()
                    task_slots={}
                    owners, submitted_at, slow_after = {}, {}, {}
                    # Models whose last prepare was slow or hit a transient source error.
                    slow_sources = set()

                    def track(kind, future):
                        executor = executors[kind]
                        owners[future] = executor
                        submitted_at[future] = time.monotonic()
                        slow_after[future] = SLOW_TASK_SECONDS
                        for pid, process in dict(getattr(executor, "_processes", None) or {}).items():
                            processes[kind].setdefault(pid, process)

                    def report_slow():
                        now = time.monotonic()
                        for future,(kind,target) in pending.items():
                            elapsed = now-submitted_at.get(future,now)
                            if elapsed >= slow_after.get(future,float("inf")):
                                slow_after[future] += SLOW_TASK_SECONDS
                                deliver(("progress", target, {"event": "task_slow", **target, "phase": kind,
                                                              "seconds": round(elapsed, 1)}))

                    def rebuild(kind, target):
                        """Replace a pool whose worker died; its unfinished leads go back to the queue."""
                        broken = executors[kind]
                        restarts[kind] += 1
                        affected = [dict(item) for future,(phase,item) in pending.items()
                                    if owners.get(future) is broken]
                        current = oom_kills()
                        deliver(("progress", {}, {"event": "worker_pool_broken", "pool": kind,
                                                  "restart": restarts[kind], "max_restarts": MAX_POOL_RESTARTS,
                                                  "trigger": dict(target), "requeued": [dict(target), *affected],
                                                  "workers": [exit_record(pid, process)
                                                              for pid, process in sorted(processes[kind].items())],
                                                  "oom_kills": (current-oom_baseline
                                                                if current is not None and oom_baseline is not None else None)}))
                        if restarts[kind] > MAX_POOL_RESTARTS:
                            raise BrokenProcessPool(f"The {kind} pool broke {restarts[kind]} times")
                        broken.shutdown(wait=False, cancel_futures=True)
                        processes[kind] = {}
                        executors[kind] = pools.enter_context(ProcessPoolExecutor(max_workers=sizes[kind],**pool_options))
                    prepare_memory_wait = {}
                    next_refresh = time.monotonic() + refresh_seconds
                    last_progress = time.monotonic()
                    memory_paused = False

                    def identity(target):
                        return target["model"], target["cycle"], target["hour"]

                    def announce(target, artifacts):
                        fresh = []
                        for item in artifacts:
                            key = (*identity(target), item["product"], item["domain"])
                            if key not in announced:
                                announced.add(key)
                                fresh.append(item)
                        return fresh

                    def drain_events():
                        nonlocal last_progress
                        batches = {}
                        if events is None:
                            return
                        for _ in range(workers * 16):
                            try:
                                kind, target, payload = events.get_nowait()
                            except Empty:
                                break
                            if identity(target) in finished:
                                continue
                            if kind == "worker":
                                memory_budget.observe(payload["phase"],target,payload["pid"])
                            elif kind == "inputs":
                                deliver(("progress", target, {"event": "inputs_ready", **target, **payload}))
                            elif kind == "diagnostic":
                                deliver(("progress", target, {**target, **payload}))
                            else:
                                fresh = announce(target, [payload])
                                if fresh:
                                    batches.setdefault(identity(target), (target, []))[1].extend(fresh)
                        for target, artifacts in batches.values():
                            last_progress = time.monotonic()
                            staged = {"artifacts": artifacts, "result": {}, "error": None, "partial": True}
                            queue.rendered(target, staged)
                            deliver(("lead", target, staged))

                    def slow_prepare_models():
                        if not prefetch:
                            return ()
                        now = time.monotonic()
                        running = [(item["model"], submitted_at.get(future, now))
                                   for future,(kind,item) in pending.items() if kind == "prepare"]
                        return last_worker_yielders(running, slow_sources, prepare_workers, now)

                    def preparer(target):
                        missing = queue.expected(target) - (set() if force else queue.existing)
                        only = missing and missing <= policy.isentropic_keys(target["model"], target["cycle"], target["hour"])
                        return prepare_isentropic if only else prepare_lead

                    def submit_render(target, preparation=None):
                        known = policy.expected_keys(target["model"], target["cycle"], target["hour"]) & queue.existing
                        memory_budget.start("render",target)
                        try:
                            slot=next(index for index in range(workers) if index not in task_slots.values())
                            task_flags[slot]=0
                            future = executors["render"].submit(invoke_task,slot,stage_lead, target, work, known, force, None, renderer, preparation)
                            task_slots[future]=slot
                            track("render", future)
                        except BaseException:
                            memory_budget.finish("render",target)
                            raise
                        pending[future] = ("render", target)
                        if started:
                            started(target, sum(phase == "render" for phase,_ in pending.values()))

                    def return_for_memory(target):
                        error = {"type":"SourceDeferred","pending":True,"phase":"surface",
                                 "reason":"helper_memory_pressure"}
                        queue.finished(target,error)
                        deliver(("lead",target,{"artifacts":[],"result":{},"error":error,
                                                 "partial":False,"pid":None,"render_seconds":0}))

                    try:
                        while not stop.is_set():
                            if target_valid:
                                for future,(_,target) in pending.items():
                                    if not target_valid(target):
                                        task_flags[task_slots[future]]=1
                            drain_events()
                            scheduling = can_schedule is None or can_schedule()
                            # can_finish: once no new lead may start, leads already prepared may still render.
                            finishing = scheduling or bool(can_finish and can_finish())
                            preparation_allowed = scheduling and (can_prepare is None or can_prepare())
                            if refresh and preparation_allowed and time.monotonic() >= next_refresh:
                                queue.refresh(refresh())
                                cleanup_models.update(queue.queues)
                                next_refresh = time.monotonic() + refresh_seconds
                            prepared = deque(sorted(prepared,key=lambda item:queue.priority(item[0])))
                            for _ in range(len(prepared)):
                                target, preparation = prepared.popleft()
                                if target_valid and not target_valid(target):
                                    active.remove(identity(target))
                                    error={"type":"SourceDeferred","pending":True,"reason":"task_revoked"}
                                    queue.finished(target,error)
                                    deliver(("lead",target,{"artifacts":[],"result":{},"error":error,"partial":False,"pid":None,"render_seconds":0}))
                                    continue
                                # Do not let a prefetched refresh jump ahead of new operational inputs.
                                refresh_waits = queue.priority(target)[0] and (
                                    any(kind == "prepare" and queue.priority(item)[0] == 0 for kind,item in pending.values())
                                    or any(queue.priority(item)[0] == 0 for item,_ in prepared)
                                    or queue.operational_waiting(active))
                                slot_open = (not refresh_waits and finishing
                                             and (can_schedule is None or can_schedule() or bool(can_finish and can_finish()))
                                             and sum(kind == "render" for kind,_ in pending.values()) < workers)
                                if slot_open and memory_budget.can_start("render",target):
                                    submit_render(target, preparation)
                                    continue
                                if slot_open and helper_memory_wait is not None:
                                    now = time.monotonic()
                                    if now-preparation.setdefault("memory_wait_since",now) >= helper_memory_wait:
                                        active.remove(identity(target))
                                        return_for_memory(target)
                                        continue
                                else:
                                    preparation.pop("memory_wait_since",None)
                                prepared.append((target, preparation))
                            phase = "prepare" if prefetch else "render"
                            phase_limit = prepare_workers if prefetch else workers
                            while (preparation_allowed and (can_schedule is None or can_schedule())
                                   and sum(kind == phase for kind,_ in pending.values()) < phase_limit
                                   and (not prefetch or len(prepared) < workers
                                        or queue.operational_waiting(active) and len(prepared) < workers+prepare_workers)
                                   and (target := queue.next(active, preparing=prefetch,
                                                             yield_models=slow_prepare_models())) is not None):
                                if not memory_budget.can_start(phase,target):
                                    if helper_memory_wait is not None:
                                        key = identity(target)
                                        now = time.monotonic()
                                        if now-prepare_memory_wait.setdefault(key,now) >= helper_memory_wait:
                                            prepare_memory_wait.pop(key)
                                            return_for_memory(target)
                                            break
                                    queue.reclaim(target,unstarted=True)
                                    break
                                prepare_memory_wait.pop(identity(target),None)
                                active.add(identity(target))
                                finished.discard(identity(target))
                                # Images to be drawn again (a helper's new lease lists what the coordinator
                                # has) are delivered again.
                                announced.difference_update((*identity(target),*key.split("/")[-2:]) for key in
                                                            queue.missing(target))
                                if prefetch:
                                    memory_budget.start("prepare",target)
                                    try:
                                        slot=next(index for index in range(workers,workers+prepare_workers)
                                                  if index not in task_slots.values())
                                        task_flags[slot]=0
                                        future = executors["prepare"].submit(invoke_task,slot,
                                                                            prefetcher or preparer(target), target, work)
                                        task_slots[future]=slot
                                        track("prepare", future)
                                    except BaseException:
                                        memory_budget.finish("prepare",target)
                                        raise
                                    pending[future] = ("prepare", target)
                                    deliver(("progress", target, {"event": "prefetch_started", **target,
                                                                  "work_class":"refresh" if queue.priority(target)[0] else "operational",
                                                                  "prepare_workers":prepare_workers,
                                                                  "active_render_workers":sum(kind == "render" for kind,_ in pending.values()),
                                                                  **queue.discovery_status(target)}))
                                else:
                                    submit_render(target)
                            state = memory_budget.snapshot()
                            memory_budget.can_start("render")
                            pressured = state["active_workers"] < workers and state["capacity"] <= state["active_workers"]
                            if pressured != memory_paused and renderer is None:
                                deliver(("progress",{}, {"event":"worker_memory_paused" if pressured else "worker_memory_resumed",**state}))
                            memory_paused = pressured
                            if not pending:
                                with queue.lock:
                                    waiting_for_memory = pressured and (prepared or any(queue.queues.values()))
                                if scheduling and waiting_for_memory:
                                    stop.wait(.2)
                                    continue
                                if keep_alive and keep_alive():
                                    stop.wait(.2)
                                    continue
                                # Nothing is running and no new lead may start any more: hand over now. can_schedule()
                                # above already had its chance to extend the window for ready work. Waiting out
                                # the rest left every quiet run ~2 minutes deaf before the next one could start.
                                handover = scheduling and not preparation_allowed
                                if not finishing or not scheduling and not prepared or (not prepared and (handover or
                                        scheduling and (not refresh or time.monotonic() - last_progress >= idle_seconds))):
                                    break
                                stop.wait(.2)
                                continue
                            completed, _ = wait(pending, timeout=.2, return_when=FIRST_COMPLETED)
                            drain_events()
                            report_slow()
                            for future in completed:
                                kind, target = pending.pop(future)
                                task_flags[task_slots.pop(future)]=0
                                elapsed = time.monotonic()-submitted_at.pop(future,time.monotonic())
                                slow_after.pop(future,None)
                                owner = owners.pop(future,None)
                                if not future.cancelled() and isinstance(future.exception(), BrokenProcessPool):
                                    memory_budget.finish(kind,target)
                                    if owner is executors[kind]:
                                        rebuild(kind,target)
                                    active.discard(identity(target))
                                    queue.reclaim(target)
                                    continue
                                result = None
                                try:
                                    result = future.result()
                                finally:
                                    calibrated = bool(result and not result["error"] and (
                                        result.get("requests",0) and not result.get("reused_prepared")
                                        if kind == "prepare" else result["result"].get("complete") and
                                        len(result["artifacts"]) >= len(policy.expected_keys(
                                            target["model"],target["cycle"],target["hour"]))))
                                    usage = memory_budget.finish(kind,target,result.get("pid") if result else None,
                                                                 successful=calibrated)
                                if renderer is None and usage["worker_peak_rss_mib"]:
                                    deliver(("progress",target,{"event":"worker_memory",**target,"phase":kind,**usage}))
                                result.update(usage)
                                if kind == "prepare":
                                    error = result["error"]
                                    if prepare_was_slow(elapsed, error):
                                        slow_sources.add(target["model"])
                                    elif not error:
                                        slow_sources.discard(target["model"])
                                if kind == "prepare" and not result["error"]:
                                    queue.ready_cycles.add((target["model"], target["cycle"]))
                                    prepared.append((target, result))
                                    last_progress = time.monotonic()
                                    deliver(("progress", target, {"event": "prefetch_ready", **target,
                                                                  **result.get("inputs", {}),
                                                                  **{key:result.get(key) for key in ("requests","bytes","reused_prepared","field_cache_hits")}}))
                                    continue
                                active.remove(identity(target))
                                if kind == "prepare":
                                    if result["error"].get("reason")=="source_transfer_budget":
                                        queue.prefer_local_retry(target)
                                    result = {"artifacts": [], "result": {}, "error": result["error"],
                                              "render_seconds": 0, "pid": None}
                                queue.rendered(target, result)
                                queue.finished(target, result["error"])
                                if result["artifacts"]:
                                    last_progress = time.monotonic()
                                result["artifacts"] = announce(target, result["artifacts"])
                                finished.add(identity(target))
                                deliver(("lead", target, result))
                    finally:
                        for future,(phase,target) in pending.items():
                            future.cancel()
                            memory_budget.finish(phase,target)
            except BaseException as exception:
                deliver(("error", exception, None))
            finally:
                deliver(("done", None, None))

        scheduler = Thread(target=schedule, name="chart-render-scheduler")
        scheduler.start()
        try:
            while True:
                try:
                    kind, target, result = ready.get(timeout=.5)
                except Empty:
                    if on_idle:
                        on_idle()
                    if scheduler.is_alive():
                        continue
                    # Publication may have outlasted a scheduler that queued its final event.
                    try:
                        kind, target, result = ready.get_nowait()
                    except Empty:
                        raise RuntimeError("Renderer scheduler exited without a result") from None
                if kind == "done":
                    break
                if kind == "error":
                    raise target
                if kind == "progress":
                    if progress:
                        progress(result)
                else:
                    consume(target, result)
                if on_idle:
                    on_idle()
        finally:
            stop.set()
            cancelled.set()
            scheduler.join()
    finally:
        if events is not None:
            events.close()
            events.cancel_join_thread()
        # Executor shutdown has joined running renderers before staged files vanish.
        if cleanup_staged:
            cleanup_staging(work, cleanup_models)
