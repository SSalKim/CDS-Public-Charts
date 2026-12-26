from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
from PIL import Image

from public_charts import apihub_ecmwf, ecmwf_stage as stage, isentropic, kma_gate, policy, producer
from public_charts.meteogram import collector, ecmwf_ingest
from public_charts.sources import Decoded, NotReady, Provider

CYCLE = "2026122412"


class IsentropicTest(unittest.TestCase):
    def setUp(self):
        self.latitude, self.longitude = np.arange(30, 41, 1.), np.arange(120, 131, 1.)
        self.levels = (1000, 900, 800, 700, 600, 500)
        shape = len(self.latitude), len(self.longitude)
        # theta falls linearly in ln p from 300 K at 500 hPa to 270 K at 1000 hPa; no wind.
        self.theta = {level: 300-30*np.log(level/500)/np.log(2) for level in self.levels}
        self.fields = {"t": {level: np.full(shape, theta*(level/1000)**isentropic.KAPPA) for level, theta in self.theta.items()},
                       "u": {level: np.zeros(shape) for level in self.levels},
                       "v": {level: np.zeros(shape) for level in self.levels}}
        self.surface = np.full(shape, 1e5)

    def on(self, theta):
        return isentropic.on_surface(self.latitude, self.longitude, self.fields, self.surface, theta)

    def test_pressure_and_pv_of_a_resting_column(self):
        result = self.on(285)
        pressure = 500*2**.5
        self.assertTrue(result["valid"].all())
        np.testing.assert_allclose(result["pressure"], pressure, rtol=1e-6)
        coriolis = 2*isentropic.OMEGA*np.sin(np.deg2rad(self.latitude))[:, None]
        expected = isentropic.GRAVITY*coriolis*30/np.log(2)/(pressure*100)*1e6
        np.testing.assert_allclose(result["pv"], np.broadcast_to(expected, result["pv"].shape), rtol=.01)

    def test_surface_below_ground_or_outside_the_levels_is_left_out(self):
        self.surface[0] = 6e4
        result = self.on(285)
        self.assertFalse(result["valid"][0].any())
        self.assertTrue(result["valid"][1:].all())
        self.assertFalse(self.on(260)["valid"].any())
        self.assertFalse(self.on(310)["valid"].any())

    def staged(self):
        flat = {"sp": self.surface, **{f"{name}{level}": value for name, levels in self.fields.items()
                                       for level, value in levels.items()}}
        return {key: Decoded(value.astype(np.float32), self.latitude, self.longitude, {}) for key, value in flat.items()}

    def test_a_cycle_without_an_ingest_reads_the_open_data(self):
        latitude, longitude = apihub_ecmwf.axes("asia")
        asked = []

        def fine(provider, cycle, hour, wanted):
            asked.append(set(wanted))
            return {key: Decoded(np.full((len(latitude), len(longitude)), 1e5 if key == "surface_pressure" else 280.),
                                 latitude[::-1], longitude, {}) for key in wanted}

        with tempfile.TemporaryDirectory() as root, mock.patch.object(Provider, "ecmwf_fine", fine), \
                mock.patch.object(policy, "ECMWF_OPEN_CYCLES", frozenset({CYCLE})), \
                mock.patch.object(stage, "public_get", side_effect=AssertionError("No stage")):
            with mock.patch.object(apihub_ecmwf, "age", return_value=apihub_ecmwf.FINE_AFTER / 2), \
                    self.assertRaises(NotReady):
                isentropic.staged_inputs(CYCLE, 48, root)
            self.assertEqual(asked, [])
            with mock.patch.object(apihub_ecmwf, "age", return_value=apihub_ecmwf.FINE_AFTER):
                isentropic.staged_inputs(CYCLE, 48, root)
                got = isentropic.staged_inputs(CYCLE, 48, root)     # kept in the workspace
        self.assertEqual(len(asked), 1)
        np.testing.assert_array_equal(got[0], latitude)
        self.assertEqual(sorted(got[2]["t"], reverse=True), list(isentropic.OPEN_LEVELS))
        self.assertEqual(float(got[3].mean()), 1e5)

    def test_staged_fields_come_back_the_same_and_a_missing_object_waits(self):
        blob = stage.pack(self.staged(), CYCLE, 48)
        with tempfile.TemporaryDirectory() as root, mock.patch.object(stage, "public_get") as public:
            public.return_value = lambda key: None
            with self.assertRaises(NotReady):
                isentropic.staged_inputs(CYCLE, 48, root)
            public.return_value = lambda key: blob if key == stage.lead_key("isen", CYCLE, 48) else None
            inputs = isentropic.staged_inputs(CYCLE, 48, root)
            public.return_value = lambda key: self.fail("The kept copy is read")
            isentropic.staged_inputs(CYCLE, 48, root)
        np.testing.assert_allclose(isentropic.on_surface(*inputs, 285)["pressure"], self.on(285)["pressure"], rtol=1e-4)

    def test_centres_on_the_surface(self):
        latitude, longitude = np.arange(28, 46.05, .1), np.arange(114, 139.05, .1)
        lon, lat = np.meshgrid(longitude, latitude)
        def bump(y, x):
            return 40*np.exp(-((lat-y)**2+((lon-x)*.8)**2)/2)
        field = {"latitude": latitude, "longitude": longitude, "valid": np.ones(lat.shape, bool)}
        pressure = 800+bump(38, 122)-bump(35, 131)
        for high, place in ((True, (38, 122)), (False, (35, 131))):
            found = isentropic.centers(field, pressure, 20, high)
            self.assertEqual(len(found), 1)
            self.assertAlmostEqual(latitude[found[0][1]], place[0], delta=.3)
            self.assertAlmostEqual(longitude[found[0][2]], place[1], delta=.3)


class CatalogTest(unittest.TestCase):
    def test_only_ecmwf_00_and_12_utc_korea_maps_from_the_cutover(self):
        self.assertEqual(policy.isentropic_products("ecmwf", CYCLE),
                         tuple(f"isen{theta}" for theta in (270, 275, 280, 285, 290, 295, 305, 320)))
        for model, cycle in (("ecmwf", "2026122312"), ("ecmwf", "2026122406"), ("gfs", CYCLE), ("ecmwf01", "2026122406")):
            self.assertEqual(policy.isentropic_products(model, cycle), ())
            self.assertFalse(any("isen" in key for key in policy.expected_keys(model, cycle, 48 if cycle != "2026122312" else 252)))
        for hour in (0, 252):
            keys = {key for key in policy.expected_keys("ecmwf", CYCLE, hour) if "isen" in key}
            self.assertEqual((len(keys), {key.split("/")[4] for key in keys}), (8, {"hkor"}))
        for product, domain in (("isen280", "asia"), ("isen350", "hkor")):
            with self.assertRaises(ValueError):
                policy.key("ecmwf", CYCLE, 48, product, domain)

    def test_every_month_has_eight_surfaces(self):
        for month in range(1, 13):
            self.assertEqual(len(policy.isentropic_products("ecmwf", f"2027{month:02}0100")), 8)

    def test_the_extension_leads_wait_for_kma_like_the_other_charts(self):
        row = {"model": "ecmwf", "cycle": CYCLE, "hour": 252, "product": "isen280", "domain": "hkor"}
        self.assertEqual(kma_gate.gate_key(row), ("ecmwf", CYCLE, 240, "gph500", "hkor"))
        self.assertIsNone(kma_gate.gate_key({**row, "hour": 48}))


class ProduceTest(unittest.TestCase):
    def produce(self, existing, charts, **options):
        published = []
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(producer, "produce_charts", side_effect=charts) as others, \
                mock.patch.object(isentropic, "staged_inputs", side_effect=options.pop("inputs", None), return_value=()), \
                mock.patch.object(isentropic, "on_surface", return_value={"latitude": np.arange(28, 46.05, .1)}), \
                mock.patch.object(isentropic, "draw", return_value=Image.effect_noise((64, 64), 60).convert("RGB")):
            result = producer.produce_lead("ecmwf", CYCLE, 48, root, existing,
                                           lambda product, domain, path, alias_of=None: published.append((product, domain, Path(path).exists())),
                                           **options)
        return result, published, others

    def setUp(self):
        self.every = policy.expected_keys("ecmwf", CYCLE, 48)
        self.isentropic = policy.isentropic_keys("ecmwf", CYCLE, 48)
        self.products = [(product, "hkor", True) for product in policy.isentropic_products("ecmwf", CYCLE)]

    def test_a_lead_lacking_only_isentropic_charts_draws_nothing_else(self):
        first = policy.key("ecmwf", CYCLE, 48, "isen270", "hkor")
        result, published, others = self.produce(self.every-self.isentropic | {first}, None)
        others.assert_not_called()
        self.assertTrue(result["complete"])
        self.assertEqual(published, self.products[1:])

    def test_they_follow_the_other_charts_and_leave_their_waiting_alone(self):
        waiting = {"complete": False, "pending": "Rain is not ready", "pending_reason": None}
        for answer in ({"complete": True, "plot_seconds": 1.}, waiting):
            result, published, others = self.produce(set(), lambda *a, **k: dict(answer))
            others.assert_called_once()
            self.assertEqual(published, self.products)
            self.assertEqual((result["complete"], result.get("pending")), (answer["complete"], answer.get("pending")))
        result, published, _ = self.produce(set(), lambda *a, **k: dict(waiting), with_surface=False)
        self.assertEqual(published, [])

    def test_missing_inputs_leave_the_lead_pending(self):
        result, published, _ = self.produce(set(), lambda *a, **k: {"complete": True}, inputs=NotReady("not staged"))
        self.assertEqual((result["complete"], result["pending_reason"], published), (False, "isentropic_inputs", []))


class IngestTest(unittest.TestCase):
    """The ingest adds the inputs to each lead and fetches again the files whose inputs are missing."""
    def run_ingest(self, record=None, failing=()):
        calls = []

        class Files:
            def get(self, cycle, lead, grid="asia"):
                calls.append(lead)
                if lead in failing:
                    raise ValueError("broken")
                handle = tempfile.NamedTemporaryFile(delete=False)
                handle.write(b"GRIB")
                handle.close()
                return handle.name

        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        storage, tick = collector.LocalStorage(out.name), [0.]
        if record is not None:
            storage.put(stage.done_key(CYCLE), json.dumps(record).encode(), cache_control="x", content_type="application/json")
        now = datetime(2026, 12, 24, 9, tzinfo=timezone.utc)
        job = ecmwf_ingest.Ingest(storage, Files(), now=lambda: now, sleep=lambda s: tick.__setitem__(0, tick[0]+s),
                                  clock=lambda: tick[0], emit=lambda event: None)
        field = {"sp": Decoded(np.ones((2, 2), np.float32), np.arange(2.), np.arange(2.), {})}
        def lead_only(job, path, cycle, lead):
            return None
        with mock.patch.object(ecmwf_ingest.mg, "leads", lambda model, cycle: [0, 1, 3]), \
                mock.patch.object(ecmwf_ingest.ecmwf_kma, "decode", return_value={}), \
                mock.patch.object(stage, "crop", return_value=field), \
                mock.patch.object(ecmwf_ingest.Ingest, "stage_chart", lead_only), \
                mock.patch.object(isentropic, "stage_fields", return_value=field):
            job.run(deadline=600, order=[CYCLE])
        return calls, json.loads(storage.get(stage.done_key(CYCLE))), storage

    def test_the_ingest_runner_has_no_scipy(self):
        # ecmwf_ingest.yml installs only numpy, requests, eccodes and h5py.
        code = ("import sys; sys.modules.update(scipy=None, cartopy=None, matplotlib=None, PIL=None); "
                "from public_charts import isentropic, ecmwf_stage; isentropic.stage_fields; "
                "assert len(ecmwf_stage.isentropic_leads('2026122412')) == 53")
        subprocess.run([sys.executable, "-c", code], check=True, cwd=Path(__file__).resolve().parents[1])

    def test_a_new_cycle_stages_them_from_the_same_download(self):
        calls, state, storage = self.run_ingest()
        self.assertEqual((calls, state["isen"], state["complete"]), ([0, 3, 1], [0, 3], True))
        self.assertIsNotNone(storage.get(stage.lead_key("isen", CYCLE, 3)))

    def test_a_finished_cycle_without_them_is_fetched_again(self):
        old = {"cycle": CYCLE, "leads": [0, 1, 3], "failed": [], "complete": True, "nhem": [], "nhem_failed": []}
        calls, state, _ = self.run_ingest(old)
        self.assertEqual((calls, state["isen"], state["complete"]), ([0, 3], [0, 3], True))
        calls, state, _ = self.run_ingest(old, failing=(3,))
        self.assertEqual((calls.count(3), state["isen"], state["isen_failed"], state["complete"]),
                         (ecmwf_ingest.LEAD_ATTEMPTS, [0], [3], True))


if __name__ == "__main__":
    unittest.main()
