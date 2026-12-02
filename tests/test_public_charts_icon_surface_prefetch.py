import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from public_charts.parallel import (SURFACE_PREFETCH_MODELS,LeadQueue,child_path,execute_leads,lead_workspace,
                                    prepare_lead)
from public_charts.producer import prefetch_surface
from public_charts.resources import WorkerMemoryBudget
from public_charts.sources import NotReady,SourceDeferred
from test_public_charts_parallel import every_product_renderer

CYCLE="2026120212"


def target(model="icon",hour=108,cycle=CYCLE):
    return {"model":model,"cycle":cycle,"hour":hour}


def concurrent_icon_prepare(item,work):
    """Records how many ICON preparations run at once; GFS prepares at once."""
    work=Path(work)
    if item["model"]=="icon":
        running=work/f'running-{item["hour"]}'
        running.touch()
        try:
            # Hold the slot until a third ICON preparation joins, or for six seconds (Windows spawns slowly).
            peak,deadline=0,time.monotonic()+6
            while peak<3 and time.monotonic()<deadline:
                peak=max(peak,sum(1 for path in work.iterdir() if path.name.startswith("running-")))
                time.sleep(.02)
            (work/f'peak-{item["hour"]}-{peak}').touch()
        finally:
            running.unlink()
    return {"error":None,"inputs":{"seconds":.1}}


class IconSurfacePrefetchTests(unittest.TestCase):
    def test_icon_prepare_fetches_surface_inputs_into_the_render_caches(self):
        base={"pressure_msl":1}
        for model,expected in (("icon",True),("gfs",False)):
            with self.subTest(model=model), tempfile.TemporaryDirectory() as work, \
                    patch("public_charts.sources.collect",return_value=(base,{"sources":[]},{})), \
                    patch("public_charts.producer.prefetch_surface") as surface:
                item=target(model,hour=108 if model=="icon" else 6)
                result=prepare_lead(item,work)
                self.assertIsNone(result["error"])
                self.assertEqual(surface.called,expected)
                self.assertEqual("surface_seconds" in result,expected)
                if expected:
                    model_id,cycle,hour,root,arrays,checkpoints=surface.call_args.args
                    self.assertEqual((model_id,cycle,hour),("icon",CYCLE,108))
                    self.assertIs(arrays,base)
                    # The same raw cache and checkpoints that stage_lead renders from.
                    self.assertEqual(Path(root),child_path(lead_workspace(work,item),"raw-cache"))
                    self.assertEqual(Path(checkpoints),child_path(Path(work),"raw-cache","checkpoints"))
        self.assertEqual(SURFACE_PREFETCH_MODELS,{"icon"})

    def test_slow_surface_inputs_wait_on_the_prepare_worker_for_this_lead_only(self):
        with tempfile.TemporaryDirectory() as work, \
                patch("public_charts.sources.collect",return_value=({},{"sources":[]},{})), \
                patch("public_charts.producer.prefetch_surface",side_effect=SourceDeferred("source_mirrors_transient")):
            error=prepare_lead(target(),work)["error"]
        self.assertEqual(error,{"type":"SourceDeferred","pending":True,"reason":"source_mirrors_transient",
                                "phase":"surface"})
        queue=LeadQueue([target()],set(),2)
        queue.finished(target(),error)
        # Only this lead waits; later ICON leads of the cycle are still prepared.
        self.assertIn(("icon",CYCLE,108),queue.retry_after)
        self.assertNotIn(("icon",CYCLE),queue.retry_after)
        # Missing upper-air inputs keep their usual meaning (the lead is not published yet).
        with tempfile.TemporaryDirectory() as work, \
                patch("public_charts.sources.collect",side_effect=NotReady("not yet")), \
                patch("public_charts.producer.prefetch_surface") as surface:
            error=prepare_lead(target(),work)["error"]
        surface.assert_not_called()
        self.assertNotIn("phase",error)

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

    def test_excluded_models_are_skipped_without_losing_their_place(self):
        queue=LeadQueue([target(hour=0),target("gfs",hour=0)],set(),2)
        self.assertEqual(queue.next(set(),exclude_models={"icon"})["model"],"gfs")
        self.assertIsNone(queue.next(set(),exclude_models={"icon"}))
        self.assertEqual(queue.next(set())["model"],"icon")

    def test_icon_preparations_take_at_most_half_of_the_prepare_workers(self):
        with tempfile.TemporaryDirectory() as directory:
            received=[]
            leads=[target(hour=hour) for hour in (0,3,6,9)]+[target("gfs",hour=0)]
            budget=WorkerMemoryBudget(1,memory_reader=lambda:64*1024**3,host_reader=lambda:None)
            execute_leads(LeadQueue(leads,set(),len(leads)),directory,1,
                          lambda item,staged:received.append((item["model"],item["hour"],staged["error"])),
                          renderer=every_product_renderer,prefetch=True,prefetcher=concurrent_icon_prepare,
                          prepare_workers=4,memory_budget=budget)
            self.assertEqual(sorted(received),sorted((item["model"],item["hour"],None) for item in leads))
            peaks=[int(name.rsplit("-",1)[1]) for name in os.listdir(directory) if name.startswith("peak-")]
            self.assertEqual(len(peaks),4)
            self.assertLessEqual(max(peaks),2)


if __name__=="__main__": unittest.main()
