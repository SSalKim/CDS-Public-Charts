"""Leads the helper finished on 2026-12-24 but that appeared about ten minutes late, replayed on one clock.

ICON 2026122400 (run 2586): a slow GitHub runner kept four front leads in retries while the helper's finished
leads waited behind them. ECMWF 2026122318 +54 h (run 2579): the helper went on with a lead after its final
result, so the images drawn then reached nobody and the next lease of the lead was never started."""
import copy
from itertools import cycle as cycle_through
import tempfile
import time
import unittest
from unittest.mock import patch

from public_charts import policy
from public_charts.parallel import LeadQueue
from public_charts.publish_order import PublishOrder
from public_charts.remote import RemoteCoordinator, identity
from public_charts.resources import WorkerMemoryBudget
from public_charts_helper import ComputeHelper

SESSION, SHA = "12345-1", "a"*40
BUDGET = {"type":"SourceDeferred","pending":True,"reason":"source_transfer_budget"}
LOADING = {"type":"NotReady","pending":True,"phase":"surface","reason":policy.SURFACE_LOADING}


class SharedArtifacts:
    """Both sides of the Actions artifact channel."""
    def __init__(self):
        self.created, self.entries = 0, {}

    def upload(self, name, payload, files=None):
        self.created += 1
        self.entries[name] = {"id":self.created,"name":name,"body":(copy.deepcopy(payload),files or {})}
        return self.created

    def list(self, run_id, prefix):
        return [item for name,item in self.entries.items() if name.startswith(prefix)]

    def read(self, item):
        return copy.deepcopy(item["body"])

    def delete(self, artifact_id):
        self.entries = {name:item for name,item in self.entries.items() if item["id"] != artifact_id}

    def helper_run(self, session):
        return {"id":42}

    def dispatch_helper(self, *args):
        pass

    def cancel(self, run_id):
        pass


def drawn(target, keys):
    """Artifacts for keys without files: every one is an alias of another product of the lead."""
    source = sorted(policy.expected_keys(*identity(target)))[0].split("/")[-2:]
    return [{"product":key.split("/")[-2],"domain":key.split("/")[-1],"alias_of":source,"path":None}
            for key in sorted(keys)]


class Clocked(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000.
        for name in ("time","monotonic"):
            patcher = patch.object(time,name,side_effect=lambda:self.now)
            patcher.start()
            self.addCleanup(patcher.stop)
        printed = patch("builtins.print")
        printed.start()
        self.addCleanup(printed.stop)
        self.events, self.transport = [], SharedArtifacts()

    def coordinator(self, queue, models, consume):
        broker = RemoteCoordinator(self.transport,SESSION,SHA,queue,self.temp.name,consume,minutes=40,
                                   clock=lambda:self.now,emit=lambda event:self.events.append((self.now,event)),
                                   models=models)
        broker.start()
        return broker

    def named(self, name):
        return [(at,event) for at,event in self.events if event["event"] == name]


class LeaseAnswerTests(Clocked):
    """The helper answers every lease of a lead that comes in two parts (upper air, then surface)."""
    target = {"model":"ecmwf","cycle":"2026122318","hour":54}

    def setUp(self):
        super().setUp()
        self.helper = ComputeHelper(self.transport,SESSION,SHA,self.temp.name,4)
        self.helper.memory_budget = WorkerMemoryBudget(4,memory_reader=lambda:12*1024**3,host_reader=lambda:None)
        self.helper.queue.retry_seconds, self.helper.queue.readiness_gate = 60, True
        self.queue = LeadQueue([self.target],set(),100)
        self.passes = []

    def draw(self):
        """What the helper's scheduler does when a slot is free; the surface inputs miss the first pass."""
        helper = self.helper
        helper.queue.refresh(helper.targets())
        target = helper.queue.next(set(),preparing=True)
        if target is None:
            return
        missing = helper.queue.expected(target)-helper.queue.existing
        first = not self.passes
        upper = {key for key in missing if key.split("/")[-2] in policy.products(target["cycle"])}
        keys = upper if first else missing
        self.passes.append((self.now,helper.tokens[identity(target)],keys))
        staged = {"artifacts":drawn(target,keys),"result":{"complete":not first},"error":LOADING if first else None}
        helper.queue.rendered(target,staged)
        helper.queue.finished(target,staged["error"])
        helper.consume(target,staged)

    def test_both_sides_accept_a_lead_for_each_of_eight_workers(self):
        self.helper.memory_budget.configure_pipeline(4,4)
        self.queue = LeadQueue([{"model":"aifs","cycle":"2026122918","hour":h} for h in range(0,31,3)],set(),100)
        self.queue.model_parallel_limit = 7  # as execute_leads sets it for four render and four prepare workers
        broker = self.coordinator(self.queue,{"aifs"},lambda target,staged:None)
        for _ in range(6):
            self.helper.tick()
            broker.tick()
            self.now += 5
        self.helper.tick()
        self.assertEqual(broker.capacity,8)
        self.assertEqual([target["hour"] for target in self.helper.targets()],list(range(0,22,3)))
        self.assertFalse(broker.disabled)
        self.assertFalse(self.named("helper_channel_retry"))

    def run_until(self, end, coordinator_every):
        broker = self.coordinator(self.queue,{"ecmwf"},lambda target,staged:None)
        start = self.now
        while self.now < end:
            if (self.now-start) % coordinator_every == 0:
                broker.tick()
            self.helper.tick()
            self.draw()
            self.now += 5
        return broker

    def test_a_lead_ended_for_its_surface_inputs_is_finished_under_its_next_lease(self):
        # The coordinator reads the first lease's end 30 s late, so its old lease is still in the control
        # when the lead's 10 s retry is over.
        self.run_until(self.now+240,coordinator_every=30)
        self.assertEqual(self.queue.expected(self.target)-self.queue.existing,set())
        self.assertFalse(self.queue.issued)
        self.assertFalse(self.named("helper_lease_expired"))
        self.assertEqual(len({token for _,token,_ in self.passes}),len(self.passes),"one pass for each lease")
        self.assertEqual(len(self.passes),2,"nothing is drawn twice")

    def test_a_new_lease_draws_again_what_the_coordinator_never_got(self):
        helper, keys = self.helper, sorted(self.queue.expected(self.target))
        helper.queue.existing.update(keys)              # drawn here before, but lost on the way
        helper.queue.blocked.add(identity(self.target))
        helper.queue.retry_after[self.target["model"],self.target["cycle"]] = self.now+600
        self.queue.existing.update(keys[:3])
        self.passes.append(None)                        # the surface inputs are in
        broker = self.coordinator(self.queue,{"ecmwf"},lambda target,staged:None)
        for _ in range(8):
            broker.tick()
            helper.tick()
            self.draw()
            self.now += 5
        self.assertEqual(self.passes[1][2],set(keys[3:]))
        self.assertEqual(self.queue.expected(self.target)-self.queue.existing,set())

    def test_a_final_result_that_could_not_be_sent_leaves_the_lease_open(self):
        helper = self.helper
        broker = self.coordinator(self.queue,{"ecmwf"},lambda target,staged:None)
        helper.tick()
        self.now += 5
        broker.tick()
        self.now += 5
        helper.tick()
        lease = helper.control["leases"][0]
        helper.queue.refresh(helper.targets())
        self.assertEqual(helper.queue.next(set(),preparing=True),self.target)
        valid_until, helper.control["valid_until"] = helper.control["valid_until"], self.now-1
        staged = {"artifacts":drawn(self.target,sorted(self.queue.expected(self.target))),"result":{},"error":None}
        helper.queue.rendered(self.target,staged)
        helper.queue.finished(self.target,None)
        self.assertEqual(helper.targets(),[])
        helper.consume(self.target,staged)              # the control had lapsed, so nothing was sent
        helper.control["valid_until"] = valid_until
        self.assertEqual(helper.targets(),[lease["target"]])
        helper.adopt_leases()
        helper.queue.refresh(helper.targets())
        self.assertEqual(helper.queue.next(set(),preparing=True),self.target)


class SlowRunnerTests(Clocked):
    """A run on one clock: leads posted one by one, four slots on the GitHub runner and four on the helper."""
    hours = [hour for hour in policy.hours("icon") if hour <= 96]

    def produce(self, *, attempts, runner_seconds, posted_every, helper_seconds=75, model="icon"):
        """attempts: how often the runner needs to try a lead before it has all inputs.
        runner_seconds: seconds of each of its tries, in turn.

        Returns (seconds each lead waited behind others, hours in the order they appeared)."""
        cycle = "2026122400"
        targets = [{"model":model,"cycle":cycle,"hour":hour} for hour in self.hours]
        self.queue = queue = LeadQueue(targets,set(),100)
        queue.source_monitor, queue.readiness_gate = True, True
        queue.retry_seconds, queue.model_parallel_limit = 60, 7
        queue.ready_cycles.add((model,cycle))
        rows, finished_at, shown_at, self.order_events = {}, {}, {}, []
        gate = PublishOrder(clock=lambda:self.now,report=self.order_events.append)

        def done(target, staged=None):
            finished_at.setdefault(target["hour"],self.now)
            for key in queue.expected(target):
                rows[key] = {**target,"product":key.split("/")[-2],"domain":key.split("/")[-1]}

        broker = self.coordinator(queue,{model},lambda target,staged:None if staged["error"] else done(target))
        start, running, tries, leased, sent = self.now, {}, {}, {}, 0
        durations = cycle_through(runner_seconds)
        while len(shown_at) < len(targets) and self.now-start < 3600:
            queue.refresh([target for target in targets if target["hour"] not in finished_at])
            for index,target in enumerate(targets):
                if self.now-start >= index*posted_every and identity(target) not in queue.issued:
                    queue.source_observed(target)
            # The GitHub runner's scheduler.
            for lead,(target,ends) in list(running.items()):
                if self.now < ends:
                    continue
                running.pop(lead)
                tries[lead] = tries.get(lead,0)+1
                if tries[lead] < attempts:
                    queue.prefer_local_retry(target)
                    queue.finished(target,dict(BUDGET))
                else:
                    queue.rendered(target,{"artifacts":drawn(target,queue.expected(target))})
                    queue.finished(target,None)
                    done(target)
            while len(running) < 4 and (target := queue.next(set(running),preparing=True)) is not None:
                running[identity(target)] = target, self.now+next(durations)
            # The helper.
            for token,lease in broker.leases.items():
                leased.setdefault(token,(lease["target"],self.now+helper_seconds))
            envelope = {"schema":1,"session":SESSION,"code_sha":SHA}
            for token,(target,ends) in list(leased.items()):
                if token in broker.leases and self.now >= ends:
                    keys = queue.expected(target)-set(broker.leases[token]["existing"])
                    sent += 1
                    self.transport.upload(f"chart-result-{SESSION}-{sent:06}",{**envelope,"kind":"bundle","lease":token,
                        "target":target,"partial":False,"error":None,"result":{},
                        "artifacts":[{k:v for k,v in item.items() if k != "path"} for item in drawn(target,keys)]})
            sent += 1
            self.transport.upload(f"chart-result-{SESSION}-{sent:06}",{**envelope,"kind":"heartbeat",
                                  "generated_at":self.now,"capacity":4,"active":list(broker.leases)})
            broker.tick()
            waiting = [key for key,row in rows.items() if row["hour"] not in shown_at]
            held = {rows[key]["hour"] for key in gate.held(rows,waiting,queue.unfinished_leads())}
            for hour in sorted({rows[key]["hour"] for key in waiting}-held):
                shown_at[hour] = self.now
            self.now += 5
        broker.close()
        self.assertEqual(sorted(shown_at),self.hours,"every lead appears")
        return {hour:shown_at[hour]-finished_at[hour] for hour in shown_at}, list(shown_at)

    def test_leads_a_slow_runner_cannot_finish_pass_to_the_helper(self):
        waited, order = self.produce(attempts=8,runner_seconds=(70,95,120,110),posted_every=20)
        self.assertLess(max(waited.values()),300)
        self.assertFalse([event for event in self.order_events if event["event"] == "publication_hold_expired"])
        self.assertEqual(order,self.hours,"still in lead order")
        self.assertTrue([event for _,event in self.named("helper_lead_assigned") if event.get("handed_over")])

    def test_a_normal_run_hands_nothing_over_and_keeps_the_lead_order(self):
        _, order = self.produce(attempts=1,runner_seconds=(60,),posted_every=5)
        self.assertEqual(order,self.hours)
        self.assertFalse([event for _,event in self.named("helper_lead_assigned") if event.get("handed_over")])


class HandoverTests(Clocked):
    lead = {"model":"icon","cycle":"2026122400","hour":48}

    def queue(self, lead=None, usual=(80,100)):
        lead = lead or self.lead
        queue = LeadQueue([lead],set(),100)
        queue.source_monitor = True
        queue.source_observed(lead)
        queue.takeover_models = frozenset({lead["model"]})
        queue.lead_seconds["remote"][lead["model"]] = list(usual)
        return queue

    def fail(self, queue, seconds=120, reason="source_transfer_budget"):
        """One try of the GitHub runner that ends without the inputs, as its scheduler reports it."""
        lead = queue.next(set(),preparing=True)
        self.now += seconds
        if reason == "source_transfer_budget":
            queue.prefer_local_retry(lead)
        queue.finished(lead,{**BUDGET,"reason":reason})

    def test_the_helper_gets_the_lead_at_once_and_the_runner_only_if_it_is_left(self):
        queue = self.queue()
        self.fail(queue)
        self.assertIsNone(queue.next(set(),preparing=True))
        self.assertIn(48,queue.unfinished_leads()["icon","2026122400"],"later leads still wait for it")
        self.assertEqual(queue.next(set(),preparing=True,remote=True),self.lead)
        queue = self.queue()
        self.fail(queue)
        self.now += 121
        self.assertEqual(queue.next(set(),preparing=True),self.lead)
        self.assertFalse(queue.handed_over)

    def test_the_runner_takes_it_back_as_soon_as_the_helper_is_gone(self):
        queue = self.queue()
        self.fail(queue)
        queue.takeover_models = frozenset()
        self.assertEqual(queue.next(set(),preparing=True),self.lead)

    def test_only_a_quicker_helper_takes_over_and_only_what_it_may_draw(self):
        excluded = self.queue()
        excluded.exclude_remote(self.lead)
        front = self.queue()
        front.tail_pool["icon"] = "remote"
        for name,queue,options in (("helper as slow",self.queue(usual=(130,150)),{}),
                                   ("one helper lead only",self.queue(usual=(80,)),{}),
                                   ("input not posted",self.queue(),{"reason":"not_posted"}),
                                   ("helper failed it",excluded,{}),("runner has the front",front,{})):
            with self.subTest(name):
                self.fail(queue,**options)
                self.assertFalse(queue.handed_over)
        with patch.dict("os.environ",{"ECMWF_APIHUB":"on","KMA_APIHUB_AUTH_KEY":"test"}):
            queue = self.queue({"model":"ecmwf","cycle":"2026122312","hour":252})
            self.fail(queue)
            self.assertFalse(queue.handed_over)

    def test_the_runners_earlier_tries_count_for_the_handover_and_for_its_lead_time(self):
        queue = self.queue(usual=(200,200))
        self.fail(queue)
        self.assertFalse(queue.handed_over)
        self.now += queue.retry_seconds+1
        queue.source_observed(self.lead)
        queue.refresh([self.lead])
        self.fail(queue)
        self.assertTrue(queue.handed_over)
        self.now += 121
        lead = queue.next(set(),preparing=True)
        self.now += 30
        queue.finished(lead,None)
        self.assertEqual(list(queue.lead_seconds["local"]["icon"]),[270])

    def test_a_lead_neither_pool_can_fetch_does_not_withdraw_the_model(self):
        queue = self.queue()
        broker = self.coordinator(queue,{"icon"},lambda target,staged:None)
        self.fail(queue)
        envelope = {"schema":1,"session":SESSION,"code_sha":SHA}
        self.transport.upload(f"chart-result-{SESSION}-000001",
                              {**envelope,"kind":"heartbeat","generated_at":self.now,"capacity":1,"active":[]})
        broker.tick()
        token = next(iter(broker.leases))
        self.assertTrue(self.named("helper_lead_assigned")[0][1]["handed_over"])
        for number in (2,3):                            # an ICON lease gets one more try
            self.now += 6
            self.transport.upload(f"chart-result-{SESSION}-{number:06}",
                                  {**envelope,"kind":"bundle","lease":token,"target":self.lead,"artifacts":[],
                                   "partial":False,"error":BUDGET,"result":{}})
            broker.tick()
        self.assertEqual(broker.model_failures,{"icon":0})
        self.assertIn(identity(self.lead),queue.remote_excluded)
        self.assertFalse(queue.handed_over)
        broker.close()
        self.assertEqual(queue.takeover_models,frozenset())


if __name__ == "__main__":
    unittest.main()
