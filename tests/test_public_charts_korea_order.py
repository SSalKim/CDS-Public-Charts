"""ECMWF 00/12 UTC Korea maps: APIHUB 0.1 deg, then open data 0.1 deg, then 0.25 deg (user 12-23)."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

import numpy as np
from PIL import Image
import requests

from public_charts import apihub_ecmwf as apihub, grib_stage, monitor, policy, producer, sources
from public_charts.extended_sources import ExtraFields
from public_charts.parallel import LeadQueue

CYCLE = "2026122212"
WANTED = {"pressure_msl", "precipitation"}


def decoded(value, axes, hour=252):
    lat, lon = axes
    return sources.Decoded(np.full((len(lat), len(lon)), value, np.float32), lat, lon,
                           {"startStep": 0, "endStep": hour, "stepType": "accum"})


def fine(value=2.):
    """The open data cut to Korea, as Provider.ecmwf_fine returns it (north to south is already ascending)."""
    return lambda provider, cycle, hour, wanted: {key: decoded(value, apihub.axes("asia"), hour) for key in wanted}


class Workspace(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patcher in (mock.patch.dict(os.environ, {"ECMWF_APIHUB": "on", "KMA_APIHUB_AUTH_KEY": "TEST"}),
                        mock.patch.object(apihub, "age", side_effect=lambda cycle, now=None: self.age),
                        redirect_stdout(io.StringIO())):
            patcher.__enter__()
            self.addCleanup(patcher.__exit__, None, None, None)
        self.root = Path(folder.name)
        self.client = SimpleNamespace(root=self.root / "grib-cache", deadline=None, session=None, hits=0, context={},
                                      records=[], requests=0, bytes=0)
        self.age = timedelta(hours=7)

    def fetch(self, file, *, hour=252, grid="asia", open_data=fine()):
        """(fields or error, times the APIHUB file was asked for, times the open data was)."""
        def fields(files, grid, cycle, hour, *, ext=False):
            if isinstance(file, Exception):
                raise file
            return {key: decoded(1., apihub.axes(grid), hour) for key in WANTED}
        with mock.patch.object(apihub.Files, "fields", autospec=True, side_effect=fields) as asked, \
                mock.patch.object(sources.Provider, "ecmwf_fine", autospec=True, side_effect=open_data) as opened:
            try:
                result = apihub.fetch(self.client, CYCLE, hour, WANTED, grid)
            except Exception as error:
                result = error
        return result, asked.call_count, opened.call_count


class OrderTests(Workspace):
    def test_apihub_comes_first_at_any_age(self):
        for hours in (7, 10, 12):
            self.age = timedelta(hours=hours)
            result, _, opened = self.fetch(None)
            self.assertEqual((float(result["pressure_msl"].values[0, 0]), opened), (1., 0))

    def test_a_missing_file_waits_for_the_open_data_and_then_takes_it(self):
        missing = sources.NotReady("not published yet")
        self.assertEqual(self.fetch(missing), (missing, 1, 0))
        self.age = timedelta(hours=9, minutes=29)
        self.assertEqual(self.fetch(missing), (missing, 1, 0), "Nothing is asked for before it is out")
        self.age = timedelta(hours=9, minutes=40)
        result, asked, opened = self.fetch(missing)
        self.assertEqual((float(result["pressure_msl"].values[0, 0]), asked, opened), (2., 1, 1))
        self.assertAlmostEqual(float(np.diff(result["pressure_msl"].latitude)[0]), .1)
        self.assertEqual(self.fetch(missing)[1:], (0, 1), "The lead's later fields do not ask APIHUB again")
        self.assertEqual(self.fetch(missing, hour=264)[1:], (1, 1), "Another step still may be there")
        self.assertTrue(apihub.use("ecmwf", CYCLE, self.client.root), "The Asia map keeps APIHUB's base")

    def test_a_broken_file_is_not_downloaded_again_for_the_lead(self):
        result, asked, _ = self.fetch(ValueError("bad GRIB"))
        self.assertIsInstance(result, sources.NotReady)
        self.assertEqual((asked, self.fetch(ValueError("bad GRIB"))[1]), (1, 0))
        self.assertTrue(apihub.use("ecmwf", CYCLE, self.client.root))

    def test_only_without_both_the_korea_map_goes_to_0_25(self):
        missing, late = sources.NotReady("no file"), mock.Mock(side_effect=sources.NotReady("not out"))
        self.age = timedelta(hours=10)
        self.assertIsInstance(self.fetch(missing, open_data=late)[0], sources.NotReady)
        self.assertEqual(sources.korea_grid("ecmwf", CYCLE, self.root), "asia")
        self.age = timedelta(hours=11)
        self.assertIsInstance(self.fetch(missing, open_data=late)[0], sources.NotReady)
        self.assertIsNone(sources.korea_grid("ecmwf", CYCLE, self.root))
        self.assertEqual(apihub.korea_tag("ecmwf", CYCLE, self.client.root), "ecmwf")

    def test_leads_kma_draws_too_never_go_to_0_25(self):
        apihub.stage_only(self.root)
        self.age = timedelta(hours=20)
        late = mock.Mock(side_effect=sources.NotReady("not out"))
        self.assertIsInstance(self.fetch(sources.NotReady("not staged"), hour=48, open_data=late)[0], sources.NotReady)
        self.assertEqual(sources.korea_grid("ecmwf", CYCLE, self.root), "asia")
        self.assertEqual(float(self.fetch(sources.NotReady("not staged"), hour=48)[0]["precipitation"].values[0, 0]), 2.)

    def test_the_asia_base_falls_back_to_0_25_as_before_and_leaves_korea_at_0_1(self):
        self.age = timedelta(hours=9, minutes=5)
        self.fetch(sources.SourceDeferred("apihub_ConnectTimeout"), grid="nhem")
        self.assertFalse(apihub.use("ecmwf", CYCLE, self.client.root))
        self.assertEqual(sources.korea_grid("ecmwf", CYCLE, self.root), "asia")
        extra = ExtraFields(self.root, "ecmwf", CYCLE)
        self.assertEqual(extra.tag, apihub.TAG, "The Korea diagnostics stay with the 0.1 deg checkpoints")

    def test_a_dead_apihub_is_waited_for_once(self):
        calls = []

        class Session:
            def get(self, *args, **kwargs):
                calls.append(1)
                raise requests.ConnectTimeout()
        self.client.session = Session()
        self.age = timedelta(hours=9, minutes=40)
        with mock.patch.object(apihub.time, "sleep"), mock.patch.object(apihub.Files, "_staged", return_value=None):
            for hour in (252, 264):
                with self.assertRaises(sources.SourceDeferred):
                    apihub.Files(self.client).fields("asia", CYCLE, hour)
        self.assertEqual(len(calls), apihub.ATTEMPTS)


class AsiaFirstTests(Workspace):
    def draw(self, hour, korea_error):
        axis = lambda start: start + .1 * np.arange(4)
        base = {"latitude": axis(35.), "longitude": axis(127.), "pressure_msl": np.full((4, 4), 101000.),
                "precipitation": np.ones((4, 4))}
        entries = []

        def collect(*args, grid=None, **kwargs):
            if grid == "asia" and korea_error:
                raise sources.NotReady("0.1 deg not out")
            return base, {}, {}
        with mock.patch.object(producer, "collect", side_effect=collect), \
                mock.patch.object(producer, "prepare_diagnostic", return_value=(base, base["pressure_msl"])), \
                mock.patch.object(producer, "interpolate", side_effect=lambda value, *axes: value), \
                mock.patch("public_charts.moisture.product_arrays", side_effect=lambda model, cycle, arrays, hour=None: arrays), \
                mock.patch.object(producer, "render", side_effect=lambda *args, **kwargs: Image.fromarray(
                    np.tile(np.array([0, 255], dtype=np.uint8), (16, 8))).convert("RGB")):
            result = producer.produce_lead("ecmwf", CYCLE, hour, self.root, set(),
                                           lambda product, domain, path, alias_of=None: entries.append((product, domain)))
        return result, entries

    def test_the_asia_maps_do_not_wait_for_korea(self):
        expected = {tuple(key.split("/")[-2:]) for key in policy.expected_keys("ecmwf", CYCLE, 252)}
        result, entries = self.draw(252, True)
        self.assertFalse(result["complete"])
        self.assertIn("0.1 deg not out", result["pending"])
        self.assertEqual(set(entries), {item for item in expected if item[1] == "asia"})
        result, entries = self.draw(252, False)
        self.assertTrue(result["complete"])
        self.assertEqual(set(entries), expected)


class DiscoveryTests(Workspace):
    def probe(self, hour, announced=None):
        target = {"model": "ecmwf", "cycle": CYCLE, "hour": hour}
        with mock.patch.object(monitor, "_announced", return_value=announced), \
                mock.patch.object(monitor, "probe_sources", return_value=[]) as asked:
            return monitor.probe_source(target)["available"], asked.call_count

    def test_korea_only_leads_look_for_the_open_data_once_it_is_out(self):
        self.assertEqual(self.probe(48), (False, 0))
        self.assertEqual(self.probe(48, announced=True), (True, 0))
        self.age = timedelta(hours=9, minutes=40)
        self.assertEqual(self.probe(48, announced=True), (True, 0))
        for silent in (None, False):
            self.assertEqual(self.probe(48, announced=silent)[1], 1)
        urls = [url for url, _ in monitor.probe_sources({"model": "ecmwf", "cycle": CYCLE, "hour": 48})]
        self.assertTrue(all("/12z/ifs/0p1/" in url and "-48h-" in url for url in urls))

    def test_the_helper_without_the_apihub_key_gets_no_lead_of_these_cycles(self):
        target = {"model": "ecmwf", "cycle": CYCLE, "hour": 252}
        self.assertIsNone(LeadQueue([target], set(), 10).next(set(), remote=True))
        self.assertEqual(LeadQueue([target], set(), 10).next(set()), target)
        evening = {"model": "ecmwf", "cycle": "2026122218", "hour": 48}
        self.assertEqual(LeadQueue([evening], set(), 10).next(set(), remote=True), evening)

    def test_the_guidance_stage_keeps_only_the_cycles_it_reads(self):
        path = "/20261222/{}z/ifs/0p1/oper/x-48h-oper-fc-sfc.grib2"
        self.assertEqual([grib_stage.model_of(path.format(hour)) for hour in ("00", "06", "12", "18")],
                         [None, "ecmwf", None, "ecmwf"])


if __name__ == "__main__":
    unittest.main()
