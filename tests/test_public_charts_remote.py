import copy
from collections import deque
import hashlib
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import zipfile

from PIL import Image

from public_charts import policy
from public_charts.artifacts import ArtifactError, GitHubArtifacts, unpack
from public_charts.parallel import LeadQueue
from public_charts.remote import (RemoteCoordinator, SCHEMA, identity, import_bundle, pack_bundle)
from public_charts_action import action_args

SESSION, SHA = "12345-1", "a"*40


def target(model="gfs",hour=0):
    return {"model":model,"cycle":"2026111612","hour":hour}


def message(kind, **fields):
    return {"schema":SCHEMA,"session":SESSION,"code_sha":SHA,"kind":kind,**fields}


class FakeArtifacts:
    def __init__(self):
        self.created, self.entries, self.payloads, self.controls = 0, [], {}, []
        self.cancelled, self.dispatched = [], []

    def upload(self,name,payload,files=None):
        self.created += 1
        self.controls.append(copy.deepcopy(payload))
        return self.created

    def dispatch_helper(self,*args):
        self.dispatched.append(args)

    def helper_run(self,session):
        return {"id":42}

    def list(self,run_id,prefix):
        return list(self.entries)

    def read(self,item):
        return copy.deepcopy(self.payloads[item["id"]])

    def delete(self,artifact_id):
        self.entries = [item for item in self.entries if item["id"] != artifact_id]

    def cancel(self,run_id):
        self.cancelled.append(run_id)

    def push(self,payload,files=None):
        item = {"id":len(self.payloads)+100,"name":f"chart-result-{SESSION}-{len(self.payloads):06}"}
        self.entries.append(item)
        self.payloads[item["id"]] = (payload,files or {})


class RemoteQueueTests(unittest.TestCase):
    def test_two_render_pools_claim_eight_distinct_leads_across_refresh(self):
        targets = [target(hour=h) for h in range(0,24,3)]
        queue = LeadQueue(targets,set(),100)
        queue.model_parallel_limit = 4
        local, remote = set(), set()
        for _ in range(4):
            local.add(identity(queue.next(local)))
        queue.refresh(targets)
        for _ in range(4):
            remote.add(identity(queue.next(remote)))
        self.assertFalse(local & remote)
        self.assertEqual(len(local | remote),8)

    def test_readiness_probe_is_shared_across_both_pools(self):
        queue = LeadQueue([target(),target(hour=3)],set(),100)
        queue.readiness_gate = True
        queue.model_parallel_limit = 4
        self.assertEqual(queue.next(set(),preparing=True),target())
        self.assertIsNone(queue.next(set(),preparing=True))
        queue.ready_cycles.add(("gfs","2026111612"))
        self.assertEqual(queue.next(set(),preparing=True),target(hour=3))

    def test_empty_helper_queue_accepts_a_new_model_after_refresh(self):
        queue = LeadQueue([],set(),100)
        queue.refresh([target()])
        self.assertEqual(queue.next(set()),target())


class RemoteCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.clock = 100.
        self.transport, self.received, self.events = FakeArtifacts(), [], []
        self.queue = LeadQueue([target(),target("aifs")],set(),100)
        self.queue.model_parallel_limit = 4
        self.broker = RemoteCoordinator(self.transport,SESSION,SHA,self.queue,self.temp.name,
                                       lambda target,staged:self.received.append((target,staged)),
                                       clock=lambda:self.clock,emit=self.events.append)
        self.broker.start()

    def heartbeat(self,**extra):
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=2,heavy_capacity=1,active=[],**extra))
        self.broker.tick()

    def test_offline_helper_leases_are_reclaimed_without_publishing(self):
        self.heartbeat()
        self.assertEqual(len(self.broker.leases),2)
        self.clock += 91
        self.broker.tick()
        self.assertTrue(self.broker.disabled)
        self.assertFalse(self.broker.leases)
        self.assertFalse(self.received)
        self.assertEqual({identity(self.queue.next(set())),identity(self.queue.next(set()))},
                         {identity(target()),identity(target("aifs"))})
        self.assertEqual(self.transport.cancelled,[42])

    def test_a_helper_still_uploading_is_not_lost_while_its_results_wait_to_be_read(self):
        from datetime import datetime, timezone
        def created(at):
            return datetime.fromtimestamp(at,timezone.utc).isoformat().replace("+00:00","Z")
        self.heartbeat()
        leased = set(self.broker.leases)
        self.clock += 91
        # The coordinator only now reads a heartbeat made 91 s ago, but the listing shows a result created 6 s ago.
        self.transport.push(message("heartbeat",generated_at=100.,capacity=2,heavy_capacity=1,active=[]))
        self.transport.entries[-1]["created_at"] = created(185.)
        self.broker.tick()
        self.assertFalse(self.broker.disabled)
        self.assertEqual(set(self.broker.leases),leased)
        self.clock += 90
        self.broker.tick()
        self.assertTrue(self.broker.disabled)
        self.assertIn({"event":"helper_disabled","reason":"helper_heartbeat_lost","session":SESSION},self.events)

    def test_upload_times_count_only_for_the_current_session_and_with_a_time_zone(self):
        self.broker.note_uploads([{"created_at":"1970-01-01T00:02:30Z"}],"12345-1-2")
        self.broker.note_uploads([{"created_at":"1970-01-01T00:02:30"},{"created_at":None},{}],SESSION)
        self.assertIsNone(self.broker.last_upload)
        self.broker.note_uploads([{"created_at":"1970-01-01T00:02:30Z"},{"created_at":"1970-01-01T00:59:00Z"}],SESSION)
        self.assertEqual(self.broker.last_upload,100.)  # never later than the coordinator's own clock

    def test_never_started_helper_does_not_reserve_local_work(self):
        self.clock += 181
        self.broker.tick()
        self.assertTrue(self.broker.disabled)
        self.assertFalse(self.queue.issued)
        self.assertIsNotNone(self.queue.next(set()))

    def test_trial_offer_is_nonexclusive_and_only_claims_one_current_candidate(self):
        self.assertIn(target("aifs"),self.transport.controls[-1]["candidates"])
        self.assertFalse(self.queue.issued)
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=0,active=[],
                                    trial_target=target("aifs")))
        self.broker.tick()
        self.assertEqual([lease["target"] for lease in self.broker.leases.values()],[target("aifs")])
        self.assertEqual(self.queue.next(set()),target())

    def test_trial_offer_cannot_reassign_a_lead_already_claimed_by_github(self):
        self.assertEqual(self.queue.next(set()),target())
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=0,active=[],
                                    trial_target=target()))
        self.broker.tick()
        self.assertFalse(self.broker.leases)
        self.assertEqual(self.queue.next(set()),target("aifs"))

    def test_prepared_memory_deferral_returns_to_github_without_source_backoff(self):
        self.heartbeat()
        lease = next(iter(self.broker.leases.values()))
        lead = lease["target"]
        staged = {"artifacts":[],"partial":False,"result":{},"error":{
            "type":"SourceDeferred","pending":True,"phase":"surface","reason":"helper_memory_pressure"}}
        bundle, files = pack_bundle(lease["id"],lead,staged)
        self.transport.push(message("bundle",**{key:value for key,value in bundle.items() if key != "kind"}),files)
        self.clock += 5
        self.broker.tick()
        self.assertNotIn(lease["id"],self.broker.leases)
        self.assertIsNone(self.queue.next(set(),remote=True))
        self.assertEqual(self.queue.next(set()),lead)

    def test_a_bundle_the_helper_could_not_upload_returns_its_lead_to_github(self):
        self.heartbeat()
        lease = next(iter(self.broker.leases.values()))
        lead = lease["target"]
        staged = {"artifacts":[],"partial":False,"result":{},"error":{
            "type":"NotReady","pending":True,"reason":"helper_upload_failed"}}
        bundle, files = pack_bundle(lease["id"],lead,staged)
        self.transport.push(message("bundle",**{key:value for key,value in bundle.items() if key != "kind"}),files)
        self.clock += 5
        self.broker.tick()
        self.assertNotIn(lease["id"],self.broker.leases)
        self.assertEqual(self.broker.model_failures,{})
        self.assertIn({"event":"helper_upload_lease_returned",**lead},self.events)
        self.assertIsNone(self.queue.next(set(),remote=True))
        self.assertEqual(self.queue.next(set()),lead)

    def test_helper_receives_operational_work_before_existing_image_refresh(self):
        self.queue.mark_published(policy.expected_keys("gfs","2026111612",0))
        self.heartbeat()
        leases=list(self.broker.leases.values())
        self.assertEqual(leases[0]["target"],target("aifs"))
        self.assertEqual(leases[0]["published"],[])
        self.assertEqual(set(leases[1]["published"]),policy.expected_keys("gfs","2026111612",0))

    def test_memory_capacity_drop_keeps_inflight_leases_and_recovers(self):
        self.heartbeat()
        leased=set(self.broker.leases)
        self.queue.refresh([target(),target("aifs"),target("icon"),target("cmc")])
        self.clock+=6
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=0,heavy_capacity=0,
                                    active=list(leased),stopped=False))
        self.broker.tick()
        self.assertEqual(set(self.broker.leases),leased)
        self.assertFalse(self.broker.disabled)
        self.clock+=6
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=4,heavy_capacity=4,
                                    active=list(leased),stopped=False))
        self.broker.tick()
        self.assertEqual(len(self.broker.leases),4)
        self.assertTrue(leased <= set(self.broker.leases))

    def test_waiting_lease_returns_only_after_explicit_unstarted_acknowledgement(self):
        self.heartbeat()
        tokens=list(self.broker.leases)
        waiting,active=tokens[0],tokens[1]
        self.clock+=46
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=1,heavy_capacity=1,
                                    active=[active],waiting=[waiting],released=[]))
        self.broker.tick()
        self.assertTrue(self.broker.leases[waiting]["revoke_requested"])
        self.assertIn(identity(self.broker.leases[waiting]["target"]),self.queue.issued)
        self.assertEqual(len(self.broker.leases),2)
        item=self.broker.leases[waiting]["target"]
        self.clock+=6
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=1,heavy_capacity=1,
                                    active=[active],waiting=[],released=[waiting]))
        self.broker.tick()
        self.assertNotIn(waiting,self.broker.leases)
        self.assertEqual(self.queue.next(set()),item)
        self.assertIn(active,self.broker.leases)

    def test_started_during_revocation_is_not_reclaimed(self):
        self.heartbeat()
        tokens=list(self.broker.leases)
        self.clock+=46
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=1,heavy_capacity=1,
                                    active=[tokens[0]],waiting=[tokens[1]]))
        self.broker.tick()
        self.clock+=6
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=0,heavy_capacity=0,
                                    active=tokens,waiting=[],released=[]))
        self.broker.tick()
        self.assertEqual(set(self.broker.leases),set(tokens))
        self.assertFalse(any(event["event"]=="helper_unstarted_reclaimed" for event in self.events))

    def test_stale_session_is_rejected_without_consuming_output(self):
        self.transport.push({**message("heartbeat",capacity=2),"session":"999-1"})
        for _ in range(3):
            self.broker.tick()
            self.clock += 6
        self.assertTrue(self.broker.disabled)
        self.assertFalse(self.received)

    def test_stopped_helper_returns_unfinished_claims(self):
        self.heartbeat()
        self.clock += 6
        self.heartbeat(stopped=True)
        self.assertTrue(self.broker.disabled)
        self.assertFalse(self.queue.issued)

    def relaunching(self, relaunches=1):
        self.broker.relaunches_left = relaunches
        self.heartbeat()
        self.clock += 6
        self.heartbeat(stopped=True)

    def test_stopped_helper_is_relaunched_with_a_new_session(self):
        self.relaunching()
        self.assertFalse(self.broker.disabled)
        self.assertEqual(self.broker.session,SESSION+"-2")
        self.assertEqual([args[0] for args in self.transport.dispatched],[SESSION,SESSION+"-2"])
        self.assertTrue(any(event["event"] == "helper_relaunched" for event in self.events))
        self.assertFalse(self.queue.issued)
        # The new session's heartbeat takes the reclaimed leads.
        self.clock += 6
        self.transport.entries = []
        self.transport.push({**message("heartbeat",generated_at=self.clock,capacity=2,heavy_capacity=1,
                                       active=[],stopped=False),"session":SESSION+"-2"})
        self.broker.tick()
        self.assertEqual(len(self.broker.leases),2)
        self.assertEqual(self.transport.controls[-1]["session"],SESSION+"-2")

    def test_no_relaunch_near_the_coordinator_deadline(self):
        self.clock = self.broker.deadline-299-6
        self.relaunching()
        self.assertTrue(self.broker.disabled)
        self.assertEqual(len(self.transport.dispatched),1)

    def test_no_relaunch_without_helper_work(self):
        self.broker.relaunches_left = 1
        self.broker.models = frozenset({"icon"})
        self.heartbeat(stopped=True)
        self.assertTrue(self.broker.disabled)
        self.assertEqual(len(self.transport.dispatched),1)

    def test_relaunches_are_limited(self):
        self.relaunching(relaunches=1)
        self.clock += 6
        self.transport.entries = []
        self.transport.push({**message("heartbeat",generated_at=self.clock,capacity=0,heavy_capacity=0,
                                       active=[],stopped=True),"session":SESSION+"-2"})
        self.broker.tick()
        self.assertTrue(self.broker.disabled)
        self.assertEqual(len(self.transport.dispatched),2)

    def test_background_transport_restarts_for_the_relaunched_session(self):
        broker = RemoteCoordinator(self.transport,SESSION,SHA,self.queue,self.temp.name,
                                   lambda target,staged:None,clock=lambda:self.clock,
                                   emit=self.events.append,background=True,relaunches=1)
        # Pushed first, so the transport thread's first listing already finds it.
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=0,heavy_capacity=0,
                                    active=[],stopped=True))
        broker.start()
        self.addCleanup(broker.close)
        old_thread = broker.io_thread
        give_up = time.monotonic()+5
        while broker.session == SESSION and time.monotonic() < give_up:
            broker.next_poll = 0
            broker.tick()
            time.sleep(.05)
        self.assertEqual(broker.session,SESSION+"-2")
        self.assertFalse(broker.disabled)
        self.assertFalse(old_thread.is_alive())
        self.assertTrue(broker.io_thread.is_alive())

    def test_relaunched_session_ids_are_valid(self):
        from public_charts.artifacts import validate_session
        self.assertEqual(validate_session("123-1-2"),"123-1-2")
        for bad in ("123-1-0","123-1-2-3","123"):
            with self.assertRaises(ValueError):
                validate_session(bad)

    def test_no_assignments_or_callbacks_after_coordinator_close(self):
        self.heartbeat()
        self.broker.close()
        self.assertTrue(self.transport.controls[-1]["stop"])
        self.clock += 6
        self.broker.tick()
        self.assertFalse(self.received)

    def test_partial_results_publish_before_final_receipt_releases_claim(self):
        self.heartbeat()
        token, lease = next(iter(self.broker.leases.items()))
        path = Path(self.temp.name)/"sample.webp"
        Image.new("RGB",(910,660),"white").save(path,"WEBP",lossless=True)
        staged = {"artifacts":[{"product":"gph500","domain":"asia","alias_of":None,"path":str(path)}],
                  "partial":True,"error":None,"result":{}}
        bundle, paths = pack_bundle(token,lease["target"],staged)
        self.transport.push(message("bundle",**{k:v for k,v in bundle.items() if k != "kind"}),
                            {name:Path(file).read_bytes() for name,file in paths.items()})
        self.clock += 6
        self.broker.tick()
        self.assertEqual(len(self.received),1)
        self.assertTrue(self.received[0][1]["partial"])
        self.assertIn(token,self.broker.leases)
        self.queue.existing.update(policy.expected_keys(*identity(lease["target"])))
        self.transport.push(message("bundle",lease=token,target=lease["target"],artifacts=[],partial=False,
                                    error=None,result={"complete":True}))
        self.clock += 6
        self.broker.tick()
        self.assertEqual(len(self.received),2)
        self.assertNotIn(token,self.broker.leases)
        self.assertNotIn(identity(lease["target"]),self.queue.issued)

    def test_expired_lease_is_reclaimed_and_late_output_cannot_publish(self):
        self.heartbeat()
        token, lease = next(iter(self.broker.leases.items()))
        self.clock += 601
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=2,heavy_capacity=1,
                                    active=list(self.broker.leases)))
        self.broker.tick()
        self.assertNotIn(token,self.broker.leases)
        self.assertFalse(self.broker.disabled)
        self.transport.push(message("bundle",lease=token,target=lease["target"],artifacts=[],partial=False,
                                    error=None,result={"complete":True}))
        self.clock += 6
        self.broker.tick()
        self.assertFalse(self.received)
        self.assertIsNotNone(self.queue.next(set()))

    def test_nonfinite_heartbeat_is_rejected(self):
        self.transport.push(message("heartbeat",generated_at=float("nan"),capacity=2,heavy_capacity=1,active=[]))
        self.broker.tick()
        self.assertIsNone(self.broker.last_heartbeat)
        self.assertFalse(self.queue.issued)


class HelperModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.clock = 100.
        self.transport, self.received, self.events = FakeArtifacts(), [], []

    def broker(self, targets, **options):
        self.queue = LeadQueue(targets,set(),100)
        self.queue.model_parallel_limit = 4
        broker = RemoteCoordinator(self.transport,SESSION,SHA,self.queue,self.temp.name,
                                   lambda target,staged:self.received.append((target,staged)),
                                   clock=lambda:self.clock,emit=self.events.append,runner="github-hosted",**options)
        broker.start()
        return broker

    def heartbeat(self, broker, capacity=2, active=None):
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=capacity,heavy_capacity=capacity,
                                    active=list(broker.leases) if active is None else active))
        broker.tick()
        self.clock += 6

    def deferred(self, broker, token):
        lease = broker.leases[token]
        self.transport.push(message("bundle",lease=token,target=lease["target"],artifacts=[],partial=False,
                                    error={"type":"SourceDeferred","pending":True,"reason":"source_transfer_budget"},
                                    result={}))
        broker.tick()
        self.clock += 6

    def test_background_transport_keeps_slow_artifact_calls_off_the_publisher(self):
        gate, read = threading.Event(), self.transport.read

        def slow_read(item):
            gate.wait(10)
            return read(item)
        self.transport.read = slow_read
        self.transport.push(message("heartbeat",generated_at=self.clock,capacity=1,heavy_capacity=1,active=[]))
        broker = self.broker([target("aifs",h) for h in (0,6)],models={"aifs"},background=True)
        self.addCleanup(broker.close)
        started = time.monotonic()
        broker.tick()
        self.assertLess(time.monotonic()-started,1)
        self.assertFalse(broker.leases)

        def settle(done):
            deadline = time.monotonic()+10
            while not done():
                self.assertLess(time.monotonic(),deadline)
                broker.tick()
                time.sleep(.05)
        gate.set()
        settle(lambda: broker.leases)
        self.assertEqual([lease["target"] for lease in broker.leases.values()],[target("aifs")])
        settle(lambda: self.transport.controls[-1]["leases"] and not self.transport.entries)
        broker.close()
        self.assertIsNone(broker.io_thread)
        self.assertTrue(self.transport.controls[-1]["stop"])

    def test_hosted_helper_takes_and_previews_only_its_models(self):
        broker = self.broker([target("cmc"),target("gfs"),target("aifs"),target("aifs",6)],models={"aifs"})
        self.assertEqual({item["model"] for item in self.transport.controls[-1]["candidates"]},{"aifs"})
        self.heartbeat(broker)
        self.assertEqual({lease["target"]["model"] for lease in broker.leases.values()},{"aifs"})
        self.assertEqual(self.queue.next(set())["model"],"cmc")

    def test_trial_model_gets_one_lead_and_returns_to_github_after_a_helper_failure(self):
        broker = self.broker([target("cmc",h) for h in (3,6,9)],models={"aifs"},trial_models={"cmc"})
        self.heartbeat(broker,capacity=3)
        self.assertEqual([lease["target"] for lease in broker.leases.values()],[target("cmc",3)])
        self.deferred(broker,next(iter(broker.leases)))
        self.assertFalse(broker.leases)
        self.assertEqual(broker.helper_models(),frozenset({"aifs"}))
        self.heartbeat(broker,capacity=3)
        self.assertFalse(broker.leases)
        self.assertIn({"event":"helper_model_withdrawn","model":"cmc","failures":1,"trial":True},self.events)
        self.assertEqual(self.queue.next(set()),target("cmc",6))

    def test_a_lead_the_helper_let_expire_is_not_leased_to_it_again(self):
        broker = self.broker([target("aifs"),target("aifs",6)],models={"aifs"})
        self.heartbeat(broker,capacity=1)
        token = next(iter(broker.leases))
        failed = broker.leases[token]["target"]
        self.clock += 601
        self.heartbeat(broker,capacity=1,active=[])
        self.assertNotIn(failed,[lease["target"] for lease in broker.leases.values()])
        self.assertTrue(broker.leases)
        self.assertEqual(broker.helper_models(),frozenset({"aifs"}),"one failure keeps a proven model")
        self.assertEqual(self.queue.next(set()),failed)

    def test_two_failures_withdraw_a_proven_model_for_the_rest_of_the_run(self):
        broker = self.broker([target("aifs",h) for h in (0,6,12)],models={"aifs"})
        self.heartbeat(broker,capacity=2)
        for token in list(broker.leases):
            self.deferred(broker,token)
        self.assertEqual(broker.helper_models(),frozenset())
        self.heartbeat(broker,capacity=2)
        self.assertFalse(broker.leases)

    def test_not_yet_posted_source_is_not_a_helper_failure(self):
        broker = self.broker([target("aifs")],models={"aifs"})
        self.heartbeat(broker,capacity=1)
        token = next(iter(broker.leases))
        self.transport.push(message("bundle",lease=token,target=target("aifs"),artifacts=[],partial=False,
                                    error={"type":"NotReady","pending":True},result={}))
        broker.tick()
        self.assertFalse(self.queue.remote_excluded)
        self.assertEqual(broker.model_failures,{})

    def test_helper_prefers_a_model_github_is_not_working_on(self):
        broker = self.broker([target("aifs",h) for h in (0,6,12,18)]+[target("ukmo",0)],models={"aifs","ukmo"})
        self.assertEqual(self.queue.next(set()),target("aifs"))
        self.heartbeat(broker,capacity=1)
        self.assertEqual([lease["target"] for lease in broker.leases.values()],[target("ukmo")])

    def test_on_a_shared_model_both_pools_start_from_the_front(self):
        broker = self.broker([target("aifs",h) for h in (0,6,12,18)],models={"aifs"})
        self.assertEqual(self.queue.next(set()),target("aifs"))
        self.heartbeat(broker,capacity=1)
        self.assertEqual([lease["target"] for lease in broker.leases.values()],[target("aifs",6)])
        self.assertEqual(self.queue.next(set()),target("aifs",12))

    def test_a_model_is_split_only_while_the_helper_runs_and_is_proven_on_it(self):
        broker = self.broker([target("aifs",h) for h in (0,6)]+[target("cmc",0)],models={"aifs"},trial_models={"cmc"})
        self.assertEqual(self.queue.tail_models,frozenset())
        self.heartbeat(broker,capacity=2)
        self.assertEqual(self.queue.tail_models,frozenset({"aifs"}))
        broker.close()
        self.assertEqual(self.queue.tail_models,frozenset())

    def test_both_pools_take_ecmwf_from_the_front(self):
        evening = [{"model":"ecmwf","cycle":"2026122306","hour":h} for h in range(0,25,3)]
        broker = self.broker([*evening,target("aifs",0)],models={"aifs","ecmwf"})
        self.heartbeat(broker,capacity=4)
        self.assertEqual(self.queue.tail_models,frozenset({"aifs"}))
        leased = [lease["target"]["hour"] for lease in broker.leases.values() if lease["target"]["model"] == "ecmwf"]
        self.assertEqual(leased,[0,3,6,9],"a regular model is not held to one lead")
        self.assertEqual([self.queue.next(set())["hour"] for _ in range(3)],[12,15,18])
        broker.close()

    def test_ecmwf_leads_the_helper_cannot_take_stay_in_lead_order(self):
        noon = [{"model":"ecmwf","cycle":"2026122312","hour":h} for h in range(252,361,12)]
        with patch.dict("os.environ",{"ECMWF_APIHUB":"on","KMA_APIHUB_AUTH_KEY":"test"}):
            broker = self.broker(noon,models={"ecmwf"})
            self.heartbeat(broker,capacity=4)
            self.assertFalse(broker.leases)
            self.assertEqual([self.queue.next(set())["hour"] for _ in range(3)],[252,264,276])
            broker.close()

    def test_a_faster_runner_takes_the_front_and_the_change_is_reported(self):
        broker = self.broker([target("aifs",h) for h in (0,6,12,18)],models={"aifs"})
        self.queue.lead_seconds = {"local":{"aifs":[60,70,80]},"remote":{"aifs":[300,280,320]}}
        self.heartbeat(broker,capacity=1)
        self.assertIn({"event":"lead_front_pool_changed","model":"aifs","front":"local",
                       "local_median_seconds":70,"remote_median_seconds":300},self.events)
        self.assertEqual([lease["target"]["hour"] for lease in broker.leases.values()],[18])
        self.assertEqual(self.queue.next(set()),target("aifs",0))
        broker.close()

    def test_near_the_lease_limit_only_models_that_can_finish_go_to_the_helper(self):
        broker = self.broker([target("aifs",0),target("ukmo",6)],models={"aifs","ukmo"})
        self.queue.lead_seconds = {"local":{},"remote":{"aifs":deque([200,240]),"ukmo":deque([300,620])}}
        self.clock = broker.deadline+480-600
        self.assertEqual(broker.assignable_models(self.clock),{"aifs"})
        self.queue.lead_seconds["remote"].pop("aifs")
        self.assertEqual(broker.assignable_models(self.clock),{"aifs"})
        self.clock += 1
        self.assertEqual(broker.assignable_models(self.clock),frozenset())
        self.clock = broker.deadline+480-1200
        self.assertEqual(broker.assignable_models(self.clock),{"aifs","ukmo"})
        broker.close()

    def test_hosted_helper_model_configuration(self):
        from public_charts.remote import helper_model_config
        self.assertEqual(helper_model_config("laptop",{"HOSTED_HELPER_MODELS":"aifs"}),(None,frozenset()))
        self.assertEqual(helper_model_config("github-hosted",{}),(frozenset({"aifs","ukmo"}),frozenset()))
        self.assertEqual(helper_model_config("github-hosted",{"HOSTED_HELPER_MODELS":" AIFS, icon ,bogus",
                                                              "HOSTED_HELPER_TRIAL_MODELS":"cmc,gfs"}),
                         (frozenset({"aifs","icon"}),frozenset({"cmc","gfs"})))

class BundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        path = self.root/"sample.webp"
        Image.new("RGB",(910,660),"white").save(path,"WEBP",lossless=True)
        self.staged = {"artifacts":[{"product":"gph500","domain":"asia","alias_of":None,"path":str(path)}],
                       "result":{"complete":True},"error":None}
        self.lease = {"id":"b"*32,"target":target()}
        self.bundle, paths = pack_bundle(self.lease["id"],target(),self.staged)
        self.files = {name:Path(path).read_bytes() for name,path in paths.items()}

    def test_verified_bytes_are_staged_in_the_coordinators_existing_upload_path(self):
        result = import_bundle(self.bundle,self.files,self.lease,self.root)
        self.assertEqual(Path(result["artifacts"][0]["path"]).read_bytes(),next(iter(self.files.values())))
        self.assertIn("/staged/",Path(result["artifacts"][0]["path"]).as_posix())

    def test_corrupt_hash_wrong_task_or_extra_file_is_rejected(self):
        broken = copy.deepcopy(self.bundle)
        broken["artifacts"][0]["sha256"] = "0"*64
        for payload, files, lease in ((broken,self.files,self.lease),
                                     (self.bundle,self.files,{**self.lease,"target":target(hour=3)}),
                                     (self.bundle,{**self.files,"extra.webp":b"bad"},self.lease)):
            with self.subTest(payload=payload["target"]),self.assertRaises(ValueError):
                import_bundle(payload,files,lease,self.root)

    def test_cross_forecast_alias_is_rejected(self):
        payload = copy.deepcopy(self.bundle)
        payload["artifacts"][0]["alias_of"] = ["gph500","elsewhere"]
        with self.assertRaises(ValueError):
            import_bundle(payload,{},self.lease,self.root)

    def test_final_korea_dimensions_are_accepted_but_untrimmed_canvas_is_rejected(self):
        for size in ((634,725),(640,730)):
            with self.subTest(size=size):
                path = self.root/"korea.webp"
                Image.new("RGB",size,"white").save(path,"WEBP",lossless=True)
                staged = {**self.staged,"artifacts":[{"product":"gph500","domain":"hkor","alias_of":None,"path":str(path)}]}
                bundle, paths = pack_bundle(self.lease["id"],target(),staged)
                files = {name:Path(file).read_bytes() for name,file in paths.items()}
                if size == (634,725):
                    result = import_bundle(bundle,files,self.lease,self.root)
                    with Image.open(result["artifacts"][0]["path"]) as image:
                        self.assertEqual(image.size,size)
                else:
                    with self.assertRaisesRegex(ValueError,"Unexpected helper image dimensions"):
                        import_bundle(bundle,files,self.lease,self.root)


class ArtifactTests(unittest.TestCase):
    @staticmethod
    def archive(names):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream,"w") as archive:
            for name,content in names:
                archive.writestr(name,content)
        return stream.getvalue()

    def test_archive_paths_and_undeclared_structure_are_rejected(self):
        for filename in ("../leak.webp","/absolute.webp","nested/payload.webp",".env"):
            payload = self.archive([("manifest.json","{}"),(filename,b"x")])
            with self.subTest(filename=filename),self.assertRaises(ArtifactError):
                unpack(payload)

    def test_github_token_is_not_forwarded_to_signed_download(self):
        payload = self.archive([("manifest.json",'{"kind":"heartbeat"}')])
        transport = GitHubArtifacts("owner/repo","private-token")
        location = "https://results.blob.core.windows.net/path?signature=private"
        response = Mock(headers={"Location":location})
        download = Mock(status_code=200)
        download.iter_content.return_value = [payload]
        context = Mock()
        context.__enter__ = Mock(return_value=download)
        context.__exit__ = Mock(return_value=False)
        with patch.object(transport,"api",return_value=response),patch("public_charts.artifacts.requests.get",return_value=context) as get:
            result, files = transport.read({"id":42,"digest":"sha256:"+hashlib.sha256(payload).hexdigest()})
        self.assertEqual(result,{"kind":"heartbeat"})
        self.assertEqual(files,{})
        self.assertNotIn("headers",get.call_args.kwargs)

    def test_an_upload_past_its_time_limit_is_an_artifact_error(self):
        import subprocess
        transport = GitHubArtifacts("owner/repo","private-token")
        with patch("public_charts.artifacts.subprocess.run",side_effect=subprocess.TimeoutExpired(["node"],120)), \
                self.assertRaises(ArtifactError) as raised:
            transport.upload(f"chart-result-{SESSION}-000001",{"kind":"heartbeat"})
        self.assertEqual(raised.exception.details["operation"],"artifact_upload")
        self.assertEqual(transport.created,0)

    def test_wrong_download_host_is_rejected_before_network_call(self):
        transport = GitHubArtifacts("owner/repo","private-token")
        with patch.object(transport,"api",return_value=Mock(headers={"Location":"https://127.0.0.1/private"})), \
                patch("public_charts.artifacts.requests.get") as get,self.assertRaises(ArtifactError):
            transport.read({"id":42})
        get.assert_not_called()

    def test_laptop_transport_probe_selects_the_real_self_hosted_runner(self):
        transport = GitHubArtifacts("owner/repo","private-token")
        with patch.object(transport,"api") as api:
            transport.dispatch_helper(SESSION,SHA,True,"laptop")
        self.assertEqual(api.call_args.kwargs["json"]["inputs"]["smoke_runner"],"laptop")
        self.assertEqual(api.call_args.kwargs["json"]["inputs"]["smoke"],"true")

    def test_production_helper_dispatch_names_its_runner(self):
        transport = GitHubArtifacts("owner/repo","private-token")
        with patch.object(transport,"api") as api:
            transport.dispatch_helper(SESSION,SHA,runner="github-hosted")
        inputs = api.call_args.kwargs["json"]["inputs"]
        self.assertEqual((inputs["smoke"],inputs["runner"]),("false","github-hosted"))
        with self.assertRaises(ValueError):
            transport.dispatch_helper(SESSION,SHA,runner="elsewhere")

    def test_api_allowance_is_logged_every_five_minutes_and_each_minute_when_low(self):
        transport = GitHubArtifacts("owner/repo","private-token")
        def response(remaining):
            return Mock(status_code=200,headers={"X-RateLimit-Remaining":str(remaining),
                                                 "X-RateLimit-Limit":"5000","X-RateLimit-Resource":"core"})
        lines = []
        with patch("public_charts.artifacts.time.monotonic",side_effect=[0,10,301,320,400]),                 patch("builtins.print",side_effect=lambda text,**kwargs:lines.append(json.loads(text))):
            for remaining in (4000,3990,3000,150,140):
                transport.log_budget(response(remaining),"artifact_list")
        self.assertEqual([line["remaining"] for line in lines],[4000,3000,140])
        self.assertEqual((lines[0]["limit"],lines[0]["resource"]),(5000,"core"))

    def test_relaunched_session_artifact_names_are_accepted(self):
        transport = GitHubArtifacts("owner/repo","private-token")
        done = Mock(returncode=0,stdout='CHART_ARTIFACT_RESPONSE {"id": 7}'+chr(10))
        with patch("public_charts.artifacts.subprocess.run",return_value=done) as run:
            for name in ("chart-control-123-1-000000","chart-control-123-1-2-000000","chart-result-123-1-3-000012"):
                with self.subTest(name=name):
                    self.assertEqual(transport.upload(name,{"kind":"control"}),7)
            self.assertEqual(run.call_count,3)
            for name in ("chart-control-123-1-0-000000","chart-control-123-1-2-3-000000","chart-control-123-000000"):
                with self.subTest(name=name),self.assertRaises(ArtifactError):
                    transport.upload(name,{"kind":"control"})
        script = (Path(__file__).parents[1]/"public_charts/transport/upload.cjs").read_text(encoding="utf-8")
        self.assertIn("[0-9]+-[0-9]+(-[0-9]+)?-[0-9]{6}",script)

    def test_malformed_api_artifact_entries_fail_closed(self):
        transport = GitHubArtifacts("owner/repo","private-token")
        for data in ({"artifacts":[None]}, {"artifacts":[{"name":"chart-control-test"}]}, []):
            with self.subTest(data=data),patch.object(transport,"api",return_value=Mock(json=lambda:data)), \
                    self.assertRaises(ArtifactError):
                transport.list(123,"chart-control-")

    def test_archive_decoder_failure_is_a_recoverable_transport_error(self):
        payload = self.archive([("manifest.json","{}")])
        with patch("public_charts.artifacts.zipfile.ZipFile.read",side_effect=RuntimeError("bad archive")), \
                self.assertRaises(ArtifactError):
            unpack(payload)


class ActionRoleTests(unittest.TestCase):
    def test_helper_retains_coordinator_publication_history_for_priority(self):
        from public_charts_helper import ComputeHelper
        transport=FakeArtifacts()
        helper=ComputeHelper(transport,SESSION,SHA,"unused",4)
        leases=[{"id":char*32,"target":item,"existing":[],"expires_at":300.,"published":published}
                for char,item,published in [("b",target(),sorted(policy.expected_keys("gfs","2026111612",0))),
                                             ("c",target("aifs"),[])]]
        transport.push(message("control",generated_at=100.,valid_until=220.,deadline=1300.,stop=False,leases=leases))
        with patch("public_charts_helper.time.time",return_value=100.):
            helper.poll_control()
            helper.queue.refresh(helper.targets())
            self.assertEqual(helper.queue.next(set()),target("aifs"))
            self.assertEqual(helper.queue.priority(target())[0],1)

    def test_helper_acknowledges_only_revoked_work_that_never_started(self):
        from public_charts_helper import ComputeHelper
        transport=FakeArtifacts()
        helper=ComputeHelper(transport,SESSION,SHA,"unused",4)
        running,waiting="b"*32,"c"*32
        leases=[{"id":running,"target":target(),"existing":[],"expires_at":300.,"revoke_requested":True},
                {"id":waiting,"target":target(hour=3),"existing":[],"expires_at":300.,"revoke_requested":True}]
        helper.tokens[identity(target())]=running
        transport.push(message("control",generated_at=100.,valid_until=220.,deadline=1300.,stop=False,leases=leases))
        with patch("public_charts_helper.time.time",return_value=100.):
            helper.poll_control()
            helper.heartbeat()
            self.assertTrue(helper.target_valid(target()))
            self.assertEqual(helper.targets(),[])
            self.assertEqual(transport.controls[-1]["released"],[waiting])
            self.assertEqual(transport.controls[-1]["active"],[running])

    def test_helper_waits_beyond_three_minutes_while_coordinator_is_healthy(self):
        from public_charts_helper import ComputeHelper
        with patch("public_charts_helper.time.time",return_value=100.) as clock:
            helper=ComputeHelper(FakeArtifacts(),SESSION,SHA,"unused",4)
            def inspect(*args,**kwargs):
                clock.return_value=400.
                helper.control={"stop":False,"valid_until":520.,"deadline":1300.,"leases":[]}
                self.assertTrue(kwargs["keep_alive"]())
                self.assertTrue(kwargs["can_schedule"]())
                helper.control["stop"]=True
                self.assertFalse(kwargs["keep_alive"]())
            with patch.object(helper,"tick"),patch("public_charts_helper.LaptopLease") as lease, \
                 patch("public_charts_helper.ResourceSampler") as sampler, \
                 patch("public_charts_helper.execute_leads",side_effect=inspect) as execute, \
                 patch("sys.stdout",new_callable=io.StringIO):
                lease.return_value.acquire.return_value=True
                sampler.return_value.finish.return_value={}
                self.assertEqual(helper.run(),0)
                execute.assert_called_once()

    def test_a_github_helper_prepares_four_leads_at_once_and_a_laptop_two(self):
        from public_charts_helper import ComputeHelper
        for runner,workers in (("github-hosted",4),("self-hosted",2)):
            with self.subTest(runner),patch.dict("os.environ",{"RUNNER_ENVIRONMENT":runner}), \
                 patch("public_charts_helper.LaptopLease") as lease,patch("public_charts_helper.ResourceSampler") as sampler, \
                 patch("public_charts_helper.execute_leads") as execute,patch("sys.stdout",new_callable=io.StringIO):
                helper=ComputeHelper(FakeArtifacts(),SESSION,SHA,"unused",4)
                lease.return_value.acquire.return_value=True
                sampler.return_value.finish.return_value={}
                with patch.object(helper,"tick"):
                    self.assertEqual(helper.run(),0)
                self.assertEqual(execute.call_args.kwargs["prepare_workers"],workers)

    def test_helper_still_stops_on_stale_control_deadline_and_safety_caps(self):
        from public_charts_helper import ComputeHelper
        with patch("public_charts_helper.time.time",return_value=100.) as clock:
            helper=ComputeHelper(FakeArtifacts(),SESSION,SHA,"unused",4)
            clock.return_value=400.
            healthy={"stop":False,"valid_until":520.,"deadline":1300.}
            for control in ({**healthy,"stop":True},{**healthy,"valid_until":399.},
                            {**healthy,"deadline":399.}):
                helper.control=control
                self.assertFalse(helper.can_schedule())
            helper.control=healthy
            helper.transport.created=350
            self.assertFalse(helper.can_schedule())
            helper.transport.created=0
            clock.return_value=100.+28*60
            self.assertFalse(helper.can_schedule())

    def test_helper_without_initial_control_still_has_three_minute_startup_limit(self):
        from public_charts_helper import ComputeHelper
        with patch("public_charts_helper.time.time",return_value=100.) as clock:
            helper=ComputeHelper(FakeArtifacts(),SESSION,SHA,"unused",4)
            clock.return_value=279.
            self.assertTrue(helper.can_schedule())
            clock.return_value=280.
            self.assertFalse(helper.can_schedule())

    def test_helper_transport_failure_limit_still_stops_waiting(self):
        from public_charts_helper import ComputeHelper
        with patch("public_charts_helper.time.time",return_value=100.) as clock:
            helper=ComputeHelper(FakeArtifacts(),SESSION,SHA,"unused",4)
            helper.control={"stop":False,"valid_until":220.,"deadline":1300.}
            with patch.object(helper,"poll_control",side_effect=ArtifactError("unavailable")), \
                 patch("sys.stdout",new_callable=io.StringIO):
                for index in range(3):
                    clock.return_value=100.+index*6
                    helper.tick()
                self.assertFalse(helper.can_schedule())

    def helper_with_lease(self, failures):
        """A helper holding one valid gfs lease whose transport fails the next `failures` uploads."""
        from public_charts_helper import ComputeHelper
        transport=FakeArtifacts()
        names=[]
        upload=transport.upload
        def flaky(name,payload,files=None):
            names.append(name)
            if failures:
                failures.pop(0)
                raise ArtifactError("Actions artifact upload timed out",operation="artifact_upload")
            return upload(name,payload,files)
        transport.upload=flaky
        helper=ComputeHelper(transport,SESSION,SHA,"unused",4)
        token="b"*32
        helper.control={"stop":False,"valid_until":220.,"deadline":1300.,
                        "leases":[{"id":token,"target":target(),"existing":[],"expires_at":300.}]}
        helper.tokens[identity(target())]=token
        helper.waiting[identity(target())]=(target(),{"artifacts":[],"partial":False,"result":{},"error":None},100.)
        return helper,transport,names,token

    def test_helper_retries_a_failed_bundle_upload_under_a_new_name(self):
        helper,transport,names,token=self.helper_with_lease([True])
        with patch("public_charts_helper.time.time",return_value=100.),patch("public_charts_helper.time.sleep") as sleep, \
                patch("sys.stdout",new_callable=io.StringIO) as output:
            helper.flush(identity(target()))
        self.assertEqual(len(names),2)
        self.assertNotEqual(names[0],names[1])
        sleep.assert_called_once_with(5)
        self.assertEqual(transport.controls[-1]["lease"],token)
        self.assertIsNone(transport.controls[-1]["error"])
        self.assertIn('"helper_upload_retry"',output.getvalue())
        self.assertNotIn(identity(target()),helper.tokens)

    def test_helper_returns_a_lead_whose_bundle_cannot_be_uploaded(self):
        helper,transport,names,token=self.helper_with_lease([True]*3)
        with patch("public_charts_helper.time.time",return_value=100.),patch("public_charts_helper.time.sleep"), \
                patch("sys.stdout",new_callable=io.StringIO) as output:
            helper.flush(identity(target()))
            self.assertEqual(len(names),4)
            returned=transport.controls[-1]
            self.assertEqual((returned["kind"],returned["lease"],returned["artifacts"],returned["partial"]),
                             ("bundle",token,[],False))
            self.assertEqual(returned["error"]["reason"],"helper_upload_failed")
            self.assertTrue(returned["error"]["pending"])
            self.assertNotIn(identity(target()),helper.tokens)
            self.assertEqual(helper.targets(),[])
            self.assertFalse(helper.target_valid(target()))
            self.assertTrue(helper.can_schedule())
            self.assertIn('"helper_bundle_upload_failed"',output.getvalue())
            # A later bundle for the returned lead is not sent.
            helper.consume(target(),{"artifacts":[],"partial":False,"result":{},"error":None})
            self.assertEqual(len(names),4)

    def test_helper_stops_taking_leads_when_even_the_return_cannot_be_sent(self):
        helper,transport,names,token=self.helper_with_lease([True]*6)
        with patch("public_charts_helper.time.time",return_value=100.),patch("public_charts_helper.time.sleep"), \
                patch("sys.stdout",new_callable=io.StringIO):
            helper.flush(identity(target()))
            self.assertEqual(len(names),6)
            self.assertFalse(helper.can_schedule())
            self.assertFalse(helper.can_finish())

    def test_korea_and_both_winter_composites_pass_the_transport_contract(self):
        from public_charts_helper import smoke_renderer
        from public_charts.remote import image_size
        probes = (("gph500","asia"),("gph500","hkor"),("acptot","hkor"),("acptot1","hkor"))
        existing = policy.expected_keys(*identity(target())) - {policy.key(*identity(target()),*item) for item in probes}
        with tempfile.TemporaryDirectory() as directory:
            outputs=[]
            smoke_renderer(*identity(target()),directory,existing,lambda *args:outputs.append(args))
            self.assertEqual(len(outputs),4)
            expected = {(product,domain):image_size(product,domain,"gfs",target()["cycle"]) for product,domain in probes}
            self.assertEqual(expected["gph500","hkor"],(634,725))
            self.assertEqual(expected["acptot","hkor"],(1750,660))
            self.assertEqual(expected["acptot1","hkor"],(600,2000))
            for product,domain,path in outputs:
                with Image.open(path) as image:
                    self.assertEqual(image.size,expected[product,domain])
    def test_stopped_helper_reports_zero_heavy_capacity(self):
        from public_charts_helper import ComputeHelper
        transport = FakeArtifacts()
        helper = ComputeHelper(transport,SESSION,SHA,"unused",4)
        helper.heartbeat(stopped=True)
        self.assertEqual(transport.controls[-1]["capacity"],0)
        self.assertEqual(transport.controls[-1]["heavy_capacity"],0)

    def test_helper_memory_pause_is_recoverable_without_stopping_or_losing_leases(self):
        from public_charts_helper import ComputeHelper
        from public_charts.resources import WorkerMemoryBudget
        transport=FakeArtifacts()
        helper=ComputeHelper(transport,SESSION,SHA,"unused",4)
        free=[512*1024**2]
        helper.memory_budget=WorkerMemoryBudget(4,memory_reader=lambda:free[0],host_reader=lambda:None)
        helper.tokens[identity(target())]="b"*32
        helper.heartbeat()
        self.assertEqual(transport.controls[-1]["capacity"],0)
        self.assertFalse(transport.controls[-1]["stopped"])
        self.assertTrue(helper.can_schedule())
        free[0]=12*1024**3
        helper.memory_budget.snapshot(force=True)
        helper.heartbeat()
        self.assertEqual(transport.controls[-1]["capacity"],4)
        self.assertEqual(transport.controls[-1]["active"],["b"*32])

    def test_transport_probe_passes_the_real_lossless_encoder(self):
        from public_charts_helper import smoke_renderer
        with tempfile.TemporaryDirectory() as directory:
            existing = policy.expected_keys(*identity(target())) - {policy.key(*identity(target()),"gph500","asia")}
            outputs = []
            smoke_renderer(*identity(target()),directory,existing,lambda *args:outputs.append(args))
            self.assertEqual(len(outputs),1)
            with Image.open(outputs[0][2]) as image:
                self.assertEqual(image.size,(910,660))
                self.assertEqual(image.getpixel((0,0)),(0,80,180))

    def test_coordinator_uses_four_preparation_workers_unless_configured(self):
        env = {"CHART_WORK": "/tmp/charts", "DRY_RUN": "false"}
        args = action_args("coordinator", env)
        self.assertEqual(args[args.index("--prepare-workers") + 1], "4")
        args = action_args("coordinator", {**env, "PREPARE_WORKERS_INPUT": "2"})
        self.assertEqual(args[args.index("--prepare-workers") + 1], "2")

    def test_only_non_forced_continuous_production_adds_a_helper(self):
        env = {"CHART_WORK":"/tmp/charts","DRY_RUN":"false","HELPER_AVAILABLE":"true"}
        self.assertIn("--remote-helper",action_args("coordinator",env))
        for changed in ({"DRY_RUN":"true"},{"FORCE_INPUT":"true"},{"CYCLE_INPUT":"2026111612"},
                        {"HELPER_AVAILABLE":"false"}):
            self.assertNotIn("--remote-helper",action_args("coordinator",{**env,**changed}))

    def test_helper_has_no_drive_or_publication_arguments(self):
        args = action_args("helper",{"CHART_WORK":"/tmp/helper","HELPER_SESSION":SESSION,"HELPER_CODE_SHA":SHA})
        self.assertEqual(args[0],"public_charts_helper.py")
        self.assertNotIn("--publish-incremental",args)
        workflow = (Path(__file__).resolve().parents[1]/".github/workflows/public_charts_helper.yml").read_text(encoding="utf-8")
        self.assertNotIn("secrets.",workflow)
        self.assertNotIn("public_charts_run.py",workflow)
        self.assertIn("sparse-checkout-cone-mode: false",workflow)
        for name in ("public_charts_action.py","public_charts_helper.py","public_charts_runtime.py"):
            self.assertIn("/"+name,workflow)
            self.assertIn("test -f "+name,workflow)


if __name__ == "__main__":
    unittest.main()
