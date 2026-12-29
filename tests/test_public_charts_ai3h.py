"""3-hourly AIFS and AIGFS charts: off before the cutover, exact sums, one result for every map."""
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from public_charts import ai3h, extended_sources, grib_stage, monitor, policy, sources
from public_charts.extended_sources import ExtraFields
from public_charts.sources import Decoded, Provider

START = "2027010100"
BEFORE = "2026123118"
NAMES = ["msl", "2t", "2d", "10u", "10v", "gh500", "t850", "t700", "u700", "v700", "q700", "t925", "w700"]
PLAIN = {"msl": 101300., "2t": 280., "2d": 275., "gh500": 5500., "t850": 270., "t700": 262., "u700": 10.,
         "q700": .002, "t925": 275.}
RAIN = ["msl", "2t", "10u", "10v", "gh500", "t850", "t925", "w700", "u700", "v700", "r700"]
SHAPE = (ai3h.ROWS, ai3h.COLUMNS)


def known():
    n = len(NAMES)
    return {"names": NAMES, "index": {name: i for i, name in enumerate(NAMES)},
            "mean": np.array([PLAIN.get(name, 0.) for name in NAMES], np.float32), "spread": np.ones(n, np.float32),
            "scale": np.full(n, .5, np.float32), "rain_names": RAIN, "rain_mean": np.zeros(len(RAIN)),
            "rain_spread": np.ones(len(RAIN)), "land": np.zeros(SHAPE), "height": np.zeros(SHAPE), "family": 0.}


class Network:
    """The first 3 h get 1/(1+e^-1) of the rain and every field a correction of one scale."""
    def __init__(self):
        self.runs = 0

    def run(self, _, inputs):
        self.runs += 1
        assert inputs["x"].shape == (1, 3*len(NAMES)+42+3, *SHAPE), inputs["x"].shape
        assert np.isfinite(inputs["x"]).all()
        return [np.ones((1, len(NAMES)+1, *SHAPE), np.float32)]


class Source(Provider):
    """A model whose field values are its hour and whose rain is a run total (or its own 6 h window)."""
    def __init__(self, model, root, *, run_total=True, interpolate=True):
        super().__init__(model, SimpleNamespace(root=Path(root), context={}), interpolate=interpolate)
        self.run_total, self.asked = run_total, []

    def published(self, cycle, hour, wanted):
        assert hour % 6 == 0, hour
        self.asked.append((hour, frozenset(wanted)))
        result = {}
        for key in wanted:
            if key in ai3h.ACCUMULATED:
                base = np.linspace(0, 3, SHAPE[1])[None]*np.ones(SHAPE)
                values = base*hour**1.5 if self.run_total else base*(hour**1.5-(hour-6)**1.5)
                meta = {"startStep": 0 if self.run_total else hour-6, "endStep": hour, "gridType": "regular_ll"}
            else:
                name = next(name for name in NAMES+["sp"] if name == "sp" or ai3h.chart_name(name) == key)
                values, meta = np.full(SHAPE, PLAIN.get(name, 0.)+hour), {"startStep": hour, "endStep": hour}
                if name.startswith("gh"):
                    values = values*ai3h.GRAVITY
            result[key] = Decoded(values.astype(np.float32), ai3h.LATITUDE, ai3h.LONGITUDE, meta)
        return result


class ThreeHourly(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.network = folder.name, Network()
        for patcher in (patch.object(policy, "AI_3H_CUTOVER", START), patch.object(ai3h, "constants", known),
                        patch.object(ai3h, "network", lambda: self.network), patch.dict(ai3h._loaded, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_leads_and_windows_change_at_the_cutover_only(self):
        for model in ai3h.MODELS:
            self.assertEqual(policy.hours(model, BEFORE)[:4], (0, 6, 12, 18))
            self.assertEqual(policy.hours(model, START), policy.hours("gfs", START))
            self.assertEqual(sources.forecast_hours(model, START), policy.hours(model, START))
            self.assertEqual(sources.forecast_hours(model)[:3], (0, 6, 12))
            self.assertEqual([sources.accumulation_hours(model, hour, START) for hour in (3, 6, 84, 90, 108)], [3, 3, 3, 6, 12])
            self.assertEqual(sources.accumulation_hours(model, 6, BEFORE), 6)
            self.assertEqual(sources.native_steps(model, 96), [*range(0, 97, 6)], "totals use the published steps")
        self.assertFalse(policy.ai_3h("ecmwf", START))
        self.assertFalse(policy.ai_3h("aifs", None))

    def test_both_halves_are_the_published_rain(self):
        for run_total in (True, False):
            provider = Source("aifs", self.root+("/a" if run_total else "/b"), run_total=run_total)
            for key in ("precipitation", "snowfall_water_equivalent"):
                for end in (6, 48, 84):
                    parts = [provider.fetch(START, hour, {key})[key] for hour in (end-3, end)]
                    self.assertEqual([(p.metadata["startStep"], p.metadata["endStep"]) for p in parts],
                                     [(end-6, end-3), (end-3, end)])
                    exact = np.linspace(0, 3, SHAPE[1])*(end**1.5-(end-6)**1.5)
                    np.testing.assert_allclose((parts[0].values+parts[1].values)[100], exact, rtol=1e-4, atol=2e-3)
                    np.testing.assert_allclose(parts[0].values[100], exact*.731, rtol=1e-3, atol=2e-3)

    def test_rain_after_84_h_is_never_taken_from_an_interpolated_amount(self):
        provider = Source("aifs", self.root)
        for hour, interval in ((3, 3), (84, 3), (90, 6), (108, 12)):
            rain, _, _ = sources.collect_rainfall(provider, START, hour, interval)
            start = hour-interval
            if hour > 84:
                np.testing.assert_allclose(rain[0, -1], 3*(hour**1.5-start**1.5), rtol=1e-3)
            self.assertGreater(rain[0, -1], 0)

    def test_a_run_total_at_a_late_lead_interpolates_its_own_step_only(self):
        extra = ExtraFields(self.root, "aifs", START)
        provider = Source("aifs", self.root)
        extra.provider = provider
        asked = []
        plain = Source("aifs", self.root, interpolate=False)
        plain.fetch = lambda cycle, hour, wanted: asked.append(hour) or plain.published(cycle, hour, wanted)
        with patch.object(extended_sources, "Provider", lambda *a, **k: plain):
            totals = {hour: extra.total_rain(hour) for hour in (81, 84, 240, 78)}
        self.assertEqual(self.network.runs, 1)
        self.assertEqual({hour for hour, _ in provider.asked}, {72, 78, 84, 90})
        row = totals[84].values[10]
        exact = np.linspace(0, 3, SHAPE[1])[(ai3h.LONGITUDE >= 115) & (ai3h.LONGITUDE <= 138)]
        np.testing.assert_allclose(row, exact*84**1.5, rtol=1e-4)
        np.testing.assert_allclose(totals[240].values[10], exact*240**1.5, rtol=1e-4)
        np.testing.assert_allclose(totals[81].values[10], exact*(78**1.5+.731*(84**1.5-78**1.5)), rtol=1e-3)
        self.assertTrue((totals[78].values <= totals[81].values).all() and (totals[81].values <= totals[84].values).all())

    def test_the_leads_of_one_machine_share_each_window(self):
        shared = Path(self.root)/"shared"
        with patch.dict("os.environ", {ai3h.SHARED_ENV: str(shared)}), patch.object(grib_stage, "RECORDER", None):
            late, middle, same = (Source("aifs", self.root+f"/{name}") for name in ("late", "middle", "same"))
            first = late.fetch(START, 27, {"temperature_2m"})["temperature_2m"].values
            self.assertEqual(self.network.runs, 1)
            same.fetch(START, 27, {"temperature_2m"})       # from this process's memory
            ai3h._loaded.pop("result")
            second = middle.fetch(START, 27, {"temperature_2m"})["temperature_2m"].values   # from the directory
            self.assertEqual({hour for hour, _ in middle.asked}, {24, 30}, "only the two hours it is drawn from")
            self.assertEqual(self.network.runs, 1)
            np.testing.assert_array_equal(first, second)
            for name in ("late", "middle", "same"):          # each lead still hands its own part over
                self.assertIsNotNone(ai3h.hand_over(Path(self.root)/name, "aifs", START, 27), name)
            for cycle in ("2020010100", "2020010106"):
                (shared/f"aifs_{cycle}_000_v1.npz").write_bytes(b"old")
            middle.fetch(START, 33, {"temperature_2m"})
            self.assertEqual([hour for hour, wanted in middle.asked if len(wanted) > 3], [42], "one new source file for the next window")
            self.assertEqual(sorted({path.name.split("_")[1] for path in shared.glob("*.npz")}), ["2020010106", START])

    def test_a_lead_waits_for_the_process_that_computes_its_window(self):
        if sys.platform != "linux":
            self.skipTest("the lock between processes is fcntl's")
        import fcntl
        shared = Path(self.root)/"shared"
        shared.mkdir()
        provider = Source("aifs", self.root+"/lead")
        provider.client.deadline = time.monotonic()+.3
        with patch.dict("os.environ", {ai3h.SHARED_ENV: str(shared)}):
            with (shared/f"aifs_{START}_024_v{ai3h.VERSION}.lock").open("a+b") as other:
                fcntl.flock(other, fcntl.LOCK_EX)
                with self.assertRaises(sources.SourceDeferred):
                    provider.fetch(START, 27, {"temperature_2m"})
            self.assertEqual(self.network.runs, 0)
            provider.client.deadline = None
            provider.fetch(START, 27, {"temperature_2m"})
            self.assertEqual(self.network.runs, 1)

    def test_halves_add_up_to_the_published_snow_water_and_keep_their_own_depth(self):
        rng = np.random.default_rng(3)
        shape = (20, 30)
        rain = {81: rng.gamma(.5, 3, shape), 84: rng.gamma(.5, 3, shape)}
        rain[81][:3] = rain[84][:3] = 0
        water, depth = "snowfall_water_equivalent", "snowfall_depth_diagnostic"
        step = (rain[81]+rain[84])*rng.random(shape)
        whole = {water: step, depth: step*1.4, "total_"+water: step+5, "total_"+depth: step*1.4+7}

        def half(extra, end, cadence):
            self.assertEqual(cadence, 3)
            frozen = rain[end]*rng.random(shape)
            return {water: frozen, depth: frozen*.9, "phase_rain": rain[end], "phase_snow": frozen, "phase_error": 0.,
                    "snowfall_diagnostic": 0., "interval_rain": rain[end], "temperature_2m": np.full(shape, 271.),
                    "relative_humidity_2m": np.full(shape, 90.), "temperature_850_c": np.full(shape, -9.)}
        halves = {hour: half(None, hour, 3) for hour in (81, 84)}
        extra = SimpleNamespace(cycle=START, model="aifs", halves=True, check_budget=lambda: None,
                                checkpoints=Path(self.root)/"checkpoints")
        extra.published = lambda: SimpleNamespace(halves=False)
        kept = {}
        extra.checkpoint = kept.get
        extra.save_checkpoint = kept.__setitem__
        extra.checkpoint_lock = lambda commit: nullcontext()
        own = {hour: extended_sources.window_snow_depth(START, halves[hour], None, True)[depth] for hour in halves}
        name = extended_sources.snow_checkpoint_name(extra, "depth/078.npz")
        kept[name] = {"total_"+depth: np.full(shape, 7.)}   # an earlier lead's
        with patch.object(extended_sources, "accumulated_snow", lambda *a: (whole, [], False)), \
                patch.object(extended_sources, "cached_snow_step", lambda _, end, cadence: halves[end]):
            first, second = (extended_sources.half_step_snow(extra, hour, True)[0] for hour in (81, 84))
        np.testing.assert_allclose(first[water]+second[water], whole[water], atol=1e-9)
        np.testing.assert_allclose(second["total_"+water], whole["total_"+water])
        np.testing.assert_allclose(first["total_"+water]+second[water], second["total_"+water])
        self.assertGreaterEqual(min(first[water].min(), second[water].min()), 0)
        self.assertGreater(own[81].max(), 1)
        np.testing.assert_allclose(first[depth], own[81])
        np.testing.assert_allclose(second[depth], own[84])
        np.testing.assert_allclose(first["total_"+depth], 7+own[81], rtol=1e-6)
        np.testing.assert_allclose(second["total_"+depth], 7+own[81]+own[84], rtol=1e-6)
        for part, hour in ((first, 81), (second, 84)):
            self.assertLessEqual((part[water]-rain[hour]).max(), 1e-9)

    def test_late_leads_take_different_windows(self):
        """The window another lead has in hand comes last, and is then read, not made again."""
        folder, asked, busy = Path(self.root)/"checkpoints", [], [0, 6]
        extra = SimpleNamespace(cycle=START, model="aifs", check_budget=lambda: None, checkpoints=folder)

        @contextmanager
        def claim(path):
            start = int(path.stem)
            yield start not in busy
            if start == 12 and busy:
                busy.clear()        # the other lead is ready
        with patch.object(ai3h, "claim", claim), \
                patch.object(extended_sources, "cached_snow_step", lambda _, end, cadence: asked.append((end, cadence))):
            extended_sources.share_half_steps(extra, [3, 6, 9, 12, 15, 18, 21])
            self.assertEqual(asked, [(end, 3) for end in (15, 18, 21, 3, 6, 9, 12)])
            asked.clear()
            extra.model = "aigfs"
            extended_sources.share_half_steps(extra, [3, 6])
            self.assertEqual(asked, [], "AIGFS keeps its order")

    def test_the_network_waits_for_the_machine_s_other_run(self):
        if sys.platform != "linux":
            self.skipTest("the lock between processes is fcntl's")
        import threading
        shared, done = Path(self.root)/"shared", []
        shared.mkdir()
        x = np.zeros((1, 3*len(NAMES)+42+3, *SHAPE), np.float32)
        with patch.dict("os.environ", {ai3h.SHARED_ENV: str(shared)}):
            with ai3h.claim(shared/"network.lock") as mine:
                self.assertTrue(mine)
                waiting = threading.Thread(target=lambda: done.append(ai3h.run(x)))
                waiting.start()
                time.sleep(.3)
                self.assertEqual((done, self.network.runs), ([], 0))
            waiting.join(10)
        self.assertEqual((len(done), self.network.runs), (1, 1))

    def test_a_claim_is_for_one_process_and_ends_with_it(self):
        if sys.platform != "linux":
            self.skipTest("the lock between processes is fcntl's")
        path = Path(self.root)/"new"/"000.claim"
        with ai3h.claim(path) as mine, ai3h.claim(path) as other:
            self.assertEqual((mine, other), (True, False))
        with self.assertRaises(ValueError), ai3h.claim(path):
            raise ValueError
        with ai3h.claim(path) as again:
            self.assertTrue(again)

    def test_middle_hour_is_the_line_plus_the_correction_and_published_hours_stay(self):
        provider = Source("aigfs", self.root)
        got = provider.fetch(START, 9, {"temperature_850", "geopotential_500", "pressure_msl"})
        inside, edge = (150, 300), (0, 0)
        self.assertAlmostEqual(float(got["temperature_850"].values[inside]), 279.5, places=3)
        self.assertAlmostEqual(float(got["temperature_850"].values[edge]), 279., places=3)
        self.assertAlmostEqual(float(got["geopotential_500"].values[inside])/ai3h.GRAVITY, 5509.5, places=2)
        self.assertEqual(got["pressure_msl"].metadata["endStep"], 9)
        same = provider.fetch(START, 12, {"temperature_850"})["temperature_850"]
        self.assertEqual(float(same.values[inside]), 282.)
        self.assertNotIn("dewpoint_2m", set().union(*(keys for _, keys in provider.asked)), "AIGFS publishes no 2 m dewpoint")

    def test_every_chart_of_a_window_reads_one_result(self):
        first, second = Source("aifs", self.root), Source("aifs", self.root)
        a = first.fetch(START, 3, {"precipitation"})["precipitation"].values
        ai3h._loaded.clear()   # another process of the same runner
        b = second.fetch(START, 3, {"precipitation"})["precipitation"].values
        self.assertEqual(self.network.runs, 1)
        np.testing.assert_array_equal(a, b)

    def test_only_the_charts_ask_for_it(self):
        with self.assertRaises(AssertionError):
            Source("aifs", self.root, interpolate=False).fetch(START, 3, {"pressure_msl"})
        self.assertFalse(Provider("aifs", None).interpolate)
        with self.assertRaises(AssertionError):
            Source("aifs", self.root).fetch(BEFORE, 3, {"pressure_msl"})
        with self.assertRaises(ValueError):
            Source("aifs", self.root).fetch(START, 87, {"pressure_msl"})

    def test_a_lead_waits_for_the_hour_the_network_reads_last(self):
        def file(model, cycle, hour):
            return monitor.probe_sources({"model": model, "cycle": cycle, "hour": hour})[0][0]
        self.assertIn("-12h-oper", file("aifs", START, 3))
        self.assertIn("-12h-oper", file("aifs", START, 6))
        self.assertIn("f090", file("aigfs", START, 84))
        self.assertIn("-90h-oper", file("aifs", START, 90))
        self.assertIn("-6h-oper", file("aifs", BEFORE, 6))
        self.assertIn("-0h-oper", file("aifs", START, 0))

    def test_every_hour_to_84_carries_the_note(self):
        def label(cycle, hour, model="aifs"):
            return policy.interpolated_label(model, cycle, hour)
        for hour in (0, 3, 6, 84):
            self.assertEqual(label(START, hour), "ML-based 6- to 3-hourly interpolation")
        self.assertIsNone(label(START, 90))
        self.assertIsNone(label(BEFORE, 6))
        self.assertIsNone(label(START, 3, "gfs"))


if __name__ == "__main__":
    unittest.main()
