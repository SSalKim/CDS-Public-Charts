import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

from public_charts import npz,policy
from public_charts.extended_sources import ExtraFields
from public_charts.parallel import (SLOW_PREPARE_SECONDS,SURFACE_PREFETCH_EXCLUDED,YIELD_LIMIT_SECONDS,LeadQueue,child_path,
                                    execute_leads,last_worker_yielders,lead_workspace,prepare_lead,prepare_was_slow)
from public_charts.producer import prefetch_surface
from public_charts.resources import WorkerMemoryBudget
from public_charts.sources import Decoded,HttpCache,NotReady,SourceDeferred
from test_public_charts_parallel import every_product_renderer

CYCLE="2026120212"


def target(model="icon",hour=108,cycle=CYCLE):
    return {"model":model,"cycle":cycle,"hour":hour}


def slow_icon_prepare(item,work):
    """ICON's server is slow (one second per lead); GFS prepares at once. Records start order."""
    work=Path(work)
    (work/f'start-{item["model"]}-{item["hour"]}').write_text(json.dumps(time.time()),encoding="utf-8")
    if item["model"]=="icon":
        time.sleep(1)
    return {"error":None,"inputs":{"seconds":.1}}


class SurfacePrefetchTests(unittest.TestCase):
    def test_prepare_fetches_surface_inputs_into_the_render_caches_for_every_model_but_ukmo(self):
        self.assertEqual(SURFACE_PREFETCH_EXCLUDED,{"ukmo"})
        base={"pressure_msl":1}
        for model,hour,expected in (("icon",108,True),("gfs",6,True),("cmc",12,True),("ukmo",6,False)):
            with self.subTest(model=model), tempfile.TemporaryDirectory() as work, \
                    patch("public_charts.sources.collect",return_value=(base,{"sources":[]},{})), \
                    patch("public_charts.producer.prefetch_surface") as surface:
                item=target(model,hour)
                result=prepare_lead(item,work)
                self.assertIsNone(result["error"])
                self.assertEqual(surface.called,expected)
                self.assertEqual("surface_seconds" in result,expected)
                if expected:
                    model_id,cycle,hour_,root,arrays,checkpoints=surface.call_args.args
                    self.assertEqual((model_id,cycle,hour_),(model,CYCLE,hour))
                    self.assertIs(arrays,base)
                    # The same raw cache and checkpoints that stage_lead renders from.
                    self.assertEqual(Path(root),child_path(lead_workspace(work,item),"raw-cache"))
                    self.assertEqual(Path(checkpoints),child_path(Path(work),"raw-cache","checkpoints"))

    def test_slow_surface_inputs_wait_on_the_prepare_worker_for_this_lead_only(self):
        with tempfile.TemporaryDirectory() as work, \
                patch("public_charts.sources.collect",return_value=({},{"sources":[]},{})), \
                patch("public_charts.producer.prefetch_surface",side_effect=SourceDeferred("source_mirrors_transient")):
            # First time: the upper-air charts go ahead, the surface is marked pending with its reason.
            first=prepare_lead(target(),work)
            self.assertIsNone(first["error"])
            self.assertEqual(first["surface_pending"],"source_mirrors_transient")
            # Second time the lead is prepared, its surface inputs are waited for as before.
            error=prepare_lead(target(),work)["error"]
        self.assertEqual(error,{"type":"SourceDeferred","pending":True,"reason":"source_mirrors_transient",
                                "phase":"surface"})
        queue=LeadQueue([target()],set(),2)
        queue.finished(target(),error)
        # Only this lead waits; later leads of the cycle are still prepared.
        self.assertIn(("icon",CYCLE,108),queue.retry_after)
        self.assertNotIn(("icon",CYCLE),queue.retry_after)
        # Missing upper-air inputs keep their usual meaning (the lead is not published yet).
        with tempfile.TemporaryDirectory() as work, \
                patch("public_charts.sources.collect",side_effect=NotReady("not yet")), \
                patch("public_charts.producer.prefetch_surface") as surface:
            error=prepare_lead(target(),work)["error"]
        surface.assert_not_called()
        self.assertNotIn("phase",error)

    def test_upper_air_goes_ahead_while_slow_surface_inputs_load_in_the_background(self):
        from public_charts import parallel
        finished=[]
        def slow_surface(*args):
            time.sleep(.6)
            finished.append(True)
        with tempfile.TemporaryDirectory() as work, \
                patch.object(parallel,"SURFACE_WAIT_SECONDS",.1), \
                patch("public_charts.sources.collect",return_value=({},{"sources":[]},{})), \
                patch("public_charts.producer.prefetch_surface",side_effect=slow_surface):
            started=time.monotonic()
            result=prepare_lead(target(),work)
            self.assertLess(time.monotonic()-started,.5)
            self.assertIsNone(result["error"])
            self.assertEqual(result["surface_pending"],policy.SURFACE_LOADING)
            time.sleep(.8)
            self.assertEqual(finished,[True])           # the fetch carried on in the background
            # The lead comes back for its surface charts; this time everything is waited for.
            result=prepare_lead(target(),work)
            self.assertIsNone(result["error"])
            self.assertNotIn("surface_pending",result)
        # A quick surface fetch keeps the old single pass.
        with tempfile.TemporaryDirectory() as work, \
                patch("public_charts.sources.collect",return_value=({},{"sources":[]},{})), \
                patch("public_charts.producer.prefetch_surface"):
            self.assertNotIn("surface_pending",prepare_lead(target(),work))

    def test_a_loading_surface_comes_back_soon_and_other_pending_surfaces_wait_as_before(self):
        queue=LeadQueue([target(hour=108),target(hour=120)],set(),4)
        first=queue.next(set())
        with patch("public_charts.parallel.time.monotonic",return_value=1000):
            queue.finished(first,{"type":"NotReady","pending":True,"phase":"surface","reason":policy.SURFACE_LOADING})
        self.assertEqual(queue.retry_after[("icon",CYCLE,108)],1000+10)
        self.assertIn(target(hour=108),queue.queues["icon"])           # back without a plan refresh
        with patch("public_charts.parallel.time.monotonic",return_value=1011):
            self.assertEqual(queue.next(set()),target(hour=108))
        queue=LeadQueue([target(hour=108)],set(),4)
        first=queue.next(set())
        queue.finished(first,{"type":"NotReady","pending":True,"phase":"surface","reason":"source_mirrors_transient"})
        self.assertNotIn(target(hour=108),queue.queues["icon"])

    def test_surface_prefetch_runs_the_render_preparations_without_drawing(self):
        cases=((target(hour=108),["window","total"]),(target(hour=0),["window"]),
               (target("aigfs",hour=6),["total"]),(target(hour=6,cycle="2027061512"),["total"]))
        for item,expected in cases:
            with self.subTest(**item), \
                    patch("public_charts.producer.prepare_surface",return_value=({"surface":1},{},None)) as surface, \
                    patch("public_charts.producer.prepare_diagnostic") as diagnostic, \
                    patch("public_charts.producer.render") as render:
                prefetch_surface(item["model"],item["cycle"],item["hour"],"raw",{"base":1},"checkpoints")
                surface.assert_called_once()
                self.assertEqual(surface.call_args.args[7],"checkpoints")
                self.assertEqual([("total" if call.kwargs["cumulative"] else "window") for call in diagnostic.call_args_list],
                                 expected)
                # Diagnostics are built from the surface fields, as in produce_lead.
                self.assertTrue(all(call.args[4]=={"surface":1} for call in diagnostic.call_args_list))
                render.assert_not_called()

    def test_slow_models_step_aside_only_for_waiting_work_of_the_same_priority(self):
        queue=LeadQueue([target(hour=0),target("gfs",hour=0)],set(),2)
        self.assertEqual(queue.next(set(),yield_models={"icon"})["model"],"gfs")
        # With nobody else waiting, the slow model still gets the worker.
        self.assertEqual(queue.next(set(),yield_models={"icon"})["model"],"icon")
        # New ICON inputs are not held back for GFS refresh work.
        refresh=policy.expected_keys("gfs",CYCLE,0)
        queue=LeadQueue([target(hour=0),target("gfs",hour=0)],set(),2,published=refresh)
        self.assertEqual(queue.next(set(),yield_models={"icon"})["model"],"icon")

    def test_a_slow_model_stops_yielding_after_its_lead_waited_ten_minutes(self):
        items=[target(hour=0),target(hour=3),target("gfs",hour=0),target("gfs",hour=3)]
        queue=LeadQueue(items,set(),10)
        queue.source_monitor=True
        with patch("public_charts.parallel.time.monotonic",return_value=1000):
            for item in items:
                queue.source_observed(item)
        with patch("public_charts.parallel.time.monotonic",return_value=1000+YIELD_LIMIT_SECONDS-1):
            self.assertEqual(queue.next(set(),yield_models={"icon"})["model"],"gfs")
        with patch("public_charts.parallel.time.monotonic",return_value=1000+YIELD_LIMIT_SECONDS):
            self.assertEqual(queue.next(set(),yield_models={"icon"})["model"],"icon")
        # Leads without a discovery time (validated path) keep the plain last-worker rule.
        queue=LeadQueue([target(hour=0),target("gfs",hour=0)],set(),2)
        with patch("public_charts.parallel.time.monotonic",return_value=10**6):
            self.assertEqual(queue.next(set(),yield_models={"icon"})["model"],"gfs")

    def test_slow_or_failing_prepares_mark_their_source_slow(self):
        self.assertEqual(SLOW_PREPARE_SECONDS,60)
        self.assertFalse(prepare_was_slow(4,None))
        self.assertTrue(prepare_was_slow(61,None))
        for kind in ("SourceDeferred","DiagnosticDeferred"):
            self.assertTrue(prepare_was_slow(4,{"type":kind,"pending":True}))
        # A lead that is simply not published yet says nothing about the server.
        self.assertFalse(prepare_was_slow(4,{"type":"NotReady","pending":True}))

    def test_only_the_last_free_prepare_worker_is_reserved(self):
        now=1000
        running=[("icon",now-90),("icon",now-10),("cmc",now-5)]
        # One worker left: ICON (running 90 s) and the model that was slow last time step aside.
        self.assertEqual(last_worker_yielders(running,{"ukmo"},4,now),{"icon","ukmo"})
        # Two or more free workers, or a single worker: nobody steps aside.
        self.assertEqual(last_worker_yielders(running[:2],{"ukmo"},4,now),set())
        self.assertEqual(last_worker_yielders([],{"icon"},1,now),set())

    def test_scheduler_runs_with_the_last_worker_rule(self):
        with tempfile.TemporaryDirectory() as directory:
            received=[]
            leads=[target(hour=hour) for hour in (0,3)]+[target("gfs",hour=hour) for hour in (0,3)]
            budget=WorkerMemoryBudget(1,memory_reader=lambda:64*1024**3,host_reader=lambda:None)
            with patch("public_charts.parallel.SLOW_PREPARE_SECONDS",.3):
                execute_leads(LeadQueue(leads,set(),4),directory,1,
                              lambda item,staged:received.append((item["model"],item["hour"],staged["error"])),
                              renderer=every_product_renderer,prefetch=True,prefetcher=slow_icon_prepare,
                              prepare_workers=2,memory_budget=budget)
            self.assertEqual(sorted(received),sorted((item["model"],item["hour"],None) for item in leads))



class SharedCacheWriteTests(unittest.TestCase):
    """12-22: a lead's surface fetch goes on in the background while another worker prepares the same lead
    again. Both wrote the same field through one ``.tmp`` name, and the slower one lost its file
    (FileNotFoundError; two production runs ended as failed)."""

    def together(self,call):
        """Run ``call`` in two threads; returns their errors."""
        errors=[]
        def run():
            try:
                call()
            except Exception as error:
                errors.append(error)
        threads=[threading.Thread(target=run) for _ in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(20)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        return errors

    def test_two_workers_can_save_the_same_surface_field(self):
        written=threading.Barrier(2)
        def save(stream,**arrays):
            npz_save(stream,**arrays)
            stream.flush()
            written.wait(10)   # both temporary files exist before either is moved into place
        npz_save=npz.save
        field=Decoded(np.arange(6.).reshape(2,3),np.array([1.,2.]),np.array([3.,4.,5.]),{"endStep":108})
        with tempfile.TemporaryDirectory() as work, patch("public_charts.npz.save",save):
            extra=ExtraFields(work,"gfs",CYCLE)
            path=extra.root/"108"/"temperature_2m.npz"
            self.assertEqual(self.together(lambda:extra.save(path,field)),[])
            with np.load(path) as data:
                np.testing.assert_array_equal(data["values"],field.values)
            self.assertEqual(json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))["field"],{"endStep":108})
            self.assertEqual(list(path.parent.glob("*.tmp")),[])

    def test_two_workers_can_download_the_same_message(self):
        written=threading.Barrier(2)
        write_bytes=Path.write_bytes
        def write(path,value):
            count=write_bytes(path,value)
            if path.suffix==".tmp":
                written.wait(10)
            return count
        class Body(io.BytesIO):
            def read1(self,size,decode_content=True): return super().read1(size)
        class Response:
            status_code=200
            headers={}
            def __init__(self): self.raw=Body(b"inventory")
            def raise_for_status(self): pass
            def close(self): pass
        with tempfile.TemporaryDirectory() as work, patch.object(Path,"write_bytes",write):
            caches=[HttpCache(work),HttpCache(work)]
            for cache in caches: cache.session.get=lambda *args,**kwargs:Response()
            results=[]
            errors=self.together(lambda:results.append(caches.pop().get("https://example.test/field.idx")))
            self.assertEqual(errors,[])
            self.assertEqual(results,[b"inventory"]*2)
            self.assertEqual(list(Path(work).rglob("*.tmp")),[])


if __name__=="__main__": unittest.main()
