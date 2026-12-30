"""One GitHub publisher leases independent leads to a credential-free helper."""
from datetime import datetime
import hashlib
import io
import json
import math
from pathlib import Path
import re
from collections import deque
from queue import Empty, Queue
import subprocess
import threading
import time
import uuid

from PIL import Image

from . import policy
from .artifacts import MAX_FILES, ArtifactError, validate_session
from .chart_style import public_image_size, winter_composite_size
from .parallel import TRANSFER_REASONS, child_path, model_workspace

SCHEMA = 1
HEARTBEAT_SECONDS = 30
LOST_HELPER_SECONDS = 90
# Leads a helper may hold at once: one for each of its workers (four render, up to four prepare).
MAX_HELPER_LEADS = 8
STARTUP_SECONDS = 180
LEASE_SECONDS = 600
PROGRESS_GRACE_SECONDS = 360
MAX_LEASE_SECONDS = 1200
POLL_SECONDS = 5
# Per tick, the publisher spends at most this long applying helper messages that the transport
# thread has already downloaded, so its own renderers' results keep flowing.
INBOX_BUDGET_SECONDS = 0.5
# A model the helper fails this often in one run goes back to the GitHub runner for the rest of
# the run; a trial model is held to one lead at a time and goes back after its first failure.
HELPER_MODEL_FAILURES = 2
# Final helper errors that mean the helper itself could not do the work, as opposed to a
# source that is simply not posted yet.
HELPER_FAULT_REASONS = frozenset({"source_transfer_budget","helper_incomplete_output"})
# Final helper errors that hand a lead back to the main runner, and the event each one reports.
HELPER_RETURN_EVENTS = {"helper_memory_pressure":"helper_memory_lease_returned",
                        "helper_upload_failed":"helper_upload_lease_returned"}
# A helper works until the coordinator's lease limit (below) or until it has created 350 artifacts,
# and then finishes the leads it already holds. When it stops with at least this much coordinator
# time left and helper work waiting, the coordinator requests a fresh helper session instead of
# finishing alone.
RELAUNCH_MIN_SECONDS = 300
# Helper leases, and the helper itself, may outlive the coordinator's deadline by this much so
# leads already handed out can finish.
AFTER_DEADLINE_SECONDS = 480
# Near the end of a run a model goes to the helper only if its slowest recent helper lead, with
# this margin, still fits before the lease limit; a model with no helper lead yet needs LEASE_SECONDS.
FINISH_MARGIN = 1.2


# Models a GitHub-hosted helper may take unless the repository variable says otherwise. AIFS and
# UKMO worked there in run 1499; CMC (slow first mirror) and GFS (no accumulation prefix cache) did not.
HOSTED_HELPER_MODELS = "aifs,ukmo"
# Models both pools always work through from the front, even when one is slower. ECMWF 06/18Z posts
# every lead at once, so leads drawn from the tail would only wait at the publish order gate until the two
# pools meet. ECMWF 00/12Z never goes to the helper (APIHUB inputs), so a split would leave the GitHub
# runner alone drawing the last lead first.
FRONT_ONLY_MODELS = frozenset({"ecmwf"})


def model_list(text):
    return frozenset(name for name in (part.strip().lower() for part in (text or "").split(","))
                     if name in policy.RETENTION)


def helper_model_config(runner, env):
    """(models, trial_models) for the helper; a laptop keeps every model as before."""
    if runner != "github-hosted":
        return None, frozenset()
    configured = env.get("HOSTED_HELPER_MODELS","").strip()
    return (model_list(configured if configured else HOSTED_HELPER_MODELS),
            model_list(env.get("HOSTED_HELPER_TRIAL_MODELS","")))


def identity(target):
    return target["model"], target["cycle"], target["hour"]


def target_keys(target):
    if (not isinstance(target, dict) or set(target) != {"model", "cycle", "hour"}
            or type(target["hour"]) is not int):
        raise ValueError("Invalid remote chart target")
    return policy.expected_keys(*identity(target))


def validate_message(message, session, code_sha):
    if (not isinstance(message, dict) or message.get("schema") != SCHEMA
            or message.get("session") != session or message.get("code_sha") != code_sha):
        raise ValueError("Stale or incompatible helper message")


def image_size(product, domain, model, cycle):
    if (product in {"acptot", "acrain", "acptot1", "acrain1"} and domain == "hkor"
            and policy.winter(model,cycle)):
        return winter_composite_size(product.endswith("1"), cycle)
    return public_image_size(domain, product, cycle)


def pack_bundle(lease, target, staged):
    allowed, artifacts, files = target_keys(target), [], {}
    for item in staged["artifacts"]:
        key = policy.key(*identity(target), item["product"], item["domain"])
        if key not in allowed:
            raise ValueError("Unexpected helper product")
        record = {name: item[name] for name in ("product", "domain", "alias_of")}
        for name in ("created_at", "observed_at", "source_last_modified_at"):
            if item.get(name):
                record[name] = item[name]
        if item.get("coarse"):
            record["coarse"] = True
        if item["alias_of"]:
            if policy.key(*identity(target), *item["alias_of"]) not in allowed:
                raise ValueError("Unexpected helper alias")
        else:
            path = Path(item["path"])
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            filename = digest + ".webp"
            record.update(filename=filename, sha256=digest, size=len(data))
            files[filename] = path
        artifacts.append(record)
    message = {"kind": "bundle", "lease": lease, "target": target, "artifacts": artifacts,
               "partial": bool(staged.get("partial")), "error": staged.get("error"),
               "result": {k: v for k, v in staged.get("result", {}).items()
                          if k in {"complete", "pending", "pending_reason", "plot_seconds", "encode_seconds"}},
               "render_seconds": staged.get("render_seconds", 0), "prefetch_seconds": staged.get("prefetch_seconds", 0)}
    if staged.get("hand_over"):
        path = Path(staged["hand_over"]["path"])
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        files[digest + ".npz"] = path
        message["hand_over"] = {"hour": staged["hand_over"]["hour"], "sha256": digest, "size": len(data)}
    if staged.get("fields") and len(files) < MAX_FILES:     # the images come first
        path = Path(staged["fields"]["path"])
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        files[digest + ".npz"] = path
        message["fields"] = {"sha256": digest, "size": len(data)}
    return message, files


def import_bundle(message, files, lease, work):
    target = lease["target"]
    allowed = target_keys(target)
    if message.get("target") != target or message.get("lease") != lease["id"]:
        raise ValueError("Helper result does not match its lease")
    records = message.get("artifacts")
    if not isinstance(records, list) or len(records) > len(allowed):
        raise ValueError("Invalid helper artifact list")
    seen, used, artifacts = set(), set(), []
    directory = child_path(model_workspace(work,target["model"]), "staged", target["cycle"], f"{target['hour']:03}")
    for item in records:
        key = policy.key(*identity(target), item["product"], item["domain"])
        if key not in allowed or key in seen:
            raise ValueError("Unexpected or duplicate helper output")
        seen.add(key)
        record = {"product": item["product"], "domain": item["domain"], "alias_of": item.get("alias_of"), "path": None}
        for name in ("created_at", "observed_at", "source_last_modified_at"):
            if item.get(name):
                if datetime.fromisoformat(item[name]).tzinfo is None:
                    raise ValueError("Helper timing requires a timezone")
                record[name] = item[name]
        if item.get("coarse") is True:
            record["coarse"] = True
        if record["alias_of"]:
            if policy.key(*identity(target), *record["alias_of"]) not in allowed:
                raise ValueError("Unexpected helper alias")
        else:
            filename, digest = item.get("filename"), item.get("sha256")
            if not isinstance(digest,str) or not re.fullmatch(r"[a-f0-9]{64}",digest) or filename != digest+".webp":
                raise ValueError("Invalid helper content hash")
            data = files.get(filename)
            if (data is None or len(data) != item.get("size") or hashlib.sha256(data).hexdigest() != digest
                    or data[:4] != b"RIFF" or data[8:12] != b"WEBP"):
                raise ValueError("Helper image integrity failure")
            with Image.open(io.BytesIO(data)) as image:
                expected = image_size(item["product"],item["domain"],target["model"],target["cycle"])
                if image.size != expected or image.format != "WEBP":
                    raise ValueError(f"Unexpected helper image dimensions: {image.size} != {expected}")
                image.verify()
            directory.mkdir(parents=True,exist_ok=True)
            path = child_path(directory,hashlib.sha256(key.encode()).hexdigest()+".webp")
            path.write_bytes(data)
            record["path"] = str(path)
            used.add(filename)
        artifacts.append(record)
    handed = message.get("hand_over")
    if handed is not None:
        if not isinstance(handed,dict) or not re.fullmatch(r"[a-f0-9]{64}",str(handed.get("sha256"))):
            raise ValueError("Invalid helper interpolation record")
        filename = handed["sha256"]+".npz"
        data = files.get(filename)
        if data is None or len(data) != handed.get("size") or hashlib.sha256(data).hexdigest() != handed["sha256"]:
            raise ValueError("Helper interpolation integrity failure")
        from .ai3h import read_hand_over
        handed = {"hour": handed.get("hour"),
                  "fields": read_hand_over(data,target["model"],target["cycle"],target["hour"],handed.get("hour"))}
        used.add(filename)
    fields = message.get("fields")
    if fields is not None:
        if not isinstance(fields,dict) or not re.fullmatch(r"[a-f0-9]{64}",str(fields.get("sha256"))):
            raise ValueError("Invalid helper field record")
        filename = fields["sha256"]+".npz"
        data = files.get(filename)
        if data is None or len(data) != fields.get("size") or hashlib.sha256(data).hexdigest() != fields["sha256"]:
            raise ValueError("Helper field integrity failure")
        used.add(filename)
        from .grib_stage import read_bundle
        try:
            fields = read_bundle(data,*identity(target))
        except Exception:       # the guidance downloads them itself; the images are good
            fields = {}
    if set(files) != used:
        raise ValueError("Undeclared files in helper bundle")
    error = message.get("error")
    if error is not None and (not isinstance(error,dict) or not isinstance(error.get("type"),str)
                              or type(error.get("pending")) is not bool):
        raise ValueError("Invalid helper error record")
    return {"artifacts": artifacts, "result": message.get("result",{}), "error": error, "hand_over": handed, "fields": fields,
            "partial": bool(message.get("partial")), "pid": None,
            "render_seconds": message.get("render_seconds",0), "prefetch_seconds": message.get("prefetch_seconds",0)}


class RemoteCoordinator:
    def __init__(self, transport, session, code_sha, queue, work, consume, *, minutes=20, clock=time.time,
                 emit=None, can_assign=None, smoke=False, smoke_runner="github-hosted", runner="laptop",
                 models=None, trial_models=(), background=False, relaunches=0, stage=None):
        self.transport, self.session, self.code_sha = transport, validate_session(session), code_sha
        self.base_session, self.generation = self.session, 1
        self.relaunches_left, self.relaunch_pending = relaunches, False
        self.queue, self.work, self.consume = queue, work, consume
        self.stage, self.staging = stage, False     # grib_stage.Recorder for the helper's interpolations (ai3h)
        self.clock, self.emit = clock, emit or (lambda item: print(json.dumps(item),flush=True))
        self.can_assign = can_assign or (lambda: True)
        self.started, self.deadline = clock(), clock()+minutes*60
        self.leases, self.seen = {}, set()
        self.progress_sequences = {}
        self.helper_id, self.last_heartbeat, self.last_upload = None, None, None
        self.capacity, self.heavy_capacity, self.reported_active = 0, 0, set()
        self.reported_waiting = set()
        self.trial_target = None
        self.next_poll, self.last_control, self.sequence, self.errors = 0, 0, 0, 0
        self.disabled, self.polling, self.smoke = False, False, smoke
        self.smoke_runner, self.runner = smoke_runner, runner
        # None leaves every model open to the helper.
        self.models = None if models is None else frozenset(models)
        self.trial_models = frozenset(trial_models)-(self.models or frozenset())
        self.model_failures = {}
        self.front_pools = {}
        # background: a transport thread lists, downloads and deletes helper messages and uploads
        # the control, so slow Actions artifact calls never block the publisher's own renderers.
        self.background = background
        self.inbox, self.deletions = Queue(), deque()
        self.outbox, self.outbox_lock = None, threading.Lock()
        self.fetched, self.io_stop, self.io_thread = set(), threading.Event(), None

    def helper_models(self):
        if self.models is None:
            return None
        leased = {lease["target"]["model"] for lease in self.leases.values()}
        return frozenset(model for model in self.models | self.trial_models
                         if self.model_failures.get(model,0) < (1 if model in self.trial_models else HELPER_MODEL_FAILURES)
                         and not (model in self.trial_models and model in leased))

    def assignable_models(self, now):
        """helper_models() less the models whose helper leads would not finish before the lease limit."""
        models = self.helper_models()
        remaining = self.deadline+AFTER_DEADLINE_SECONDS-now
        if remaining >= MAX_LEASE_SECONDS:
            return models
        return frozenset(model for model in (policy.RETENTION if models is None else models)
                         if remaining >= FINISH_MARGIN*(self.queue.slowest_lead("remote",model) or LEASE_SECONDS/FINISH_MARGIN))

    def proven_models(self):
        """Configured (not trial) models the helper still takes; None configures none."""
        if self.models is None:
            return frozenset()
        return frozenset(model for model in self.models if self.model_failures.get(model,0) < HELPER_MODEL_FAILURES)

    def helper_failed(self, lease, reason):
        target = lease["target"]
        model = target["model"]
        # Neither pool could fetch the inputs of a lead the GitHub runner had handed over: the source is at
        # fault, so the model keeps its helper record.
        counted = not (reason in TRANSFER_REASONS and identity(target) in self.queue.handed_over)
        self.queue.exclude_remote(target)
        self.model_failures[model] = self.model_failures.get(model,0)+counted
        limit = 1 if model in self.trial_models else HELPER_MODEL_FAILURES
        self.emit({"event":"helper_lead_failed",**target,"lease":lease["id"],"reason":reason,
                   "trial":model in self.trial_models,"model_failures":self.model_failures[model]})
        if self.models is not None and counted and self.model_failures[model] == limit:
            self.emit({"event":"helper_model_withdrawn","model":model,"failures":self.model_failures[model],
                       "trial":model in self.trial_models})

    def publish_control(self, stop=False):
        now = self.clock()
        message = self.control_message(stop,now)
        if self.io_thread is not None and self.io_thread.is_alive() and not stop:
            # The transport thread uploads the latest control; an older unsent one is dropped.
            with self.outbox_lock:
                self.outbox = message
        else:
            self.upload_control(message)
        self.last_control = now

    def upload_control(self, message):
        self.transport.upload(f"chart-control-{self.session}-{self.sequence:06}",message)
        self.sequence += 1

    def control_message(self, stop, now):
        return {"schema":SCHEMA,"session":self.session,"code_sha":self.code_sha,"kind":"control",
                   "generated_at":now,"valid_until":now+120,"deadline":self.deadline+AFTER_DEADLINE_SECONDS,
                   "stop":stop,"leases":list(self.leases.values()),
                   "candidates":self.queue.helper_candidates(models=self.helper_models())
                   if not stop and self.can_assign() else []}

    def start_transport(self):
        if self.background and not self.disabled and self.io_thread is None:
            self.io_thread = threading.Thread(target=self.transport_loop,name="helper-transport",daemon=True)
            self.io_thread.start()

    def stop_transport(self):
        self.io_stop.set()
        thread, self.io_thread = self.io_thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10)

    def note_uploads(self, entries, session):
        """Record when the helper last created a result artifact, from the artifact listing.

        In a burst the coordinator reads results one at a time and can fall more than a minute
        behind, so the newest heartbeat it has read looks stale while the helper is still uploading.
        A result the helper created recently shows it is alive even before it is read."""
        if session != self.session:
            return
        now = self.clock()
        for item in entries:
            try:
                created = datetime.fromisoformat(str(item.get("created_at")))
            except ValueError:
                continue
            if created.tzinfo is None:
                continue
            created = created.timestamp()
            if created >= self.started-30:
                self.last_upload = max(self.last_upload or 0,min(now,created))

    def transport_loop(self):
        next_list = 0.
        while not self.io_stop.is_set():
            busy = False
            try:
                with self.outbox_lock:
                    control, self.outbox = self.outbox, None
                if control is not None:
                    self.upload_control(control)
                    busy = True
                while self.deletions and not self.io_stop.is_set():
                    try:
                        self.transport.delete(self.deletions.popleft())
                    except ArtifactError:
                        pass
                if time.monotonic() >= next_list:
                    next_list = time.monotonic()+POLL_SECONDS
                    if self.helper_id is None:
                        run = self.transport.helper_run(self.session)
                        if run:
                            self.helper_id = int(run["id"])
                    if self.helper_id:
                        session = self.session
                        entries = self.transport.list(self.helper_id,f"chart-result-{session}-")
                        self.note_uploads(entries,session)
                        for item in sorted(entries,key=lambda item:item["name"]):
                            if self.io_stop.is_set():
                                break
                            if item["id"] in self.fetched:
                                continue
                            message, files = self.transport.read(item)
                            self.fetched.add(item["id"])
                            self.inbox.put(("message",item,message,files))
                            busy = True
                            if self.outbox is not None:
                                # Send the newer control first, then list again at once.
                                next_list = 0.
                                break
            except (ArtifactError,OSError,ValueError,subprocess.SubprocessError) as error:
                self.inbox.put(("error",error))
                next_list = time.monotonic()+POLL_SECONDS
            except Exception as error:  # pragma: no cover - reported to the publisher, which disables the helper
                self.inbox.put(("error",ValueError(f"Helper transport stopped: {type(error).__name__}")))
                return
            if not busy:
                self.io_stop.wait(.2)

    def _drain_inbox(self, now):
        changed = False
        deadline = time.monotonic()+INBOX_BUDGET_SECONDS
        while time.monotonic() < deadline:
            try:
                entry = self.inbox.get_nowait()
            except Empty:
                break
            if entry[0] == "error":
                raise entry[1]
            _, item, message, files = entry
            try:
                changed = self._handle(message, files, now) or changed
            finally:
                self.seen.add(item["id"])
                self.deletions.append(item["id"])
        return changed

    def start(self):
        try:
            self.publish_control()
            self.transport.dispatch_helper(self.session,self.code_sha,self.smoke,self.smoke_runner,self.runner)
            self.emit({"event":"helper_requested","session":self.session,"runner":self.runner})
            self.start_transport()
        except (ArtifactError,ValueError,OSError,subprocess.SubprocessError) as error:
            self.disable(type(error).__name__)

    def relaunch(self, now):
        """Request a new helper session after the current one stopped itself; else stay disabled."""
        candidates = self.queue.helper_candidates(models=self.helper_models()) if self.can_assign() else []
        if (self.relaunches_left <= 0 or self.smoke or not candidates
                or now+RELAUNCH_MIN_SECONDS > self.deadline):
            return False
        self.relaunches_left -= 1
        self.stop_transport()
        while True:
            try:
                self.inbox.get_nowait()
            except Empty:
                break
        previous = self.session
        self.generation += 1
        self.session = validate_session(f"{self.base_session}-{self.generation}")
        self.io_stop, self.outbox = threading.Event(), None
        self.helper_id, self.last_heartbeat, self.last_upload, self.started = None, None, None, now
        self.capacity, self.heavy_capacity = 0, 0
        self.reported_active, self.reported_waiting = set(), set()
        self.progress_sequences, self.trial_target, self.sequence = {}, None, 0
        self.disabled = False
        self.emit({"event":"helper_relaunched","previous_session":previous,"session":self.session,
                   "remaining_seconds":round(self.deadline-now),"candidates":len(candidates)})
        self.start()
        return not self.disabled

    def disable(self, reason):
        if self.disabled:
            return
        self.disabled = True
        self.queue.tail_models = self.queue.takeover_models = frozenset()
        self.stop_transport()
        for lease in self.leases.values():
            self.queue.reclaim(lease["target"])
        self.leases.clear()
        self.emit({"event":"helper_disabled","reason":reason,"session":self.session})
        try:
            self.publish_control(stop=True)
            if self.helper_id:
                self.transport.cancel(self.helper_id)
        except (ArtifactError,OSError,ValueError,subprocess.SubprocessError):
            pass

    def _handle(self, message, files, now):
        """Apply one helper message; True when the control should be republished."""
        changed = False
        validate_message(message,self.session,self.code_sha)
        if message.get("kind") == "heartbeat":
            if files or type(message.get("capacity")) is not int or not 0 <= message["capacity"] <= MAX_HELPER_LEADS:
                raise ValueError("Invalid helper capacity")
            at = float(message.get("generated_at",0))
            active, heavy_capacity = message.get("active",[]), message.get("heavy_capacity",message["capacity"])
            if (not math.isfinite(at) or at > now+30 or at < self.started-30
                    or type(heavy_capacity) is not int or not 0 <= heavy_capacity <= message["capacity"]
                    or not isinstance(active,list) or len(active) > MAX_HELPER_LEADS
                    or any(not isinstance(token,str) or not re.fullmatch(r"[a-f0-9]{32}",token) for token in active)):
                raise ValueError("Invalid helper heartbeat time")
            self.last_heartbeat = max(self.last_heartbeat or 0,min(now,at))
            self.capacity = message["capacity"]
            self.heavy_capacity = heavy_capacity
            self.reported_active = set(active)
            trial = message.get("trial_target")
            if trial is not None:
                target_keys(trial)
            self.trial_target = trial if not self.capacity and not active and now-at <= 45 else None
            waiting, released = message.get("waiting",[]), message.get("released",[])
            for tokens in (waiting,released):
                if (not isinstance(tokens,list) or len(tokens) > MAX_HELPER_LEADS or len(tokens) != len(set(tokens))
                        or any(not isinstance(token,str) or not re.fullmatch(r"[a-f0-9]{32}",token) for token in tokens)
                        or set(tokens) & self.reported_active):
                    raise ValueError("Invalid helper waiting acknowledgement")
            self.reported_waiting = set(waiting)
            for token in released:
                lease = self.leases.get(token)
                if lease is not None and lease.get("revoke_requested"):
                    self.queue.reclaim(lease["target"],unstarted=True)
                    self.leases.pop(token)
                    self.emit({"event":"helper_unstarted_reclaimed",**lease["target"],"lease":token})
                    changed = True
            progress = message.get("progress",{})
            if not isinstance(progress,dict) or not set(progress) <= set(active):
                raise ValueError("Invalid helper progress")
            for token, progress_item in progress.items():
                if (not isinstance(progress_item,dict) or type(progress_item.get("sequence")) is not int
                        or progress_item["sequence"] < 1 or type(progress_item.get("at")) not in (int,float)
                        or not math.isfinite(progress_item["at"]) or not self.started-30 <= progress_item["at"] <= now+30):
                    raise ValueError("Invalid helper progress time")
                lease = self.leases.get(token)
                if lease is not None and progress_item["sequence"] > self.progress_sequences.get(token,0):
                    self.progress_sequences[token] = progress_item["sequence"]
                    if now <= lease["expires_at"] and now-progress_item["at"] <= LOST_HELPER_SECONDS:
                        lease["expires_at"] = min(max(lease["expires_at"],progress_item["at"]+PROGRESS_GRACE_SECONDS),
                                                  lease["hard_expires_at"])
                        changed = True
            if message.get("stopped"):
                self.capacity = 0
                for lease in self.leases.values():
                    self.queue.reclaim(lease["target"])
                self.leases.clear()
                self.disabled = True
                self.queue.tail_models = self.queue.takeover_models = frozenset()
                self.relaunch_pending = True
                self.emit({"event":"helper_stopped","session":self.session})
        elif message.get("kind") == "bundle":
            lease = self.leases.get(message.get("lease"))
            if lease is not None:
                staged = import_bundle(message,files,lease,self.work)
                handed = staged.pop("hand_over")
                if handed and self.stage is not None:
                    self.stage.keep(lease["target"]["model"],lease["target"]["cycle"],handed["hour"],handed["fields"])
                    self.stage.flush()
                    self.staging = True
                fields = staged.pop("fields")
                if fields == {}:
                    self.emit({"event":"helper_fields_refused",**lease["target"]})
                if fields and self.stage is not None:
                    for hour, entries in fields.items():
                        self.stage.keep(lease["target"]["model"],lease["target"]["cycle"],hour,entries)
                    self.stage.flush()
                    self.staging = True
                if staged["artifacts"] and now <= lease["expires_at"]:
                    lease["expires_at"] = min(max(lease["expires_at"],now+PROGRESS_GRACE_SECONDS),lease["hard_expires_at"])
                    changed = True
                self.queue.rendered(lease["target"],staged)
                if (not staged["partial"] and staged["error"] is None
                        and not target_keys(lease["target"]) <= set(self.queue.known(lease["target"]))):
                    staged["error"] = {"type":"NotReady","pending":True,"phase":"surface",
                                       "reason":"helper_incomplete_output"}
                self.consume(lease["target"],staged)
                self.emit({"event":"helper_bundle_received",**lease["target"],"lease":lease["id"],
                           "images":len(staged["artifacts"]),"partial":staged["partial"],
                           "fields":sum(map(len,(fields or {}).values()))})
                if not staged["partial"]:
                    error=staged["error"] or {}
                    retry=(lease["target"]["model"]=="icon" and error.get("pending")
                           and error.get("reason")=="source_transfer_budget"
                           and not lease.get("source_retry") and now+180<lease["hard_expires_at"]
                           and self.can_assign() and now<self.deadline)
                    if retry:
                        lease["source_retry"]=True
                        lease["existing"]=self.queue.known(lease["target"])
                        lease["expires_at"]=min(max(lease["expires_at"],now+360),lease["hard_expires_at"])
                        changed=True
                        self.emit({"event":"helper_source_retry",**lease["target"],"lease":lease["id"]})
                    elif error.get("pending") and error.get("reason") in HELPER_RETURN_EVENTS:
                        # The helper gave the lead back (memory pressure, or a bundle it could not upload):
                        # the main runner takes it next, and the model keeps its helper record.
                        self.queue.reclaim(lease["target"],unstarted=True)
                        self.queue.prefer_local_retry(lease["target"],seconds=120)
                        self.leases.pop(lease["id"])
                        self.capacity = min(self.capacity,len(self.leases))
                        self.emit({"event":HELPER_RETURN_EVENTS[error["reason"]],**lease["target"]})
                        changed = True
                    else:
                        if not staged["artifacts"] and (error and (not error.get("pending")
                                                                   or error.get("reason") in HELPER_FAULT_REASONS)):
                            self.helper_failed(lease,error.get("reason") or error.get("type"))
                        self.queue.finished(lease["target"],staged["error"])
                        self.leases.pop(lease["id"])
        else:
            raise ValueError("Invalid helper message kind")
        return changed

    def tick(self):
        now = self.clock()
        if self.disabled or self.polling or (now < self.next_poll and not (self.background and self.inbox.qsize())):
            return
        self.next_poll, self.polling = now+POLL_SECONDS, True
        changed = False
        try:
            if self.background:
                changed = self._drain_inbox(now)
                if self.relaunch_pending:
                    # The rest of the old session's inbox belongs to a helper that has stopped.
                    self.relaunch_pending = False
                    self.relaunch(now)
                    return
            else:
                run = self.transport.helper_run(self.session) if self.helper_id is None else None
                if run:
                    self.helper_id = int(run["id"])
                if self.helper_id:
                    entries = self.transport.list(self.helper_id,f"chart-result-{self.session}-")
                    self.note_uploads(entries,self.session)
                    for item in sorted(entries,key=lambda item:item["name"]):
                        if item["id"] in self.seen:
                            continue
                        message, files = self.transport.read(item)
                        changed = self._handle(message, files, now) or changed
                        self.seen.add(item["id"])
                        try:
                            self.transport.delete(item["id"])
                        except ArtifactError:
                            pass
                        if self.relaunch_pending:
                            self.relaunch_pending = False
                            self.relaunch(now)
                            return
            if self.disabled:
                return
            if self.last_heartbeat is None and now-self.started > STARTUP_SECONDS:
                self.disable("helper_start_timeout")
                return
            if (self.last_heartbeat is not None
                    and now-max(self.last_heartbeat,self.last_upload or 0) > LOST_HELPER_SECONDS):
                self.disable("helper_heartbeat_lost")
                return
            for token, lease in list(self.leases.items()):
                if now > lease["expires_at"]:
                    self.queue.reclaim(lease["target"])
                    self.leases.pop(token)
                    self.emit({"event":"helper_lease_expired",**lease["target"]})
                    self.helper_failed(lease,"lease_expired")
                    changed = True
            # Reassign only after the helper has atomically acknowledged that work never started.
            releasing = sum(bool(lease.get("revoke_requested")) and token not in self.reported_active
                            for token,lease in self.leases.items())
            excess = max(0,len(self.leases)-max(self.capacity,len(self.reported_active))-releasing)
            for token,lease in self.leases.items():
                if (excess and token in self.reported_waiting and token not in self.reported_active
                        and not lease.get("revoke_requested") and now-lease.get("assigned_at",now) >= 45):
                    lease["revoke_requested"] = True
                    self.emit({"event":"helper_unstarted_release_requested",**lease["target"],"lease":token})
                    changed = True
                    excess -= 1
            # Before assigning, so a new lead already goes to the right end of each model.
            self.queue.tail_models = (self.proven_models()-FRONT_ONLY_MODELS if self.capacity and not self.disabled
                                      else frozenset())
            self.queue.takeover_models = (
                self.proven_models() & (self.assignable_models(now) or frozenset())
                if self.capacity and now < self.deadline and self.can_assign() else frozenset())
            for model,pool in sorted(self.queue.front_pools().items()):
                if self.front_pools.get(model,"both") != pool:
                    self.emit({"event":"lead_front_pool_changed","model":model,"front":pool,
                               **self.queue.lead_time_medians(model)})
                self.front_pools[model] = pool
            orphaned = len(self.reported_active-set(self.leases))
            use_trial = bool(self.trial_target and not self.leases and not orphaned and not self.capacity
                             and self.last_heartbeat is not None and now-self.last_heartbeat <= 45)
            while (self.last_heartbeat is not None and self.can_assign() and now < self.deadline
                   and (len(self.leases)+orphaned < self.capacity or use_trial)):
                active = {identity(lease["target"]) for lease in self.leases.values()}
                target = self.queue.next(active,preparing=True,remote=True,only=self.trial_target if use_trial else None,
                                         models=self.assignable_models(now),shared=self.queue.local_models(active))
                if use_trial:
                    self.trial_target = None
                    use_trial = False
                if target is None:
                    break
                token = uuid.uuid4().hex
                self.leases[token] = {"id":token,"target":target,"existing":self.queue.known(target),
                                      "published":sorted(target_keys(target) & self.queue.published),
                                      "assigned_at":now,
                                      "expires_at":min(now+LEASE_SECONDS,self.deadline+AFTER_DEADLINE_SECONDS),
                                      "hard_expires_at":min(now+MAX_LEASE_SECONDS,self.deadline+AFTER_DEADLINE_SECONDS)}
                self.emit({"event":"helper_lead_assigned",**target,"lease":token,
                           **({"handed_over":True} if identity(target) in self.queue.handed_over else {}),
                           "work_class":"refresh" if self.queue.priority(target)[0] else "operational",
                           **self.queue.discovery_status(target)})
                changed = True
            if changed or now-self.last_control >= HEARTBEAT_SECONDS:
                self.publish_control()
            self.errors = 0
        except (ArtifactError,ValueError,KeyError,TypeError,OSError,subprocess.SubprocessError) as error:
            self.errors += 1
            self.emit({"event":"helper_channel_retry","error":type(error).__name__,"attempt":self.errors,
                       **(error.details if isinstance(error,ArtifactError) else {})})
            if isinstance(error,ValueError) and str(error).startswith("Unexpected helper image dimensions:"):
                self.emit({"event":"helper_image_rejected","reason":str(error)})
            if self.errors >= 3:
                self.disable("helper_channel_failed")
        finally:
            self.polling = False

    def keep_alive(self):
        return not self.disabled and (bool(self.leases) or
                self.last_heartbeat is None and self.clock()-self.started < STARTUP_SECONDS)

    def close(self):
        self.disabled = True
        self.queue.tail_models = self.queue.takeover_models = frozenset()
        self.stop_transport()
        if self.staging:
            self.stage.wait()
        try:
            self.publish_control(stop=True)
        except (ArtifactError,OSError,ValueError,subprocess.SubprocessError):
            pass
