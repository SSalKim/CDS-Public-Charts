"""Our own 0.1 deg ECMWF Korea charts for KMA's leads (policy.korea_only)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import numpy as np
from PIL import Image

from public_charts import apihub_ecmwf, ecmwf_stage, monitor, policy, producer
from public_charts.parallel import LeadQueue
from public_charts.publish_order import PublishOrder
from public_charts.sources import NotReady

BEFORE, CYCLE = "2026122200", "2026122212"


def target(hour, model="ecmwf", cycle=CYCLE):
    return {"model": model, "cycle": cycle, "hour": hour}


class CatalogTests(unittest.TestCase):
    def test_only_the_00_and_12_utc_cycles_from_the_cutover_gain_the_kma_leads(self):
        self.assertEqual(policy.hours("ecmwf", BEFORE), policy.ECMWF_EXTENSION_HOURS)
        hours = policy.hours("ecmwf", CYCLE)
        self.assertEqual((len(hours), hours[0], hours[42], hours[43], hours[-1]), (53, 0, 240, 252, 360))
        self.assertEqual(policy.hours("ecmwf", "2026122218")[-1], 144)
        with mock.patch.object(policy, "ECMWF_KOREA_CUTOVER", None):
            self.assertEqual(policy.hours("ecmwf", CYCLE), policy.ECMWF_EXTENSION_HOURS)

    def test_kma_leads_have_korea_charts_only_and_are_public_at_once(self):
        keys = policy.expected_keys("ecmwf", CYCLE, 48)
        self.assertEqual({key.split("/")[4] for key in keys}, {"hkor"})
        self.assertEqual({key.replace("/252/", "/048/") for key in policy.expected_keys("ecmwf", CYCLE, 252)
                          if key.endswith("/hkor")}, set(keys))
        self.assertTrue(any(key.endswith("/asia") for key in policy.expected_keys("ecmwf", "2026122218", 48)))
        self.assertIsNone(policy.kma_gate_hour("ecmwf", CYCLE, 240))
        self.assertEqual(policy.kma_gate_hour("ecmwf", CYCLE, 252), 240)

    def test_every_lead_has_its_steps_staged(self):
        self.assertTrue(set(policy.ECMWF_KOREA_HOURS) <= ecmwf_stage.CHART_LEADS)


class SourceTests(unittest.TestCase):
    def test_a_lead_follows_the_ingest_list_and_never_asks_apihub(self):
        # Before the open data's 0.1 deg files are out, whatever the date on which the test runs.
        with mock.patch.object(monitor, "probe_sources", side_effect=AssertionError("No direct probe")), \
                mock.patch.object(apihub_ecmwf, "age", return_value=apihub_ecmwf.FINE_AFTER / 2):
            for announced, available in ((True, True), (False, False), (None, False)):
                with mock.patch.object(monitor, "_announced", return_value=announced):
                    self.assertEqual(monitor.probe_source(target(48))["available"], available)

    def test_the_240_h_korea_charts_do_not_wait_for_the_hemisphere_file(self):
        now = datetime.now(timezone.utc)
        body = ecmwf_stage.state_body(CYCLE, {240, 252}, (), False, now, now, nhem=set())
        reader = ecmwf_stage.StageReader(lambda key: body, clock=now.timestamp)
        self.assertTrue(reader.announced(CYCLE, 240))
        self.assertFalse(reader.announced(CYCLE, 252))

    def test_probing_turns_fast_when_the_ingest_usually_starts(self):
        at = policy.parse_cycle(CYCLE) + timedelta(hours=5, minutes=40)
        with mock.patch.object(apihub_ecmwf, "use", return_value=True):
            self.assertEqual(policy.source_probe_wait("ecmwf", CYCLE, at, 0), 0)
            self.assertEqual(policy.source_probe_wait("ecmwf", CYCLE, at, 252), policy.SLOW_PROBE_SECONDS)

    def test_a_marked_workspace_never_downloads(self):
        with tempfile.TemporaryDirectory() as folder:
            apihub_ecmwf.stage_only(folder)
            files = apihub_ecmwf.Files(SimpleNamespace(root=Path(folder)/"grib-cache", deadline=None))
            with mock.patch.object(files, "_staged", return_value=None), \
                    mock.patch.object(files, "_download", side_effect=AssertionError("No download")), \
                    self.assertRaises(NotReady):
                files.fields("asia", CYCLE, 48)


class OrderTests(unittest.TestCase):
    def test_they_come_after_every_other_chart_and_stay_off_the_helper(self):
        queue = LeadQueue([target(48), target(252), target(240, "gfs")], set(), 10)
        self.assertEqual({(item["model"], item["hour"]) for item in queue.helper_candidates()},
                         {("ecmwf", 252), ("gfs", 240)})
        order = [queue.next(set()) for _ in range(3)]
        self.assertEqual((order[-1]["model"], order[-1]["hour"]), ("ecmwf", 48))
        queue = LeadQueue([target(48)], set(), 10)
        self.assertIsNone(queue.next(set(), remote=True))
        self.assertEqual(queue.next(set())["hour"], 48)

    def test_they_never_hold_back_the_252_h_charts(self):
        def row(hour):
            return {"model": "ecmwf", "cycle": CYCLE, "hour": hour, "product": "gph500", "domain": "hkor"}
        late = {policy.row_key(row(hour)): row(hour) for hour in (51, 252, 264)}
        unfinished = {("ecmwf", CYCLE): {hour: policy.expected_keys("ecmwf", CYCLE, hour) for hour in (48,)}}
        held = PublishOrder().held(late, set(late), unfinished)
        self.assertEqual(held, {policy.row_key(row(51))})


class RenderTests(unittest.TestCase):
    def test_a_lead_draws_korea_from_the_asia_file_alone(self):
        axis = lambda start: start + .1 * np.arange(4)
        base = {"latitude": axis(35.), "longitude": axis(127.), "pressure_msl": np.full((4, 4), 101000.),
                "precipitation": np.ones((4, 4))}
        entries, grids = [], []
        def collect(*args, grid=None, **kwargs):
            grids.append(grid)
            return base, {}, {}
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(producer, "korea_grid", return_value="asia"), \
                mock.patch.object(producer, "collect", side_effect=collect), \
                mock.patch.object(producer, "prepare_diagnostic", return_value=(base, base["pressure_msl"])), \
                mock.patch.object(producer, "interpolate", side_effect=lambda value, *axes: value), \
                mock.patch("public_charts.moisture.product_arrays", side_effect=lambda model, cycle, arrays, hour=None: arrays), \
                mock.patch.object(producer, "render", side_effect=lambda *args, **kwargs: Image.fromarray(
                    np.tile(np.array([0, 255], dtype=np.uint8), (16, 8))).convert("RGB")):
            result = producer.produce_lead("ecmwf", CYCLE, 48, folder, set(),
                lambda product, domain, path, alias_of=None: entries.append((product, domain)))
            self.assertTrue((Path(folder)/"grib-cache"/apihub_ecmwf.DIRECTORY/apihub_ecmwf.STAGE_ONLY).exists())
        self.assertTrue(result["complete"])
        self.assertEqual({domain for _, domain in entries}, {"hkor"})
        self.assertEqual(set(grids), {"asia"})

    def test_a_cycle_without_apihub_waits(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(producer, "korea_grid", return_value=None), \
                self.assertRaises(NotReady):
            producer.produce_lead("ecmwf", CYCLE, 48, folder, set(), None)


if __name__ == "__main__":
    unittest.main()
