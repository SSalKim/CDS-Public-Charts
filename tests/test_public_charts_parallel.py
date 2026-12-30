import argparse
import hashlib
import io
import json
import os
import re
from pathlib import Path
import sys
import tempfile
import time
import threading
from queue import Empty, Queue
import unittest
from unittest.mock import patch

from PIL import Image

from public_charts import policy
from public_charts.parallel import LeadQueue, child_path, cleanup_raw, execute_leads, stage_lead
from public_charts.resources import WorkerMemoryBudget
from public_charts.sources import NotReady
from public_charts_publish import MANIFEST, publish_manifest
from public_charts_run import run
from test_public_charts_publish import git, make_repository

CYCLE = "2026111512"


def target(model="aifs", hour=0, cycle=CYCLE):
    return {"model": model, "cycle": cycle, "hour": hour}


def sample_renderer(model, cycle, hour, root, existing, emit, *, force=False, checkpoint_root=None):
    from public_charts.producer import encode
    root = Path(root)
    image = Image.new("RGB", (64, 48), "white")
    for x in range(32):
        for y in range(48):
            image.putpixel((x, y), (x * 7, y * 5, 80))
    path = root / "images" / f"{model}-{hour}.webp"
    encode(image, path)
    emit("surfce", "hkor", path)
    path.unlink()
    emit("acptot", "hkor", None, alias_of=("surfce", "hkor"))
    checkpoint = Path(checkpoint_root) / cycle / model / "sample.txt"
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    checkpoint.write_text(str(hour), encoding="utf-8")
    return {"complete": True}


def synchronized_renderer(model, cycle, hour, root, existing, emit, **kwargs):
    work = Path(kwargs["checkpoint_root"]).parents[1]
    if model == "gfs":
        (work / "gfs-started").touch()
        waiting = work / "first-published"
    else:
        waiting = work / "gfs-started"
    deadline = time.monotonic() + 45
    while not waiting.exists():
        if time.monotonic() > deadline:
            raise TimeoutError("Other renderer/coordinator did not progress")
        time.sleep(0.02)
    result = sample_renderer(model, cycle, hour, root, existing, emit, **kwargs)
    if model == "gfs":
        (work / "gfs-finished").touch()
    result["secret_visible"] = any(name in os.environ for name in (
        "PUBLIC_CHARTS_DRIVE_REFRESH_TOKEN", "PUBLIC_CHARTS_DRIVE2_REFRESH_TOKEN"))
    return result


def ahead_renderer(model, cycle, hour, root, existing, emit, **kwargs):
    result = sample_renderer(model, cycle, hour, root, existing, emit, **kwargs)
    if hour == 6:
        (Path(kwargs["checkpoint_root"]).parents[1] / "next-rendered").touch()
    return result


def every_product_renderer(model, cycle, hour, root, existing, emit, **kwargs):
    from public_charts.producer import encode
    path = Path(root) / "images/sample.webp"
    image = Image.new("RGB", (32, 32), "white")
    for x in range(16):
        for y in range(32):
            image.putpixel((x, y), (0, 0, 0))
    encode(image, path)
    for key in sorted(policy.expected_keys(model, cycle, hour) - existing):
        product, domain = key.split("/")[-2:]
        emit(product, domain, path)
    path.unlink()
    return {"complete": True}


def diagnostic_renderer(model, cycle, hour, root, existing, emit, **kwargs):
    from public_charts.parallel import _EVENTS
    _EVENTS.put(("diagnostic", {"model": model, "cycle": cycle, "hour": hour},
                 {"event": "product_started", "product": "gph500", "domain": "asia"}))
    return every_product_renderer(model, cycle, hour, root, existing, emit, **kwargs)


def concurrent_cmc_renderer(model, cycle, hour, root, existing, emit, *, checkpoint_root=None, **kwargs):
    import numpy as np
    from public_charts.extended_sources import ExtraFields

    work = Path(checkpoint_root).parents[1]
    marker = Path(root) / "fields" / f"{hour}.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    (work / f"cmc-started-{hour}").touch()
    deadline = time.monotonic() + 30
    expected_file=work / "expected-renderers"
    expected=int(expected_file.read_text(encoding="utf-8")) if expected_file.exists() else 3
    while len(list(work.glob("cmc-started-*"))) < expected:
        if time.monotonic() > deadline:
            raise TimeoutError("CMC leads did not start concurrently")
        time.sleep(.02)
    extra = ExtraFields(root, model, cycle)
    extra.checkpoints = Path(checkpoint_root) / cycle / model
    with extra.checkpoint_lock():
        total = extra.checkpoint("sample.npz")
        value = int(total["values"][0]) if total else 0
        time.sleep(.1)
        extra.save_checkpoint("sample.npz", {"values": np.array([value + hour])})
    if not marker.exists():
        raise RuntimeError("Another lead removed this lead's scratch files")
    return every_product_renderer(model, cycle, hour, root, existing, emit, **kwargs)


def streaming_renderer(model, cycle, hour, root, existing, emit, **kwargs):
    work = Path(kwargs["checkpoint_root"]).parents[1]
    result = sample_renderer(model, cycle, hour, root, existing, emit, **kwargs)
    deadline = time.monotonic() + 30
    while not (work / "image-public").exists():
        if time.monotonic() > deadline:
            raise TimeoutError("Completed image waited for the whole lead")
        time.sleep(.02)
    (work / "lead-finished").touch()
    return result


def lookahead_prepare(item, work):
    work = Path(work)
    if item["hour"] == 6:
        deadline = time.monotonic() + 30
        while not (work / "current-rendering").exists():
            if time.monotonic() > deadline:
                raise TimeoutError("Rendering did not overlap lookahead")
            time.sleep(.02)
        (work / "next-inputs-ready").touch()
    return {"error": None, "inputs": {"seconds": .1}}


def prepare_then_stop(item, work):
    (Path(work) / "memory-guard").touch()
    return {"error": None, "inputs": {"seconds": .1}}


def saturated_prepare(item, work):
    if item["hour"] == 12:
        work=Path(work)
        if not all((work/f"rendering-{hour}").exists() for hour in (0,6)):
            deadline=time.monotonic()+30
            while not all((work/f"rendering-{hour}").exists() for hour in (0,6)):
                if time.monotonic()>deadline:
                    raise TimeoutError("Renderer slots were occupied by preparation")
                time.sleep(.02)
        (work/"third-input-ready").touch()
    return {"error":None,"inputs":{"seconds":.1}}


def slow_source_prepare(item, work):
    """Slow sources hold their preparation slot until the fast source has been prepared."""
    work = Path(work)
    if item["model"] == "aifs":
        (work / "fast-source-prepared").touch()
    else:
        deadline = time.monotonic() + 20
        while not (work / "fast-source-prepared").exists():
            if time.monotonic() > deadline:
                raise TimeoutError("Slow downloads held every preparation slot")
            time.sleep(.02)
    return {"error": None, "inputs": {"seconds": .1}}


def saturated_renderer(model, cycle, hour, root, existing, emit, **kwargs):
    work=Path(kwargs["checkpoint_root"]).parents[1]
    if hour in (0,6):
        (work/f"rendering-{hour}").touch()
        deadline=time.monotonic()+30
        while not (work/"third-input-ready").exists():
            if time.monotonic()>deadline:
                raise TimeoutError("No independent preparation slot")
            time.sleep(.02)
    return every_product_renderer(model,cycle,hour,root,existing,emit,**kwargs)


def priority_prepare(item, work):
    (Path(work)/("render-allowed" if item["model"]=="gfs" else "refresh-prepared")).touch()
    return {"error":None,"inputs":{"seconds":.1}}


def lookahead_renderer(model, cycle, hour, root, existing, emit, **kwargs):
    work = Path(kwargs["checkpoint_root"]).parents[1]
    if hour == 0:
        (work / "current-rendering").touch()
        deadline = time.monotonic() + 30
        while not (work / "next-inputs-ready").exists():
            if time.monotonic() > deadline:
                raise TimeoutError("Next input was not prefetched while rendering")
            time.sleep(.02)
    return every_product_renderer(model, cycle, hour, root, existing, emit, **kwargs)


class QueueTests(unittest.TestCase):
    def test_new_operational_output_beats_a_refresh_in_another_model(self):
        published=policy.expected_keys("aifs",CYCLE,0)
        queue=LeadQueue([target(),target("gfs")],set(),10,published=published)
        self.assertEqual(queue.next(set()),target("gfs"))
        self.assertEqual(queue.next(set()),target())

    def test_incomplete_public_set_is_operational_not_an_experimental_refresh(self):
        old=policy.expected_keys("aifs",CYCLE,0)
        partial=policy.expected_keys("gfs",CYCLE,0)-{policy.key("gfs",CYCLE,0,"acptot","hkor")}
        queue=LeadQueue([target(),target("gfs")],set(),10,published=old|partial)
        self.assertEqual(queue.priority(target("gfs"))[0],0)
        self.assertEqual(queue.next(set()),target("gfs"))

    def test_latest_ready_cycle_wins_but_unavailable_data_does_not_block_ready_work(self):
        old=target("gfs",cycle="2026111506")
        newest=target()
        refresh=target("cmc")
        queue=LeadQueue([old,newest,refresh],set(),10,published=policy.expected_keys("cmc",CYCLE,0))
        queue.source_monitor=True
        queue.source_observed(old)
        queue.source_observed(refresh)
        self.assertEqual(queue.next(set()),old)
        queue.source_observed(newest)
        self.assertEqual(queue.next(set()),newest)
        self.assertEqual(queue.next(set()),refresh)
        queue=LeadQueue([old,newest],set(),10)
        self.assertEqual(queue.next(set()),newest)

    def test_first_publication_history_survives_refresh_and_does_not_mark_uploads_public(self):
        queue=LeadQueue([target(),target("gfs")],set(),10)
        artifacts=[{"product":key.split("/")[-2],"domain":key.split("/")[-1]}
                   for key in policy.expected_keys("aifs",CYCLE,0)]
        queue.rendered(target(),{"artifacts":artifacts})
        self.assertFalse(queue.published)
        queue.mark_published(policy.expected_keys("aifs",CYCLE,0))
        queue.existing.clear()
        queue.refresh([target(),target("gfs")])
        self.assertEqual(queue.next(set()),target("gfs"))

    def test_both_pools_work_from_the_front_until_one_is_measured_slower(self):
        queue=LeadQueue([target("aifs",h) for h in (0,6,12,18,24)]+[target("gfs",h) for h in (0,3)],set(),10)
        queue.tail_models=frozenset({"aifs"})
        self.assertEqual(queue.front_pools(),{"aifs":"both"})
        self.assertEqual(queue.next(set()),target("aifs",0))
        self.assertEqual(queue.next(set(),remote=True,models={"aifs"}),target("aifs",6))
        self.assertEqual(queue.next(set()),target("gfs",0))
        self.assertEqual(queue.next(set()),target("aifs",12))
        queue.tail_pool["aifs"]="local"
        self.assertEqual(queue.next(set(),models={"aifs"}),target("aifs",24))
        # Without a helper at work the runner draws in order, whatever was measured before.
        queue.tail_models=frozenset()
        self.assertEqual(queue.next(set(),models={"aifs"}),target("aifs",18))

    def test_the_measurably_slower_pool_takes_the_tail_of_a_model(self):
        hours=[*range(0,85,3),90,96,*range(108,361,12)]
        queue=LeadQueue([{"model":"aifs","cycle":"2026122918","hour":h} for h in hours],set(),100)
        queue.tail_models=frozenset({"aifs"})
        clock=[1000.]
        def lead(remote,seconds):
            with patch("public_charts.parallel.time.monotonic",lambda:clock[0]):
                item=queue.next(set(),remote=remote)
                clock[0]+=seconds
                queue.finished(item,None)
            return item["hour"]
        for turn in range(3):
            self.assertEqual(queue.front_pools(),{"aifs":"both"},"too few leads to judge")
            self.assertEqual([lead(False,300),lead(True,100)],[6*turn,6*turn+3])
        self.assertEqual(queue.front_pools(),{"aifs":"remote"})
        self.assertEqual([lead(False,300),lead(True,100)],[360,18])
        # About as fast again: both return to the front.
        for _ in range(6):
            lead(False,100)
        self.assertEqual(queue.front_pools(),{"aifs":"both"})
        # A small edge does not split the model; a clear one sends the slower helper to the tail.
        for _ in range(6):
            lead(False,80)
        self.assertEqual(queue.front_pools(),{"aifs":"both"})
        for _ in range(6):
            lead(False,60)
        self.assertEqual(queue.front_pools(),{"aifs":"local"})
        self.assertEqual(queue.lead_time_medians("aifs"),{"local_median_seconds":60,"remote_median_seconds":100})
        first,last=min(t["hour"] for t in queue.queues["aifs"]),max(t["hour"] for t in queue.queues["aifs"])
        self.assertEqual([lead(False,60),lead(True,100)],[first,last])
        # Between the two bounds the split stays as it is.
        for _ in range(6):
            lead(True,72)
        self.assertEqual(queue.front_pools(),{"aifs":"local"})
        for _ in range(6):
            lead(True,20)
        self.assertEqual(queue.front_pools(),{"aifs":"remote"})
        # Failed or returned leads do not count.
        with patch("public_charts.parallel.time.monotonic",lambda:clock[0]):
            item=queue.next(set())
            queue.reclaim(item)
        self.assertNotIn(("aifs",CYCLE,item["hour"]),queue.claimed_at)

    def test_plan_refresh_keeps_the_model_rotation(self):
        targets=[target(model,h) for model in ("aifs","gfs","cmc") for h in (0,6,12)]
        queue=LeadQueue(targets,set(),10)
        picks=[]
        for _ in range(3):
            picks.append(queue.next(set())["model"])
            queue.refresh(targets)
        self.assertEqual(picks,["aifs","gfs","cmc"])

    def test_unfinished_leads_are_issued_or_ready_without_images(self):
        targets=[target("cmc",h) for h in (0,3,6,9,12)]
        queue=LeadQueue(targets,set(),10)
        queue.source_monitor=True
        for item in targets:
            queue.source_observed(item)
        self.assertEqual(queue.next(set()),target("cmc",0))
        queue.existing.add(policy.key("cmc",CYCLE,3,"gph500","asia"))
        queue.blocked.add(("cmc",CYCLE,6))
        queue.retry_after[("cmc",CYCLE,9)]=time.monotonic()+600
        leads=queue.unfinished_leads()
        self.assertEqual(sorted(leads[("cmc",CYCLE)]),[0,12])
        self.assertEqual(leads[("cmc",CYCLE)][12],policy.expected_keys("cmc",CYCLE,12))
        queue.source_monitor=False
        self.assertEqual(sorted(queue.unfinished_leads()[("cmc",CYCLE)]),[0])

    def test_discovery_lookahead_does_not_hide_new_leads_behind_refreshes(self):
        targets=[target(hour=h) for h in (0,6,12,18,24,30)]
        published=set().union(*(policy.expected_keys("aifs",CYCLE,h) for h in (0,6,12,18)))
        queue=LeadQueue(targets,set(),10,published=published)
        self.assertEqual(queue.monitor_targets(4)[:2],targets[4:])

    def test_memory_deferral_does_not_consume_attempt_quota(self):
        queue=LeadQueue([target()],set(),1)
        for _ in range(100):
            item=queue.next(set())
            self.assertIsNotNone(item)
            queue.reclaim(item,unstarted=True)
        self.assertEqual(queue.attempts,0)
        self.assertEqual(queue.model_attempts["aifs"],0)

    def test_unseen_cycle_has_one_readiness_probe_instead_of_filling_every_slot(self):
        queue = LeadQueue([target("gfs", h) for h in (0, 3, 6)] + [target("cmc")], set(), 10)
        queue.model_parallel_limit = 4
        queue.readiness_gate = True
        self.assertEqual(queue.next(set(), preparing=True), target("gfs", 0))
        self.assertEqual(queue.next({("gfs", CYCLE, 0)}, preparing=True), target("cmc"))
        self.assertIsNone(queue.next({("gfs", CYCLE, 0), ("cmc", CYCLE, 0)}, preparing=True))
        queue.refresh([target("gfs", h) for h in (0, 3, 6)])
        queue.ready_cycles.add(("gfs", CYCLE))
        self.assertEqual(queue.next({("gfs", CYCLE, 0)}, preparing=True), target("gfs", 3))

    def test_same_model_can_borrow_all_idle_worker_slots(self):
        queue = LeadQueue([target("gfs", h) for h in (0, 3, 6, 9, 12)], set(), 10)
        queue.model_parallel_limit = 4
        active = set()
        for hour in (0, 3, 6, 9):
            self.assertEqual(queue.next(active), target("gfs", hour))
            active.add(("gfs", CYCLE, hour))
        self.assertIsNone(queue.next(active))

    def test_late_surface_input_does_not_block_the_next_upper_air_lead(self):
        queue = LeadQueue([target("gfs", 24), target("gfs", 27)], set(), 10)
        queue.finished(target("gfs", 24), {"type": "NotReady", "pending": True, "phase": "surface"})
        self.assertEqual(queue.next(set()), target("gfs", 27))
        self.assertEqual(queue.counts["gfs"], 0)

    def test_model_round_robin_and_same_model_serialization(self):
        queue = LeadQueue([target("aifs", 0), target("aifs", 6), target("gfs", 0)], set(), 2)
        self.assertEqual(queue.next(set()), target("aifs", 0))
        self.assertEqual(queue.next({"aifs"}), target("gfs", 0))
        self.assertIsNone(queue.next({"aifs", "gfs"}))
        self.assertEqual(queue.next({"gfs"}), target("aifs", 6))

    def test_not_ready_zero_blocks_only_that_cycle(self):
        queue = LeadQueue([target(), target(hour=6), target(cycle="2026111506"), target("gfs")], set(), 2)
        first = queue.next(set())
        queue.finished(first, {"type": "NotReady", "pending": True})
        self.assertEqual(queue.next(set()), target("gfs"))
        self.assertEqual(queue.next(set()), target(cycle="2026111506"))

    def test_skip_fresh_and_stop_at_successful_lead_quota(self):
        fresh = policy.expected_keys("aifs", CYCLE, 0)
        queue = LeadQueue([target(), target(hour=6), target(hour=12)], fresh, 1)
        item = queue.next(set())
        self.assertEqual(item["hour"], 6)
        queue.finished(item, None)
        self.assertIsNone(queue.next(set()))

    def test_two_missing_nonzero_leads_block_cycle(self):
        queue = LeadQueue([target(hour=6), target(hour=12), target(hour=18)], set(), 2)
        for _ in range(2):
            item = queue.next(set())
            queue.finished(item, {"type": "NotReady", "pending": True})
        self.assertIsNone(queue.next(set()))

    def test_distinct_real_errors_do_not_block_a_healthy_following_lead(self):
        queue = LeadQueue([target(hour=72), target(hour=78), target(hour=84),
                           target(cycle="2026111506")], set(), 2)
        error = {"type": "ValueError", "pending": False}
        for _ in range(2):
            queue.finished(queue.next(set()), error)
        self.assertEqual(queue.next(set()), target(hour=84))
        self.assertEqual(queue.counts["aifs"], 0)

    def test_same_failed_lead_is_quarantined_without_blocking_its_cycle(self):
        targets=[target(hour=0),target(hour=6)]
        queue=LeadQueue(targets,set(),10)
        error={"type":"IndexError","pending":False}
        for _ in range(2):
            queue.finished(targets[0],error)
        queue.refresh(targets)
        self.assertEqual(queue.next(set()),targets[1])

    def test_three_distinct_broken_leads_still_protect_the_bad_cycle(self):
        queue=LeadQueue([target(hour=h) for h in (0,6,12,18)]+[target("gfs")],set(),10)
        for hour in (0,6,12):
            queue.finished(target(hour=hour),{"type":"ValueError","pending":False})
        self.assertEqual(queue.next(set()),target("gfs"))

    def test_monitor_mode_defers_missing_lead_not_the_whole_cycle(self):
        targets=[target(hour=h) for h in (0,6)]
        queue=LeadQueue(targets,set(),10)
        queue.source_monitor=True
        for item in targets:
            queue.source_observed(item)
        queue.finished(targets[0],{"type":"NotReady","pending":True})
        self.assertEqual(queue.next(set()),targets[1])

    def test_pending_cycle_backoff_survives_plan_refresh_and_expires(self):
        targets = [target(), target(hour=6), target(cycle="2026111506")]
        with patch("public_charts.parallel.time.monotonic", return_value=100) as clock:
            queue = LeadQueue(targets, set(), 10)
            queue.finished(queue.next(set()), {"type": "NotReady", "pending": True})
            clock.return_value = 220
            queue.refresh(targets)
            self.assertEqual(queue.next(set()), target(cycle="2026111506"))
            self.assertIsNone(queue.next(set()))
            clock.return_value = 701
            queue.refresh(targets)
            self.assertEqual(queue.next(set()), target())

    def test_cmc_uses_spare_slots_without_repeating_active_leads_after_refresh(self):
        targets = [target("cmc", h) for h in (72, 75, 78, 81)]
        queue = LeadQueue(targets, set(), 10)
        queue.model_parallel_limit = 3
        active = set()
        for expected in targets[:3]:
            queue.refresh(targets)
            self.assertEqual(queue.next(active), expected)
            active.add(("cmc", CYCLE, expected["hour"]))
        self.assertIsNone(queue.next(active))
        active.remove(("cmc", CYCLE, 72))
        queue.finished(targets[0], None)
        queue.refresh(targets)
        queue.existing.update(policy.expected_keys("cmc", CYCLE, 72))
        self.assertEqual(queue.next(active), targets[3])

    def test_parallel_cmc_respects_total_quota_and_other_model_rotation(self):
        queue = LeadQueue([target("cmc", h) for h in (72, 75, 78)] + [target("gfs")], set(), 2)
        queue.model_parallel_limit = 4
        self.assertEqual(queue.next(set()), target("cmc", 72))
        active = {("cmc", CYCLE, 72)}
        self.assertEqual(queue.next(active), target("gfs"))
        active.add(("gfs", CYCLE, 0))
        self.assertEqual(queue.next(active), target("cmc", 75))
        active.add(("cmc", CYCLE, 75))
        self.assertIsNone(queue.next(active))


class WorkerMemoryReleaseTests(unittest.TestCase):
    def test_every_task_hands_memory_back_even_when_it_fails(self):
        from unittest.mock import patch
        from public_charts import parallel
        with patch.object(parallel,"release_memory") as release:
            self.assertEqual(parallel.invoke_task(0,lambda value:value*2,21),42)
            with self.assertRaises(RuntimeError):
                parallel.invoke_task(1,lambda:(_ for _ in ()).throw(RuntimeError("boom")))
        self.assertEqual(release.call_count,2)
        self.assertIsNone(parallel._TASK_SLOT)

    def test_release_trims_glibc_on_linux_and_is_a_no_op_elsewhere(self):
        from unittest.mock import patch
        from public_charts import parallel
        with patch.object(parallel.sys,"platform","win32"), patch.object(parallel.gc,"collect") as collect:
            self.assertFalse(parallel.release_memory())
            collect.assert_called_once()
        if sys.platform.startswith("linux"):
            self.assertIsInstance(parallel.release_memory(),bool)


class StagingTests(unittest.TestCase):
    def test_full_refresh_buffer_leaves_room_for_new_operational_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            work,starts=Path(directory),[]
            class Budget(WorkerMemoryBudget):
                def can_start(self,phase="render",target=None):
                    return (phase!="render" or (work/"render-allowed").exists()) and super().can_start(phase,target)
            def refresh():
                return [target(),target("gfs")] if (work/"refresh-prepared").exists() else [target()]
            queue=LeadQueue([target()],set(),10,published=policy.expected_keys("aifs",CYCLE,0))
            budget=Budget(1,memory_reader=lambda:12*1024**3,host_reader=lambda:None)
            execute_leads(queue,work,1,lambda *_:None,renderer=every_product_renderer,
                          prefetch=True,prefetcher=priority_prepare,prepare_workers=1,
                          refresh=refresh,refresh_seconds=.05,idle_seconds=.2,memory_budget=budget,
                          started=lambda item,active:starts.append(item["model"]))
            self.assertEqual(starts,["gfs","aifs"])

    def test_fast_source_is_prepared_while_three_slow_downloads_are_in_flight(self):
        # Before 2026-11-19, two slots let slow CMC/ICON downloads stall fast ECMWF/AIFS inputs.
        with tempfile.TemporaryDirectory() as directory:
            received = []
            queue = LeadQueue([target("gfs"), target("cmc"), target("aigfs"), target("aifs")], set(), 1)
            budget = WorkerMemoryBudget(1, memory_reader=lambda: 12 * 1024**3, host_reader=lambda: None)
            execute_leads(queue, directory, 1, lambda item, staged: received.append((item["model"], staged["error"])),
                          renderer=every_product_renderer, prefetch=True, prefetcher=slow_source_prepare,
                          prepare_workers=4, memory_budget=budget)
            self.assertEqual(sorted(received), [("aifs", None), ("aigfs", None), ("cmc", None), ("gfs", None)])
            self.assertFalse(budget.tasks)

    def test_preparation_workers_are_bounded(self):
        for workers in (0, 5):
            with self.subTest(workers=workers), self.assertRaises(ValueError):
                execute_leads(LeadQueue([target()], set(), 1), ".", 1, lambda *_: None,
                              prefetch=True, prepare_workers=workers)

    def test_all_render_slots_overlap_with_an_independent_prepare_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            received=[]
            budget=WorkerMemoryBudget(2,memory_reader=lambda:12*1024**3,host_reader=lambda:None)
            execute_leads(LeadQueue([target(hour=h) for h in (0,6,12)],set(),3),directory,2,
                          lambda item,staged:received.append((item["hour"],staged["error"])),
                          renderer=saturated_renderer,prefetch=True,prefetcher=saturated_prepare,memory_budget=budget)
            self.assertEqual(sorted(received),[(0,None),(6,None),(12,None)])
            self.assertFalse(budget.tasks)

    def test_five_render_slots_finish_every_lead(self):
        with tempfile.TemporaryDirectory() as directory:
            received=[]
            budget=WorkerMemoryBudget(5,memory_reader=lambda:14*1024**3,host_reader=lambda:None)
            hours=(0,6,12,18,24,30,36)
            execute_leads(LeadQueue([target(hour=h) for h in hours],set(),len(hours)),directory,5,
                          lambda item,staged:received.append((item["hour"],staged["error"])),
                          renderer=saturated_renderer,prefetch=True,prefetcher=saturated_prepare,
                          memory_budget=budget,prepare_workers=4)
            self.assertEqual(sorted(received),[(h,None) for h in hours])
            self.assertFalse(budget.tasks)
        with self.assertRaises(ValueError):
            execute_leads(LeadQueue([target()],set(),1),".",6,lambda *_:None)

    def test_live_prefetch_rechecks_pending_inputs_after_one_minute(self):
        queue = LeadQueue([target()],set(),2)
        with tempfile.TemporaryDirectory() as directory:
            execute_leads(queue,Path(directory),1,lambda *_:None,prefetch=True,can_schedule=lambda:False)
        self.assertEqual(queue.retry_seconds,60)
        self.assertTrue(queue.readiness_gate)

    def test_product_progress_is_forwarded_without_becoming_an_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            progress, received = [], []
            execute_leads(LeadQueue([target()], set(), 1), directory, 2,
                          lambda item, staged: received.extend(staged["artifacts"]),
                          renderer=diagnostic_renderer, streaming=True, progress=progress.append)
            self.assertTrue(received)
            self.assertEqual(progress, [{**target(), "event": "product_started", "product": "gph500", "domain": "asia"}])

    def test_cumulative_budget_defers_only_surface_and_keeps_its_reason(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch("public_charts.producer.produce_lead", return_value={"complete": False,
                      "pending": "cumulative_work_budget", "pending_reason": "cumulative_work_budget"}):
            staged = stage_lead(target(), directory, set())
            self.assertEqual(staged["error"], {"type": "NotReady", "pending": True,
                                              "phase": "surface", "reason": "cumulative_work_budget"})

    def test_completion_queued_during_idle_publication_is_not_lost(self):
        class TimeoutOnce(Queue):
            timed_out = False
            def get(self, block=True, timeout=None):
                if timeout is not None and not self.timed_out:
                    self.timed_out = True
                    raise Empty
                return super().get(block, timeout)
        def publish_while_scheduler_finishes():
            for thread in threading.enumerate():
                if thread.name == "chart-render-scheduler":
                    thread.join(timeout=5)
                    self.assertFalse(thread.is_alive())
        with tempfile.TemporaryDirectory() as directory, patch("public_charts.parallel.Queue", TimeoutOnce):
            execute_leads(LeadQueue([], set(), 1), directory, 2, lambda *args: None,
                          on_idle=publish_while_scheduler_finishes)

    def test_error_queued_during_idle_publication_keeps_its_original_cause(self):
        class TimeoutOnce(Queue):
            timed_out = False
            def get(self, block=True, timeout=None):
                if timeout is not None and not self.timed_out:
                    self.timed_out = True
                    raise Empty
                return super().get(block, timeout)
        def publish_while_scheduler_finishes():
            for thread in threading.enumerate():
                if thread.name == "chart-render-scheduler":
                    thread.join(timeout=5)
                    self.assertFalse(thread.is_alive())
        def broken_guard():
            raise ValueError("original scheduler failure")
        with tempfile.TemporaryDirectory() as directory, patch("public_charts.parallel.Queue", TimeoutOnce), \
                self.assertRaisesRegex(ValueError, "original scheduler failure"):
            execute_leads(LeadQueue([], set(), 1), directory, 2, lambda *args: None,
                          on_idle=publish_while_scheduler_finishes, can_schedule=broken_guard)

    def test_image_is_delivered_before_its_renderer_finishes(self):
        with tempfile.TemporaryDirectory() as directory:
            work, partials, finals = Path(directory), [], []
            def consume(item, staged):
                if staged.get("partial"):
                    if not partials:
                        self.assertFalse((work / "lead-finished").exists())
                    self.assertTrue(Path(staged["artifacts"][0]["path"]).is_file())
                    partials.extend(staged["artifacts"])
                    (work / "image-public").touch()
                else:
                    self.assertIsNone(staged["error"])
                    finals.append(staged)
            execute_leads(LeadQueue([target()], set(), 1), work, 1, consume,
                          renderer=streaming_renderer, streaming=True)
            self.assertEqual(len(partials), 2)
            self.assertEqual(len(finals), 1)
            self.assertEqual(finals[0]["artifacts"], [])

    def test_next_lead_is_prefetched_while_current_lead_is_rendered(self):
        with tempfile.TemporaryDirectory() as directory:
            received = []
            execute_leads(LeadQueue([target(hour=h) for h in (0, 6)], set(), 2), directory, 2,
                          lambda item, staged: received.append((item["hour"], staged["error"])),
                          renderer=lookahead_renderer, prefetch=True, prefetcher=lookahead_prepare)
            self.assertEqual(sorted(received), [(0, None), (6, None)])

    def test_gfs_leads_use_isolated_raw_caches_and_one_locked_prefix(self):
        from public_charts.extended_sources import ExtraFields
        with tempfile.TemporaryDirectory() as directory:
            work, received = Path(directory), []
            (work / "expected-renderers").write_text("2")
            execute_leads(LeadQueue([target("gfs", h) for h in (3, 6)], set(), 10), work, 2,
                          lambda item, staged: received.append(staged["error"]), renderer=concurrent_cmc_renderer)
            self.assertEqual(received, [None, None])
            extra = ExtraFields(work, "gfs", CYCLE)
            extra.checkpoints = work / "raw-cache/checkpoints" / CYCLE / "gfs"
            self.assertEqual(extra.checkpoint("sample.npz")["values"].tolist(), [9])

    def test_cmc_backlog_can_fill_all_four_slots_and_preserves_shared_checkpoints(self):
        from public_charts.extended_sources import ExtraFields
        with tempfile.TemporaryDirectory() as directory:
            work, received, starts = Path(directory), [], []
            (work / "expected-renderers").write_text("4")
            pending = [target(model) for model in ("aifs", "gfs", "aigfs")]
            queue = LeadQueue(pending + [target("cmc", h) for h in (72, 75, 78, 81)], set(), 10)
            for item in pending:
                queue.finished(item, {"type": "NotReady", "pending": True})

            def consume(item, staged):
                self.assertIsNone(staged["error"])
                self.assertEqual(item["model"], "cmc")
                self.assertTrue(all(Path(row["path"]).exists() for row in staged["artifacts"]))
                received.append(staged["pid"])

            budget=WorkerMemoryBudget(4,memory_reader=lambda:12*1024**3,host_reader=lambda:None)
            execute_leads(queue, work, 4, consume, renderer=concurrent_cmc_renderer,
                          started=lambda item, active: starts.append(active),memory_budget=budget)
            self.assertEqual(starts, [1, 2, 3, 4])
            self.assertEqual(len(set(received)), 4)
            extra = ExtraFields(work, "cmc", CYCLE)
            extra.checkpoints = work / "raw-cache/checkpoints" / CYCLE / "cmc"
            self.assertEqual(extra.checkpoint("sample.npz")["values"].tolist(), [306])
            self.assertFalse((work / "render-workers/cmc/leads").exists())

    def test_memory_headroom_limits_concurrency_without_a_model_specific_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            work, starts, received=Path(directory), [], []
            (work / "expected-renderers").write_text("2")
            queue=LeadQueue([target("cmc",h) for h in (72,75,78)],set(),10)
            def consume(item,staged):
                self.assertIsNone(staged["error"])
                received.append(item["hour"])
            budget=WorkerMemoryBudget(3,memory_reader=lambda:3*1024**3,host_reader=lambda:None,
                                       rss_reader=lambda pid:None)
            execute_leads(queue,work,3,consume,renderer=concurrent_cmc_renderer,
                          started=lambda item,active:starts.append(active),memory_budget=budget)
            self.assertEqual(sorted(received),[72,75,78])
            self.assertEqual(max(starts),2)

    def test_paused_pool_resumes_queued_work_when_memory_recovers(self):
        with tempfile.TemporaryDirectory() as directory:
            recovered, received, idle = threading.Event(), [], []
            budget=WorkerMemoryBudget(2,memory_reader=lambda:(8 if recovered.is_set() else .5)*1024**3,
                                       host_reader=lambda:None)
            def on_idle():
                idle.append(True)
                recovered.set()
            execute_leads(LeadQueue([target()],set(),1),directory,2,
                          lambda item,staged:received.append(staged),renderer=every_product_renderer,
                          on_idle=on_idle,memory_budget=budget)
            self.assertTrue(idle)
            self.assertEqual(len(received),1)
            self.assertIsNone(received[0]["error"])
            self.assertEqual(budget.summary()["memory_pause_count"],1)
            self.assertFalse(budget.tasks)

    def test_checkpoint_lock_releases_after_error(self):
        from public_charts.extended_sources import ExtraFields
        with tempfile.TemporaryDirectory() as directory:
            extra = ExtraFields(directory, "cmc", CYCLE)
            with self.assertRaisesRegex(RuntimeError, "test"):
                with extra.checkpoint_lock():
                    raise RuntimeError("test")
            with extra.checkpoint_lock():
                self.assertTrue((extra.checkpoints / ".writer.lock").exists())

    def test_continuous_refresh_adds_new_lead_without_repeating_prepared_lead(self):
        with tempfile.TemporaryDirectory() as directory:
            hours, refreshed = [], []

            def refresh():
                refreshed.append(True)
                return [target(), target(hour=6)]

            execute_leads(LeadQueue([target()], set(), 10), directory, 4,
                          lambda item, staged: hours.append(item["hour"]), renderer=every_product_renderer,
                          refresh=refresh, refresh_seconds=.1, idle_seconds=.2)
            self.assertEqual(sorted(hours), [0, 6])
            self.assertTrue(refreshed)

    def test_an_image_that_has_to_be_drawn_again_is_delivered_again(self):
        # A helper's new lease lists what the coordinator has; an image drawn before but lost is not in it.
        lead = target()
        queue = LeadQueue([lead], set(), 10)
        lost = sorted(queue.expected(lead))[0]
        with tempfile.TemporaryDirectory() as directory:
            finals = []

            def consume(item, staged):
                finals.append({policy.key(*(item[name] for name in ("model", "cycle", "hour")),
                                          artifact["product"], artifact["domain"]) for artifact in staged["artifacts"]})
                if len(finals) == 1:
                    with queue.lock:
                        queue.existing.discard(lost)

            execute_leads(queue, directory, 2, consume, renderer=every_product_renderer,
                          refresh=lambda: [lead], refresh_seconds=.1, idle_seconds=1)
        self.assertEqual(len(finals), 2)
        self.assertIn(lost, finals[1])

    def test_an_idle_run_hands_over_as_soon_as_it_stops_taking_leads(self):
        """Nothing running and no new lead allowed: waiting out the window only delays the next run."""
        with tempfile.TemporaryDirectory() as directory:
            started, hours = time.monotonic(), []
            execute_leads(LeadQueue([], set(), 10), directory, 1, lambda item, staged: hours.append(item["hour"]),
                          renderer=every_product_renderer, refresh=lambda: [], refresh_seconds=.1, idle_seconds=60,
                          can_schedule=lambda: True, can_prepare=lambda: time.monotonic()-started < .5)
            self.assertLess(time.monotonic()-started, 20)
            self.assertEqual(hours, [])

    def test_the_handover_waits_for_running_leads_and_ready_work_can_still_extend_it(self):
        for extends, expected in ((False, [0]), (True, [0, 6])):
            with self.subTest(extends=extends), tempfile.TemporaryDirectory() as directory:
                queue, hours, running, extended = LeadQueue([target(), target(hour=6)], set(), 10), [], [], []

                def can_schedule():
                    # As BatchWindow.extend: ready work found while the window closes reopens it.
                    if extends and running and not extended and queue.operational_waiting():
                        extended.append(True)
                    return True

                execute_leads(queue, directory, 1,
                              lambda item, staged: hours.append(item["hour"]) if not staged.get("partial") else None,
                              renderer=every_product_renderer, started=lambda item, active: running.append(item),
                              refresh=lambda: [], refresh_seconds=60, idle_seconds=60,
                              can_schedule=can_schedule,
                              # The window closes while the first lead runs.
                              can_prepare=lambda: not running or bool(extended) and len(running) < 2)
                self.assertEqual(sorted(hours), expected)

    def test_stop_condition_drains_started_work_without_submitting_more(self):
        with tempfile.TemporaryDirectory() as directory:
            stop, hours = threading.Event(), []
            execute_leads(LeadQueue([target(hour=h) for h in (0, 6, 12, 18)], set(), 10), directory, 4,
                          lambda item, staged: hours.append(item["hour"]), renderer=every_product_renderer,
                          started=lambda item, active: stop.set(), can_schedule=lambda: not stop.is_set())
            self.assertEqual(hours, [0])

    def test_healthy_helper_can_receive_work_after_the_idle_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            hours=[]
            started=time.monotonic()
            def refresh():
                return [target()] if time.monotonic()-started >= .5 else []
            def healthy():
                return not hours and time.monotonic()-started < 30
            execute_leads(LeadQueue([],set(),1),directory,1,
                          lambda item,staged:hours.append((item["hour"],staged["error"])),
                          renderer=every_product_renderer,refresh=refresh,refresh_seconds=.2,
                          idle_seconds=.01,keep_alive=healthy,can_schedule=healthy)
            self.assertEqual(hours,[(0,None)])

    def test_stop_after_prefetch_does_not_start_a_memory_heavy_renderer(self):
        with tempfile.TemporaryDirectory() as directory:
            work, starts, received = Path(directory), [], []
            execute_leads(LeadQueue([target()], set(), 1), work, 1,
                          lambda *args: received.append(args), renderer=every_product_renderer,
                          prefetch=True, prefetcher=prepare_then_stop,
                          started=lambda *args: starts.append(args),
                          can_schedule=lambda: not (work / "memory-guard").exists())
            self.assertEqual(starts, [])
            self.assertEqual(received, [])

    def test_a_prepared_lead_still_renders_while_finishing_held_work(self):
        with tempfile.TemporaryDirectory() as directory:
            work, received = Path(directory), []
            execute_leads(LeadQueue([target(), target(hour=6)], set(), 2), work, 1,
                          lambda item, staged: received.append((item["hour"], staged["error"])),
                          renderer=every_product_renderer, prefetch=True, prefetcher=prepare_then_stop,
                          prepare_workers=1, can_schedule=lambda: not (work / "memory-guard").exists(),
                          can_finish=lambda: True)
            self.assertEqual(received, [(0, None)])

    def test_prepared_lead_returns_when_memory_never_admits_render(self):
        class Budget(WorkerMemoryBudget):
            def can_start(self,phase="render",target=None):
                return phase == "prepare" and super().can_start(phase,target)
        with tempfile.TemporaryDirectory() as directory:
            work, starts, received = Path(directory), [], []
            budget = Budget(1,memory_reader=lambda:12*1024**3,host_reader=lambda:None)
            execute_leads(LeadQueue([target()],set(),1),work,1,
                          lambda item,staged:received.append(staged["error"]),
                          renderer=every_product_renderer,prefetch=True,prefetcher=prepare_then_stop,
                          started=lambda *args:starts.append(args),memory_budget=budget,
                          helper_memory_wait=0)
            self.assertEqual(starts,[])
            self.assertEqual([error["reason"] for error in received],["helper_memory_pressure"])

    def test_unstarted_lead_returns_when_preparation_exceeds_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            received = []
            budget = WorkerMemoryBudget(1,memory_reader=lambda:512*1024**2,host_reader=lambda:None)
            execute_leads(LeadQueue([target()],set(),1),Path(directory),1,
                          lambda item,staged:received.append(staged["error"]),
                          renderer=every_product_renderer,prefetch=True,prefetcher=prepare_then_stop,
                          memory_budget=budget,helper_memory_wait=0)
            self.assertEqual([error["reason"] for error in received],["helper_memory_pressure"])

    def test_next_lead_renders_while_coordinator_uploads_previous_lead(self):
        with tempfile.TemporaryDirectory() as directory:
            work, parent, hours = Path(directory), threading.get_ident(), []

            def consume(item, staged):
                self.assertEqual(threading.get_ident(), parent)
                self.assertIsNone(staged["error"])
                if item["hour"] == 0:
                    deadline = time.monotonic() + 30
                    while not (work / "next-rendered").exists() and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue((work / "next-rendered").exists())
                hours.append(item["hour"])

            execute_leads(LeadQueue([target(), target(hour=6)], set(), 2), work, 2, consume,
                          renderer=ahead_renderer)
            self.assertEqual(sorted(hours), [0, 6])

    def test_validated_image_survives_producer_deletion_and_checkpoint_is_shared(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = stage_lead(target(), root, set(), renderer=sample_renderer)
            self.assertIsNone(result["error"])
            self.assertTrue(Path(result["artifacts"][0]["path"]).is_file())
            self.assertEqual(result["artifacts"][1]["alias_of"], ("surfce", "hkor"))
            self.assertFalse((root / "render-workers/aifs/raw-cache/images").exists())
            self.assertTrue((root / "raw-cache/checkpoints" / CYCLE / "aifs/sample.txt").is_file())

    def test_partial_artifacts_are_retained_on_pending_input(self):
        def partial(*args, **kwargs):
            sample_renderer(*args, **kwargs)
            raise NotReady("Upstream pending")

        with tempfile.TemporaryDirectory() as directory:
            result = stage_lead(target(), directory, set(), renderer=partial)
            self.assertEqual(result["error"], {"type": "NotReady", "pending": True})
            self.assertEqual(len(result["artifacts"]), 2)

    def test_cleanup_is_scoped_and_preserves_checkpoints(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("fields", "images", "checkpoints"):
                (root / "raw-cache" / name).mkdir(parents=True)
            cleanup_raw(root)
            self.assertTrue((root / "raw-cache/checkpoints").is_dir())
            self.assertFalse((root / "raw-cache/fields").exists())
            with self.assertRaises(ValueError):
                child_path(root, "..", "outside")

    def test_spawn_has_two_renderers_but_git_publisher_is_parent_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout, remote = make_repository(root)
            work = root / "work"
            work.mkdir()
            parent = os.getpid()
            received, snapshots, pixels = [], [], []

            def consume(item, staged):
                self.assertEqual(os.getpid(), parent)
                self.assertIsNone(staged["error"])
                self.assertFalse(staged["result"]["secret_visible"])
                self.assertNotEqual(staged["pid"], parent)
                received.append(staged["pid"])
                with Image.open(staged["artifacts"][0]["path"]) as image:
                    pixels.append(image.convert("RGB").tobytes())
                snapshots.append(item["model"])
                (checkout / MANIFEST).write_text(json.dumps({"charts": snapshots}), encoding="utf-8")
                publish_manifest(checkout)
                self.assertEqual(json.loads(git(remote, "show", f"main:{MANIFEST}"))["charts"], snapshots)
                if len(received) == 1:
                    self.assertFalse((work / "gfs-finished").exists())
                    (work / "first-published").touch()

            with patch.dict(os.environ, {"PUBLIC_CHARTS_DRIVE_REFRESH_TOKEN": "test-not-a-real-token",
                                         "PUBLIC_CHARTS_DRIVE2_REFRESH_TOKEN": "test-not-a-real-token"}):
                execute_leads(LeadQueue([target(), target("gfs")], set(), 1), work, 2, consume,
                              renderer=synchronized_renderer)
            self.assertEqual(len(set(received)), 2)
            self.assertEqual(snapshots, ["aifs", "gfs"])
            self.assertEqual(pixels[0], pixels[1])
            self.assertFalse((work / "render-workers/aifs/staged").exists())
            self.assertTrue((work / "raw-cache/checkpoints" / CYCLE / "aifs/sample.txt").exists())
            serial = stage_lead(target(), work, set(), renderer=sample_renderer)
            with Image.open(serial["artifacts"][0]["path"]) as image:
                self.assertEqual(image.convert("RGB").tobytes(), pixels[0])


class FakeStore:
    folder_id = "test-folder"

    def __init__(self):
        self.parent = os.getpid()
        self.data, self.uploads = {}, []

    def verify_account_and_folder(self):
        pass

    def read_json(self, name, default):
        return self.data.get(name, default)

    def inventory(self):
        return []

    def write_json(self, name, value):
        assert os.getpid() == self.parent
        self.data[name] = json.loads(json.dumps(value))

    def upload_image(self, path, key):
        assert os.getpid() == self.parent
        self.uploads.append(key)
        return {"file_id": key, "url": "https://example.invalid/chart.webp",
                "size": Path(path).stat().st_size, "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest()}


class R2DualWriteTests(unittest.TestCase):
    def test_coordinator_mirrors_every_git_manifest_to_r2_and_forces_the_last_one(self):
        from public_charts import r2

        class DriveStore(FakeStore):
            def upload_image(self, path, key):
                record = super().upload_image(path, key)
                file_id = hashlib.sha256(key.encode()).hexdigest()[:20]
                return {**record, "file_id": file_id, "url": r2.DRIVE_URL.format(file_id)}

        class Client:
            writes = reads = 0
            def __init__(self):
                self.objects = {}
            def put(self, key, body, **kwargs):
                self.writes += 1
                self.objects[key] = body
            def get(self, key):
                self.reads += 1
                return self.objects.get(key)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = argparse.Namespace(models=["aifs", "gfs"], cycle=CYCLE, hours=[0],
                                      start_cycle=None, dry_run=False, workdir=root / "work", local=False,
                                      max_leads=1, force=False, workers=1, cache_root=None,
                                      max_bytes=1_000_000, manifest=root / "manifest.json",
                                      publish_incremental=True, fail_fast=True)
            client, forced = Client(), []
            publisher = r2.R2Publisher(client, emit=lambda item: None)
            original = publisher.publish
            def publish(manifest, *, force=False):
                forced.append(force)
                return original(manifest, force=force)
            publisher.publish = publish
            def execute(*positional, **kwargs):
                return execute_leads(*positional, **kwargs, renderer=sample_renderer)
            with patch("public_charts_run.execute_leads", side_effect=execute),                  patch("public_charts_run.verify_public_url"),                  patch("public_charts_run.publish_manifest"),                  patch("public_charts.r2.publisher_from_env", return_value=("shadow", publisher)):
                self.assertEqual(run(args, DriveStore()), 0)
            self.assertTrue(forced and forced[-1], "The final snapshot must bypass write coalescing")
            index = json.loads(client.objects[r2.INDEX_KEY])
            manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
            self.assertEqual(sum(item["count"] for item in index["runs"].values()), len(manifest["charts"]))
            self.assertEqual(set(index["runs"]), {f"aifs/{CYCLE}", f"gfs/{CYCLE}"})
            for run_name, item in index["runs"].items():
                fragment = json.loads(client.objects[r2.fragment_key(run_name, item["rev"])])
                urls = {r2.DRIVE_URL.format(chart[3]) for chart in fragment["charts"]}
                self.assertEqual(urls, {row["url"] for row in manifest["charts"]
                                        if f"{row['model']}/{row['cycle']}" == run_name})


class CoordinatorTests(unittest.TestCase):
    def test_first_verified_image_is_public_while_its_lead_is_still_running(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            args=argparse.Namespace(models=["aifs"],cycle=CYCLE,hours=[0],start_cycle=None,dry_run=False,
                                    workdir=root/"work",local=False,max_leads=1,force=False,workers=1,
                                    cache_root=None,max_bytes=1_000_000,manifest=root/"manifest.json",
                                    publish_incremental=True,fail_fast=True)
            store, published=FakeStore(),[]
            def execute(*positional,**kwargs):
                return execute_leads(*positional,**kwargs,renderer=streaming_renderer)
            def publish(_):
                value=json.loads(args.manifest.read_text(encoding="utf-8"))
                if not published:
                    self.assertFalse((args.workdir/"lead-finished").exists())
                    self.assertGreater(len(value["charts"]),0)
                    (args.workdir/"image-public").touch()
                published.append(value)
            with patch("public_charts_run.execute_leads",side_effect=execute), \
                 patch("public_charts_run.verify_public_url"), \
                 patch("public_charts_run.publish_manifest",side_effect=publish):
                self.assertEqual(run(args,store),0)
            self.assertTrue((args.workdir/"lead-finished").exists())
            self.assertEqual(len(published[-1]["charts"]),2)

    def test_publishes_each_lead_and_preserves_aliases_without_worker_drive_access(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = argparse.Namespace(models=["aifs", "gfs"], cycle=CYCLE, hours=[0],
                                      start_cycle=None, dry_run=False, workdir=root / "work", local=False,
                                      max_leads=1, force=False, workers=1, cache_root=None,
                                      max_bytes=1_000_000, manifest=root / "manifest.json",
                                      publish_incremental=True, fail_fast=True)
            store, published = FakeStore(), []
            real_execute = execute_leads

            def execute(*args, **kwargs):
                return real_execute(*args, **kwargs, renderer=sample_renderer)

            def publish(_):
                value = json.loads(args.manifest.read_text(encoding="utf-8"))
                published.append(len(value["charts"]))

            with patch("public_charts_run.execute_leads", side_effect=execute), \
                 patch("public_charts_run.verify_public_url") as verify, \
                 patch("public_charts_run.publish_manifest", side_effect=publish):
                self.assertEqual(run(args, store), 0)
            self.assertGreaterEqual(len(published), 2)
            self.assertIn(published[0], (1, 2))
            self.assertEqual(published[-1], 4)
            self.assertEqual(store.data["manifest.json"], json.loads(args.manifest.read_text(encoding="utf-8")))
            self.assertEqual(len(store.uploads), 2)
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(len({row["file_id"] for row in store.data["state.json"]["rows"]}), 2)
            self.assertEqual(json.loads((args.workdir / "cleanup-plan.json").read_text(encoding="utf-8"))["delete_ids"], [])

    def test_a_later_lead_stays_private_until_the_earlier_lead_is_public(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = argparse.Namespace(models=["aifs"], cycle=CYCLE, hours=[0, 6],
                                      start_cycle=None, dry_run=False, workdir=root / "work", local=False,
                                      max_leads=2, force=False, workers=1, cache_root=None,
                                      max_bytes=1_000_000, manifest=root / "manifest.json",
                                      publish_incremental=True, fail_fast=True,
                                      publish_interval_seconds=0, state_interval_seconds=3600)
            store, public = FakeStore(), []

            def public_hours():
                return sorted({row["hour"] for row in json.loads(args.manifest.read_text(encoding="utf-8"))["charts"]})

            def execute(queue, work, workers, consume, **kwargs):
                def wait(done):
                    deadline = time.monotonic() + 30
                    while not done():
                        if time.monotonic() > deadline:
                            self.fail("Publication did not settle")
                        kwargs["on_idle"]()
                        time.sleep(.02)

                first, second = queue.next(set()), queue.next(set())
                self.assertEqual((first["hour"], second["hour"]), (0, 6))
                for item in (second, first):
                    staged = stage_lead(item, work, set(), renderer=sample_renderer)
                    queue.rendered(item, staged)
                    queue.finished(item, staged["error"])
                    consume(item, staged)
                    if item is second:
                        wait(lambda: '"publication_held"' in sys.stdout.getvalue())
                    else:
                        wait(lambda: public_hours() == [0, 6])
                    public.append(public_hours())

            with patch("public_charts_run.execute_leads", side_effect=execute), \
                 patch("public_charts_run.verify_public_url"), \
                 patch("public_charts_run.publish_manifest"), \
                 patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(run(args, store), 0)
            self.assertEqual(public, [[], [0, 6]])
            events = [json.loads(line) for line in output.getvalue().splitlines() if line.startswith("{")]
            self.assertIn({"event": "publication_held", "model": "aifs", "cycle": CYCLE, "hour": 6, "behind_hour": 0},
                          events)
            waited = [event for event in events if event.get("event") == "image_published" and event["hour"] == 6]
            self.assertTrue(waited and all("order_wait_seconds" in event for event in waited))

    def test_images_are_reported_public_only_once_the_r2_index_lists_them(self):
        """The page reads the R2 index: a deferred or failed index write is retried, not reported."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = argparse.Namespace(models=["aifs"], cycle=CYCLE, hours=[0],
                                      start_cycle=None, dry_run=False, workdir=root / "work", local=False,
                                      max_leads=2, force=False, workers=1, cache_root=None,
                                      max_bytes=1_000_000, manifest=root / "manifest.json",
                                      publish_incremental=True, fail_fast=True,
                                      publish_interval_seconds=0, state_interval_seconds=3600)

            class Publisher:
                latest = None
                calls = []

                def due(self):
                    return False

                def publish(self, manifest, *, force=False):
                    self.calls.append((len(manifest["charts"]), force))
                    print(json.dumps({"event": "index", "call": len(self.calls)}))
                    return "deferred" if len(self.calls) == 1 else "failed" if len(self.calls) == 2 else "published"

            def execute(queue, work, workers, consume, **kwargs):
                item = queue.next(set())
                staged = stage_lead(item, work, set(), renderer=sample_renderer)
                queue.rendered(item, staged)
                queue.finished(item, staged["error"])
                consume(item, staged)
                deadline = time.monotonic() + 30
                while '"image_published"' not in sys.stdout.getvalue():
                    if time.monotonic() > deadline:
                        self.fail("Publication did not settle")
                    kwargs["on_idle"]()
                    time.sleep(.01)

            with patch("public_charts_run.execute_leads", side_effect=execute), \
                 patch("public_charts_run.verify_public_url"), \
                 patch("public_charts_run.publish_manifest"), \
                 patch("public_charts.r2.publisher_from_env", return_value=("required", Publisher())), \
                 patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(run(args, FakeStore()), 0)
            events = [json.loads(line) for line in output.getvalue().splitlines() if line.startswith("{")]
            names = [event.get("event") for event in events if event.get("event") in ("index", "image_published")]
            self.assertEqual(names[:3], ["index", "index", "index"])
            self.assertIn("image_published", names[3:])

    def test_the_r2_index_keeps_up_with_every_snapshot(self):
        from public_charts import r2
        import public_charts_run
        source = Path(public_charts_run.__file__).read_text(encoding="utf-8")
        interval = re.search(r'"--publish-interval-seconds", type=float, default=(\d+)', source)
        self.assertLessEqual(r2.MIN_INDEX_SECONDS, int(interval.group(1)))

    def test_drive_state_is_written_once_per_interval_and_always_at_the_end(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = argparse.Namespace(models=["aifs", "gfs"], cycle=CYCLE, hours=[0, 6],
                                      start_cycle=None, dry_run=False, workdir=root / "work", local=False,
                                      max_leads=2, force=False, workers=1, cache_root=None,
                                      max_bytes=1_000_000, manifest=root / "manifest.json",
                                      publish_incremental=True, fail_fast=True,
                                      publish_interval_seconds=0, state_interval_seconds=3600)
            store, writes, published = FakeStore(), [], []
            original = store.write_json

            def write_json(name, value):
                writes.append(name)
                original(name, value)
            store.write_json = write_json

            def execute(*positional, **kwargs):
                return execute_leads(*positional, **kwargs, renderer=sample_renderer)

            with patch("public_charts_run.execute_leads", side_effect=execute),                  patch("public_charts_run.verify_public_url"),                  patch("public_charts_run.publish_manifest", side_effect=lambda _: published.append(1)):
                self.assertEqual(run(args, store), 0)
            self.assertGreaterEqual(len(published), 4, "Git publication keeps its own short interval")
            self.assertEqual(writes.count("manifest.json"), 1, "Private manifest copy: final only")
            self.assertLessEqual(writes.count("state.json"), 3, "Drive state: first, end-of-run and final only")
            final = json.loads(args.manifest.read_text(encoding="utf-8"))
            self.assertEqual(store.data["manifest.json"], final, "Cleanup requires the final Drive manifest")
            self.assertEqual(len({row["file_id"] for row in store.data["state.json"]["rows"]}), 4)

    def test_transient_mid_run_drive_write_failure_does_not_stop_production(self):
        from public_charts_drive import ChartDriveError
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = argparse.Namespace(models=["aifs", "gfs"], cycle=CYCLE, hours=[0, 6],
                                      start_cycle=None, dry_run=False, workdir=root / "work", local=False,
                                      max_leads=2, force=False, workers=1, cache_root=None,
                                      max_bytes=1_000_000, manifest=root / "manifest.json",
                                      publish_incremental=True, fail_fast=True,
                                      publish_interval_seconds=0, state_interval_seconds=0)
            store, failed = FakeStore(), []
            original = store.write_json

            def write_json(name, value):
                if name == "state.json" and not failed and "state.json" in store.data:
                    failed.append(name)
                    raise ChartDriveError("timeout", transient=True, reason="timeout")
                original(name, value)
            store.write_json = write_json

            def execute(*positional, **kwargs):
                return execute_leads(*positional, **kwargs, renderer=sample_renderer)

            with patch("public_charts_run.execute_leads", side_effect=execute),                  patch("public_charts_run.verify_public_url"),                  patch("public_charts_run.publish_manifest"),                  patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(run(args, store), 0)
            self.assertEqual(failed, ["state.json"])
            self.assertIn('"event": "drive_state_deferred"', output.getvalue())
            self.assertEqual(store.data["manifest.json"], json.loads(args.manifest.read_text(encoding="utf-8")))

    def test_upload_failure_keeps_verified_rows_only_and_blocks_failed_file_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = argparse.Namespace(models=["aifs", "gfs"], cycle=CYCLE, hours=[0],
                                      start_cycle=None, dry_run=False, workdir=root / "work", local=False,
                                      max_leads=1, force=False, workers=1, cache_root=None,
                                      max_bytes=1_000_000, manifest=root / "manifest.json",
                                      publish_incremental=True, fail_fast=True)
            store = FakeStore()
            original_upload = store.upload_image

            def upload(path, key):
                if key.startswith("gfs/"):
                    raise RuntimeError("Simulated failed upload")
                return original_upload(path, key)

            def execute(*args, **kwargs):
                return execute_leads(*args, **kwargs, renderer=sample_renderer)

            with patch("public_charts_run.execute_leads", side_effect=execute), \
                 patch("public_charts_run.verify_public_url"), \
                 patch("public_charts_run.publish_manifest"), \
                 patch.object(store, "upload_image", side_effect=upload):
                with self.assertRaisesRegex(RuntimeError, "failed upload"):
                    run(args, store)
            self.assertEqual({row["model"] for row in store.data["manifest.json"]["charts"]}, {"aifs"})
            self.assertEqual(len(store.data["state.json"]["rows"]), 2)
            self.assertEqual(json.loads((args.workdir / "cleanup-plan.json").read_text(encoding="utf-8"))["delete_ids"], [])


if __name__ == "__main__":
    unittest.main()
