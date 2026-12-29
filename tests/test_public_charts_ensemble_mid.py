"""AIFS-ENS between its 6-hourly leads: exact rain sums, the ensemble's own spread, and 6-hourly charts without it."""
from concurrent.futures import Future
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from public_charts.ensemble import daily, fetch, maps, mid

CYCLE = "2026122900"
SHAPE = (len(mid.LATITUDE), len(mid.LONGITUDE))
NAMES = ("msl", "2t", "10u", "10v", "z500", "t850", "t925", "w700", "u700", "v700", "r700")


def known():
    return {"names": np.array(NAMES), "mean": np.zeros(11), "spread": np.ones(11), "scale": np.array([100., 1., 1., 1.]),
            "land": np.zeros(SHAPE), "height": np.zeros(SHAPE)}


class Network:
    """73 % of the rain first and a correction of half a scale."""
    def run(self, _, inputs):
        x = inputs["x"]
        assert x.shape[1:] == (42, *SHAPE) and np.isfinite(x).all()
        output = np.full((len(x), 5, *SHAPE), .5, np.float32)
        output[:, 0] = 1
        return [output]


def leads(start, members=52):
    rng, found = np.random.default_rng(1), {}
    for lead in mid.window(start):
        rows = {name: np.ones((members, *SHAPE), np.float32)*rng.normal(280 if name[0] in "t2" else 0, 2, (members, 1, 1)).astype("f4")
                for name in mid.FIELDS if name != "tp"}
        rows["tcc"] = np.where(rows["tcc"] > 0, 100, 0).astype("f4")
        if lead:
            rows["tp"] = np.ones((members, *SHAPE), np.float32)*np.linspace(0, .8, members, dtype="f4")[:, None, None]*lead
        found[lead] = rows
    return found


class MidTests(unittest.TestCase):
    def setUp(self):
        for patcher in (patch.object(mid, "constants", known), patch.object(mid, "network", Network)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_rain_lies_between_the_two_leads_and_keeps_their_sum(self):
        for start in (0, 12):
            found = leads(start)
            tp = mid.interpolate(CYCLE, start, found)["tp"].astype(int)
            low = np.round(np.linspace(0, .8, 52)*start*20)
            high = np.round(np.linspace(0, .8, 52)*(start+6)*20)
            self.assertEqual(tp.shape, (52, 164, 180))
            self.assertTrue((tp[:, 0, 0] >= low).all() and (tp[:, 0, 0] <= high).all())
            np.testing.assert_allclose(tp[1:, 80, 90]-low[1:], (high-low)[1:]*.731, atol=.51)

    def test_the_spread_of_the_middle_is_that_of_the_leads(self):
        found = leads(12)
        kept = mid.interpolate(CYCLE, 12, found)
        for name in ("2t", "10u", "10v"):
            ends = [np.sort(found[lead][name][:51, 60, 60]) for lead in (12, 18)]
            np.testing.assert_allclose(np.sort(kept[name][:51, 9, 9]), (ends[0]+ends[1])/2+.5, atol=1e-3)
            # AIFS-Single is no member: the plain line plus the correction
            single = (found[12][name][51, 60, 60]+found[18][name][51, 60, 60])/2+.5
            self.assertAlmostEqual(float(kept[name][51, 9, 9]), float(single), places=3)
        self.assertEqual(kept["msl"].shape, (52, 141, 161))
        self.assertTrue(((kept["tcc"] >= 0) & (kept["tcc"] <= 100)).all())

    def test_the_boxes_are_those_of_the_charts(self):
        self.assertEqual((mid.LATITUDE[mid.RAIN[0]][[0, -1]].tolist(), mid.LONGITUDE[mid.RAIN[1]][[0, -1]].tolist()),
                         ([58., 17.25], [102.5, 147.25]))
        self.assertEqual([90-.25*(fetch.ASIA[0].start+maps.KI[0].start), .25*(fetch.ASIA[1].start+maps.KI[1].start)], [58., 102.5])
        self.assertEqual((mid.LATITUDE[mid.KOREA[0]][[0, -1]].tolist(), mid.LONGITUDE[mid.KOREA[1]][[0, -1]].tolist()),
                         ([55., 20.], [105., 145.]))
        self.assertEqual([start+3 for start in mid.STARTS], list(range(3, 148, 6)))


class Order:
    """Runs each job at once and notes it."""
    def __init__(self):
        self.done = []

    def submit(self, job, *arguments):
        future = Future()
        try:
            future.set_result(job(*arguments))
        except Exception as error:
            future.set_exception(error)
        self.done.append((job.__name__, arguments))
        return future


class DailyTests(unittest.TestCase):
    def produce(self, *, network=True, broken=()):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ):
            root, pool, events = Path(folder), Order(), []
            work = root/"work"
            work.mkdir()

            def fetch_one(cycle, lead, between=False):
                for kind in ("raw", "net") if between else ("raw",):
                    (work/kind).mkdir(exist_ok=True)
                    (work/kind/f"{lead:03}.npz").write_bytes(b"")
                return 1

            def interpolate_one(cycle, start):
                for lead in mid.window(start):
                    assert (work/f"net/{lead:03}.npz").exists(), lead
                if start in broken:
                    raise ValueError("no")
                (work/"mid").mkdir(exist_ok=True)
                (work/f"mid/{start+3:03}.npz").write_bytes(b"")

            def draw(kind, argument, charts, cycle, images):
                found = []
                for chart in charts:
                    path = Path(images)/("_".join(map(str, chart))+".webp")
                    path.write_bytes(b"x")
                    found.append((chart, str(path)))
                return found
            daily.start(work)
            output = daily.Output(daily.Folder(root/"bucket"), CYCLE, events.append)
            with patch.object(daily, "fetch_one", fetch_one), patch.object(daily, "interpolate_one", interpolate_one), \
                    patch.object(daily, "draw", draw), patch.object(daily, "station_series", lambda cycle: None), \
                    patch.object(mid, "available", lambda: network):
                complete = daily.produce(CYCLE, output, work, events.append, pool=pool)
            return complete, pool.done, events, maps.three_hourly() if network else False

    def test_station_and_3_h_rain_charts_wait_for_every_middle_hour(self):
        complete, done, _, three = self.produce()
        self.assertTrue(complete and three)
        middles = [place for place, (name, _) in enumerate(done) if name == "interpolate_one"]
        self.assertEqual(len(middles), 25)
        waiting = [place for place, (name, what) in enumerate(done) if name == "draw"
                   and (what[0] == "eps" or what[0] == "rain" and what[1][0] in ("mp03", "mp06", "days"))]
        self.assertEqual(len(waiting), 3*5+58)
        self.assertGreater(min(waiting), max(middles))
        between = {what[1] for name, what in done if name == "fetch_one" and what[2]}
        self.assertEqual(between, set(range(0, 157, 6)))

    def test_a_failed_middle_hour_leaves_6_hourly_charts_and_a_complete_run(self):
        complete, _, events, three = self.produce(broken=(48,))
        self.assertTrue(complete)
        self.assertFalse(three)
        self.assertEqual([event["step"] for event in events if event["event"] == "ensemble_failed"], ["middle"])

    def test_without_the_network_nothing_more_is_read(self):
        complete, done, _, _ = self.produce(network=False)
        self.assertTrue(complete)
        self.assertFalse(any(name == "interpolate_one" or name == "fetch_one" and what[2] for name, what in done))


if __name__ == "__main__":
    unittest.main()
