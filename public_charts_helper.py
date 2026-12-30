"""Optional compute-only runner. This process never authenticates to Drive."""
import argparse
import json
import math
import os
from pathlib import Path
import re
import time
from threading import RLock

from public_charts.artifacts import ArtifactError, GitHubArtifacts, validate_session
from public_charts import grib_stage, input_cache, laptop
from public_charts.parallel import LeadQueue, execute_leads
from public_charts.remote import (HEARTBEAT_SECONDS, MAX_HELPER_LEADS, POLL_SECONDS, SCHEMA, identity,
                                  image_size, pack_bundle, target_keys, validate_message)
from public_charts.resources import LaptopLease, ResourceSampler, WorkerMemoryBudget, worker_count

# Each control check is a GitHub API listing on the helper's default Actions token, which allows
# 1,000 requests per hour per repository; every 10 s keeps a full-length session well inside it.
CONTROL_POLL_SECONDS = 10
# A result bundle is uploaded up to this many times, waiting these seconds between attempts. A lead
# whose bundle still fails goes back to the main runner. Heartbeats try once: the next poll retries.
UPLOAD_ATTEMPTS = 3
UPLOAD_RETRY_SECONDS = (5, 15)


def prepare_worker_count(env=None):
    """Four on a GitHub runner, as the coordinator there; a laptop, with less memory, keeps two.

    The helper kept two when the coordinator got four (2026-11-19). On AIFS both were busy more than half of the
    time, and its short leads waited for them."""
    return 4 if (os.environ if env is None else env).get("RUNNER_ENVIRONMENT") == "github-hosted" else 2


def smoke_renderer(model, cycle, hour, root, existing, publish, **kwargs):
    """Transport verification only; never used for real forecast publication."""
    from PIL import Image
    from public_charts import policy
    from public_charts.producer import encode
    for index,key in enumerate(sorted(policy.expected_keys(model,cycle,hour)-existing)):
        product, domain = key.split("/")[-2:]
        path = Path(root) / "images" / (product+"-"+domain+".webp")
        image = Image.new("RGB",image_size(product,domain,model,cycle),"white")
        image.paste((0,80,180),(0,0,128,128))
        encode(image,path)
        publish(product,domain,path)
        if index == 0 and model == "gfs" and os.environ.get("HELPER_SMOKE") == "true":
            # Keep one real lease alive across progress heartbeats, not just a quick bundle.
            time.sleep(HEARTBEAT_SECONDS*2+5)
    return {"complete":True}


class HelperQueue(LeadQueue):
    def __init__(self, runtime):
        super().__init__([],set(),10000)
        self.runtime = runtime

    def next(self, active, **kwargs):
        with self.runtime.assignment_lock:
            target = super().next(active,**kwargs)
            if target is not None:
                lease = next((lease for lease in self.runtime.control.get("leases",[])
                              if lease["target"] == target),None)
                if lease is None or not self.runtime.startable(lease):
                    self.reclaim(target,unstarted=True)
                    return None
                self.runtime.tokens[identity(target)] = lease["id"]
            return target

    def finished(self, target, error):
        """A finished lead's lease ends with its final result, whatever the result is: only the coordinator
        starts the lead again, with a new lease. The base queue would retry a lead that waited for its
        surface inputs by itself; the coordinator had closed that lease, so the images went nowhere."""
        with self.runtime.assignment_lock:
            super().finished(target,error)
            token = self.runtime.tokens.get(identity(target))
            if token is not None:
                self.runtime.closed.add(self.runtime.lease_mark(token))
            with self.lock:
                queued = self.queues.get(target["model"])
                if queued and target in queued:
                    queued.remove(target)

    def adopt(self, lease):
        """Start a new lease from what the coordinator has: images it lacks are drawn (again), and it has
        already decided that the lead is due, whatever this helper's own earlier tries say."""
        target = lease["target"]
        lead, cycle = identity(target), identity(target)[:2]
        with self.lock:
            self.existing.difference_update(self.expected(target)-set(lease["existing"]))
            for key in (lead,cycle):
                self.retry_after.pop(key,None)
                self.blocked.discard(key)
            self.failures.pop(lead,None)
            self.failed_leads.pop(cycle,None)

    def reclaim(self, target, **kwargs):
        with self.runtime.assignment_lock:
            super().reclaim(target,**kwargs)
            self.runtime.tokens.pop(identity(target),None)


class ComputeHelper:
    def __init__(self, transport, session, code_sha, work, workers, *, smoke=False):
        self.transport, self.session, self.code_sha = transport, validate_session(session), code_sha
        self.work, self.workers, self.smoke = Path(work), workers, smoke
        self.parent_id = int(session.split("-")[0])
        self.control, self.tokens, self.waiting = {}, {}, {}
        self.assignment_lock, self.released = RLock(), set()
        self.progress_records = {}
        self.queue = HelperQueue(self)
        self.sequence, self.next_poll, self.last_heartbeat = 0, 0, 0
        self.next_control = 0
        self.started, self.latest_control = time.time(), ""
        use_laptop = (not smoke and os.environ.get("RUNNER_ENVIRONMENT")=="self-hosted"
                      and os.environ.get("CHART_CACHE_WORK")
                      and Path("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe").is_file())
        self.profile_path = laptop.profile_file(input_cache.storage_work(work)) if use_laptop else None
        profiles = laptop.load_profiles(self.profile_path) if self.profile_path else None
        self.memory_budget = WorkerMemoryBudget(workers,laptop_profiles=profiles,
            host_refresh=(lambda: laptop.windows_available_memory(force=True)) if use_laptop else None)
        self.reclaim = laptop.LaptopReclaim(input_cache.storage_work(work),self.memory_budget) if use_laptop else None
        self.transport_failures = 0
        self.returned = set()  # leases handed back after a failed upload; never taken up again
        # Leases (lease_mark) whose final result this helper has made, and those it has taken note of.
        self.closed, self.adopted = set(), set()

    def valid_lease(self, lease):
        return (lease["id"] not in self.returned
                and not self.control.get("stop") and time.time() < self.control.get("valid_until",0)
                and time.time() < lease["expires_at"] and time.time() < self.control.get("deadline",0))

    def lease_mark(self, token):
        """A lease the coordinator keeps for one more try (source_retry) counts as a new one."""
        return token, any(lease["id"] == token and bool(lease.get("source_retry"))
                          for lease in self.control.get("leases",[]))

    def startable(self, lease):
        return (self.valid_lease(lease) and not lease.get("revoke_requested")
                and self.lease_mark(lease["id"]) not in self.closed)

    def adopt_leases(self):
        """Take note of new leases; one whose lead is still being drawn waits for the next control."""
        for lease in self.control.get("leases",[]):
            mark = self.lease_mark(lease["id"])
            if mark not in self.adopted and identity(lease["target"]) not in self.queue.issued:
                self.adopted.add(mark)
                self.queue.adopt(lease)

    def can_schedule(self):
        """New leads may start: the coordinator's control is live and fewer than 350 artifacts were made.

        The helper has no clock limit of its own; the control deadline is the coordinator's deadline
        plus the lease allowance, so it works as long as the coordinator does."""
        if self.transport.created >= 350:
            return False
        return self.can_finish()

    def can_finish(self):
        """Leads the helper already holds may still be rendered and returned."""
        if not self.control:
            return time.time()-self.started < 180
        return not self.control.get("stop") and time.time() < self.control["valid_until"] and time.time() < self.control["deadline"]

    def upload(self, message, files=None, attempts=1):
        payload = {"schema":SCHEMA,"session":self.session,"code_sha":self.code_sha,**message}
        for attempt in range(1,attempts+1):
            # A failed or timed-out attempt may still have created its artifact, so each attempt takes a
            # new name; the coordinator reads every result name and ignores a bundle for a closed lease.
            name = f"chart-result-{self.session}-{self.sequence:06}"
            self.sequence += 1
            try:
                self.transport.upload(name,payload,files)
                return
            except (ArtifactError,OSError) as error:
                if attempt == attempts:
                    raise
                print(json.dumps({"event":"helper_upload_retry","kind":message.get("kind"),"attempt":attempt,
                                  "error":type(error).__name__,
                                  **(error.details if isinstance(error,ArtifactError) else {})}),flush=True)
                time.sleep(UPLOAD_RETRY_SECONDS[min(attempt,len(UPLOAD_RETRY_SECONDS))-1])

    def heartbeat(self, stopped=False):
        budget = self.memory_budget.snapshot()
        # A helper that takes no new leads reports no capacity, so its waiting leases go back.
        capacity = 0 if stopped or not self.can_schedule() else budget["capacity"]
        with self.assignment_lock:
            active = list(self.tokens.values())
            waiting = [lease["id"] for lease in self.control.get("leases",[])
                       if lease["id"] not in active and self.startable(lease)]
            released = list(self.released)
        candidates = self.control.get("candidates",[])
        trial = None
        if self.reclaim and not stopped and self.can_schedule() and not capacity and not self.control.get("leases"):
            trial = next((target for target in candidates if self.memory_budget.trial_fits(target)),None)
        self.upload({"kind":"heartbeat","generated_at":time.time(),"capacity":capacity,
                     "heavy_capacity":min(capacity,budget["heavy_workers"]),
                     "heavy_active_workers":budget["heavy_active_workers"],
                     "active":active,"waiting":waiting,"released":released,"stopped":stopped,"trial_target":trial,
                     "progress":{token:item for token,item in self.progress_records.items() if token in active}})
        self.last_heartbeat = time.time()

    def targets(self):
        return [lease["target"] for lease in self.control.get("leases",[])
                if self.startable(lease)]

    def target_valid(self,target):
        token=self.tokens.get(identity(target))
        return any(lease["id"] == token and self.valid_lease(lease) for lease in self.control.get("leases",[]))

    def poll_control(self):
        entries = self.transport.list(self.parent_id,f"chart-control-{self.session}-")
        if not entries:
            return
        latest = max(entries,key=lambda item:item["name"])
        if latest["name"] == self.latest_control:
            return
        message, files = self.transport.read(latest)
        validate_message(message,self.session,self.code_sha)
        if files or message.get("kind") != "control" or not isinstance(message.get("leases"),list) or len(message["leases"]) > MAX_HELPER_LEADS:
            raise ValueError("Invalid coordinator control")
        candidates = message.get("candidates",[])
        if not isinstance(candidates,list) or len(candidates) > MAX_HELPER_LEADS:
            raise ValueError("Invalid helper candidates")
        for candidate in candidates:
            target_keys(candidate)
        times = [message.get(key) for key in ("generated_at","valid_until","deadline")]
        if (type(message.get("stop")) is not bool
                or any(type(value) not in (int,float) or not math.isfinite(value) for value in times)
                or times[0] > time.time()+30 or not times[0] <= times[1] <= times[0]+120):
            raise ValueError("Invalid coordinator control deadline")
        tokens, targets = set(), set()
        for lease in message["leases"]:
            allowed = target_keys(lease["target"])
            if (not isinstance(lease.get("id"),str) or not re.fullmatch(r"[a-f0-9]{32}",lease["id"])
                    or lease["id"] in tokens or identity(lease["target"]) in targets
                    or not isinstance(lease.get("existing"),list) or not set(lease["existing"]) <= allowed
                    or not isinstance(lease.get("published",lease["existing"]),list)
                    or not set(lease.get("published",lease["existing"])) <= allowed
                    or type(lease.get("expires_at")) not in (int,float) or not math.isfinite(lease["expires_at"])
                    or lease["expires_at"] > message["deadline"]):
                raise ValueError("Invalid coordinator lease")
            tokens.add(lease["id"])
            targets.add(identity(lease["target"]))
        with self.assignment_lock:
            self.control, self.latest_control = message, latest["name"]
            self.released = {lease["id"] for lease in message["leases"]
                             if lease.get("revoke_requested") and lease["id"] not in self.tokens.values()}
            with self.queue.lock:
                self.adopt_leases()
                for lease in message["leases"]:
                    self.queue.existing.update(lease["existing"])
                    self.queue.mark_published(lease.get("published",lease["existing"]))

    def flush(self, key):
        target, staged, at = self.waiting.pop(key)
        token = self.tokens.get(key)
        lease = next((lease for lease in self.control.get("leases",[]) if lease["id"] == token),None)
        if lease is not None and self.valid_lease(lease):
            message, files = pack_bundle(token,target,staged)
            try:
                self.upload(message,files,attempts=UPLOAD_ATTEMPTS)
            except (ArtifactError,OSError) as error:
                self.return_lead(key,token,target,error)
                return
        elif token is not None and not staged.get("partial"):
            # The final result was not sent (the coordinator's control had lapsed): if the lease is still there when the
            # control comes back, the lead starts again from what the coordinator has.
            with self.assignment_lock:
                mark = self.lease_mark(token)
                self.closed.discard(mark)
                self.adopted.discard(mark)
        if not staged.get("partial"):
            self.tokens.pop(key,None)

    def return_lead(self, key, token, target, error):
        """Hand a lead whose bundle could not be uploaded back to the main runner.

        The helper drops the lead, so later bundles for it are not sent. If even the small return
        message fails, the transport is down: the helper takes no new leads, and the coordinator
        reclaims its leases when the heartbeats stop."""
        with self.assignment_lock:
            self.tokens.pop(key,None)
            self.returned.add(token)
        print(json.dumps({"event":"helper_bundle_upload_failed",**target,"lease":token,"error":type(error).__name__,
                          **(error.details if isinstance(error,ArtifactError) else {})}),flush=True)
        message = {"kind":"bundle","lease":token,"target":target,"artifacts":[],"partial":False,
                   "error":{"type":"NotReady","pending":True,"reason":"helper_upload_failed"},
                   "result":{},"render_seconds":0,"prefetch_seconds":0}
        try:
            self.upload(message,attempts=UPLOAD_ATTEMPTS)
        except (ArtifactError,OSError):
            self.control = {"stop":True}

    def consume(self, target, staged):
        if staged["artifacts"]:
            self.progress({**target,"event":"image_encoded"})
        key = identity(target)
        if key in self.waiting:
            previous = self.waiting[key][1]
            kept = {name:previous[name] for name in ("hand_over","fields") if previous.get(name)}
            staged = {**kept,**staged,"artifacts":previous["artifacts"]+staged["artifacts"]}
        self.waiting[key] = (target,staged,time.time())
        if len(staged["artifacts"]) >= 4 or not staged.get("partial"):
            self.flush(key)

    def progress(self, event):
        token = self.tokens.get(identity(event)) if all(name in event for name in ("model","cycle","hour")) else None
        if token and event.get("event") in {"prefetch_ready","inputs_ready","product_finished","image_encoded","diagnostic_step_ready"}:
            previous = self.progress_records.get(token,{"sequence":0})
            self.progress_records[token] = {"sequence":previous["sequence"]+1,"at":time.time()}
        print(json.dumps(event),flush=True)

    def tick(self):
        now = time.time()
        if now < self.next_poll:
            return
        self.next_poll = now+POLL_SECONDS
        try:
            polled = now >= self.next_control
            if polled:
                self.next_control = now+CONTROL_POLL_SECONDS
                self.poll_control()
            if not self.control:
                return
            if self.reclaim and self.can_schedule():
                candidates = self.control.get("candidates",[])
                leases = self.targets()
                waiting = [target for target in leases if not self.memory_budget.running(target)]
                self.reclaim.maybe_start(candidates+waiting,[target["cycle"] for target in candidates+leases])
            for key, (_,_,at) in list(self.waiting.items()):
                if now-at >= 10:
                    self.flush(key)
            if now-self.last_heartbeat >= HEARTBEAT_SECONDS:
                self.heartbeat()
            if polled:
                self.transport_failures = 0
        except (ArtifactError,ValueError,KeyError,TypeError,OSError) as error:
            self.next_control = 0  # a failed exchange is retried on the next 5-second tick
            self.transport_failures += 1
            print(json.dumps({"event":"helper_transport_retry","error":type(error).__name__,"attempt":self.transport_failures,
                              **(error.details if isinstance(error,ArtifactError) else {})}),flush=True)
            if self.transport_failures >= 3:
                self.control = {"stop":True}

    def run(self):
        lease, sampler = LaptopLease(), ResourceSampler()
        if not lease.acquire():
            return 0
        sampler.start()
        try:
            self.tick()
            print(json.dumps({"event":"helper_runtime","workers":self.workers,"session":self.session,"smoke":self.smoke,
                              "heavy_workers":self.memory_budget.snapshot()["heavy_workers"],
                              "resource_policy":"laptop_learned_headroom" if self.reclaim else "measured_worker_memory",
                              "loaded_memory_profiles":len(self.memory_budget.laptop_profiles or {}),
                              "idle_policy":"coordinator_lifetime"}),flush=True)
            if self.reclaim:
                print(json.dumps({"event":"laptop_memory_state","phase":"start",**laptop.memory_state()}),flush=True)
            # Missing inputs are normal; healthy coordinator control keeps the helper waiting.
            execute_leads(self.queue,self.work,self.workers,self.consume,streaming=True,
                          prefetch=not self.smoke, renderer=smoke_renderer if self.smoke else None,
                          refresh=self.targets,refresh_seconds=5,keep_alive=self.can_schedule,
                          can_schedule=self.can_schedule,can_finish=self.can_finish,on_idle=self.tick,
                          target_valid=self.target_valid,
                          progress=self.progress,memory_budget=self.memory_budget,
                          prepare_workers=prepare_worker_count(),
                          helper_memory_wait=30 if self.reclaim else None)
            for key in list(self.waiting):
                self.flush(key)
            if self.control:
                try:
                    self.heartbeat(stopped=True)
                except (ArtifactError,OSError) as error:
                    # The coordinator reclaims the leases when it stops hearing from the helper.
                    print(json.dumps({"event":"helper_final_heartbeat_failed","error":type(error).__name__}),flush=True)
        finally:
            lease.close()
            if self.profile_path:
                try:
                    laptop.save_profiles(self.profile_path,self.memory_budget.laptop_profiles)
                except OSError as error:
                    print(json.dumps({"event":"laptop_memory_profile_save_skipped",
                                      "error":type(error).__name__}),flush=True)
            if self.reclaim:
                print(json.dumps({"event":"laptop_memory_state","phase":"end",**laptop.memory_state()}),flush=True)
            print(json.dumps({"event":"helper_resources",**sampler.finish(),**self.memory_budget.summary()}),flush=True)
        return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session",required=True)
    parser.add_argument("--code-sha",required=True)
    parser.add_argument("--workdir",type=Path,required=True)
    parser.add_argument("--smoke",action="store_true")
    args = parser.parse_args()
    if any(name.startswith(("PUBLIC_CHARTS_DRIVE", "PUBLIC_CHARTS_R2")) for name in os.environ):
        raise RuntimeError("Compute helper must not receive Drive or R2 credentials")
    # What the guidance needs of each lead goes back with the images (grib_stage.Spool).
    os.environ[grib_stage.SPOOL_ENV] = str(args.workdir.resolve()/"grib-spool")
    workers = 2 if args.smoke else worker_count()
    return ComputeHelper(GitHubArtifacts(),args.session,args.code_sha,args.workdir,workers,smoke=args.smoke).run()


if __name__ == "__main__":
    raise SystemExit(main())
