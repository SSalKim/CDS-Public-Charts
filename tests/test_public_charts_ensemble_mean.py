import io
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import subprocess
import sys
import unittest
from unittest import mock

import numpy as np

from public_charts import r2_keys, sources as base
from public_charts.ensemble import fetch, mean
from public_charts.meteogram import collector, ensemble_mean, grid, sources as mg
from public_charts.verify import job, scores, upper

CYCLE = "2026122900"
KEY = r2_keys.ENSEMBLE_MEAN("aifsens", CYCLE)
FIELDS = mean.SURFACE+mean.UPPER+mean.sonde_fields(CYCLE)


class Store(dict):
    writes = 0

    def put(self, key, body, *, cache_control, content_type, max_bytes=None):
        r2_keys.check(key, "put")
        self[key] = body
        self.writes += 1

    def delete(self, key):
        self.pop(key, None)


def member_index(name, wanted):
    lead = int(name.split("-")[-3][:-1])
    members = range(1, 51) if name.endswith("pf") else (0,)
    return {(field, member): (FIELDS.index(field)*100+member, lead) for field in wanted for member in members
            if not (field == "tp" and lead == 0)}


def body_of(name, span):
    return f"{span[0]//100} {span[0]%100} {span[1]}".encode()


def decoded(body):
    """Member m's field f at lead h: f + m + h, and one more per row to the south."""
    field, member, lead = map(int, body.split())
    values = np.arange(721, dtype="f4")[:, None]*np.ones(1440, "f4")+field+member+lead
    return values, "m" if FIELDS[field] == "tp" else "x"


class MeanTest(unittest.TestCase):
    def setUp(self):
        for name, value in (("index", member_index), ("get", body_of), ("decode", decoded), ("complete", lambda cycle: None)):
            patch = mock.patch.object(fetch, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def store(self, leads=(0, 6, 12, 18, 24)):
        store, events = Store(), []
        with ThreadPoolExecutor(2) as pool:
            status = mean.run(store, events.append, cycle=CYCLE, leads=leads, pool=pool)
        self.assertEqual((status, events[-1]["event"], list(store)), (0, "ensemble_mean", [KEY]))
        return store

    def test_the_mean_is_that_of_all_51_members_in_the_box(self):
        with np.load(io.BytesIO(self.store()[KEY])) as data:
            self.assertEqual((data["leads"].tolist(), data["sonde_leads"].tolist()), ([0, 6, 12, 18, 24], [12, 24]))
            self.assertEqual((data["latitude"][0], data["latitude"][-1], data["longitude"][0], data["longitude"][-1]), (31.5, 40.5, 122.5, 134))
            row = (90-31.5)*4       # the first row is the southernmost
            self.assertAlmostEqual(float(data["2t"][1, 0, 0]), row+FIELDS.index("2t")+25+6, places=3)
            self.assertAlmostEqual(float(data["q700"][1, 0, 0]), row+FIELDS.index("q700")+25+24, places=3)
            self.assertEqual(float(np.abs(data["tp"][0]).max()), 0)
            self.assertAlmostEqual(float(data["tp"][1, 0, 0]), 1000*(row+FIELDS.index("tp")+25+6), delta=1)

    def test_a_missing_member_stores_nothing(self):
        def one_short(name, wanted):
            found = member_index(name, wanted)
            found.pop(("2d", 50), None)
            return found
        store = Store()
        with mock.patch.object(fetch, "index", one_short), ThreadPoolExecutor(2) as pool, self.assertRaises(fetch.NotReady):
            mean.run(store, lambda event: None, cycle=CYCLE, leads=[0, 6], pool=pool)
        self.assertFalse(store)

    def test_a_stored_mean_is_not_made_again_and_an_unpublished_run_is_waited_for(self):
        events = []
        self.assertEqual(mean.run(Store({KEY: b"x"}), events.append, cycle=CYCLE), 0)
        with mock.patch.object(fetch, "complete", side_effect=fetch.NotReady("later")):
            self.assertEqual(mean.run(Store(), events.append, now=datetime(2026, 12, 29, 5, tzinfo=timezone.utc)), 0)
        self.assertEqual([event["event"] for event in events], ["ensemble_mean_stored_already", "ensemble_waiting", "ensemble_waiting"])

    def test_the_job_needs_no_chart_package(self):
        code = ("import sys\nfor name in ('matplotlib','scipy','cartopy','onnxruntime','shapely','PIL'): sys.modules[name]=None\n"
                "import public_charts.ensemble.mean, public_charts.r2, public_charts_ensemble")
        subprocess.run([sys.executable, "-c", code], check=True)


class GuidanceTest(unittest.TestCase):
    now = datetime(2026, 12, 29, 6, 30, tzinfo=timezone.utc)

    def object(self):
        """A run whose fields are easy to follow: rain grows by 2 mm each 6 h."""
        leads = list(fetch.LEADS)
        sondes = [lead for lead in leads if mean.verified(lead)]
        shape = (len(np.arange(31.5, 40.51, .25)), len(np.arange(122.5, 134.01, .25)))
        start = {"2t": 280, "2d": 275, "msl": 101000, "z500": 54000, "q700": .002}
        results = {lead: {field: np.full(shape, start.get(field, 270 if field[0] == "t" else 5)+(lead/3 if field == "tp" else 0)
                                         - (270 if field == "tp" else 0), "f4") for field in FIELDS} for lead in leads}
        self.assertEqual(len(sondes), 20)
        return mean.pack(CYCLE, leads, results)

    def collect(self, store):
        lat, lon = np.arange(33, 38.76, .25), np.arange(124.5, 132.01, .25)
        level = np.full((len(lat), len(lon)), 50.0)

        def factory(model, variant=None):
            return ensemble_mean.EnsembleMeanSource(store.get, None)
        events = []
        with mock.patch.object(mg, "MeteogramSource") as single:
            single.return_value.static.return_value = lat, lon, level, np.ones_like(level), "aifs lsm"
            index = collector.Collector(store, source_factory=factory, now=self.now, emit=events.append, slice_seconds=None).run(["aifsens"])
        return index["models"].get("aifsens", {"cycles": {}})["cycles"], events

    def test_a_run_fills_in_one_visit_with_the_sonde_pack(self):
        store = Store({KEY: self.object()})
        cycles, events = self.collect(store)
        self.assertFalse([event for event in events if event["event"] == "meteogram_failed"])
        entry = cycles[CYCLE]
        self.assertEqual((entry["filled"], entry["last_lead"], entry["complete"]), (61, 360, True))
        series = grid.GridSeries.decode(store[entry["grid"]])
        point = {field["name"]: values for field, values in zip(grid.FIELDS, np.asarray(series.data)[:, :, 0, 0])}
        self.assertAlmostEqual(point["t2m"][3], 6.85, places=2)
        self.assertEqual((point["precip"][0], point["precip"][1], point["precip"][60]), (0, 2, 2))
        self.assertAlmostEqual(point["z500"][5], 54000/9.80665, delta=.5)
        self.assertAlmostEqual(point["mslp"][5], 1010, places=1)
        self.assertEqual(series.meta["grid_note"], "open data 0.25 deg, mean of 51 members")
        pack = upper.UpperPack.decode(store[entry["upper"]])
        self.assertEqual((pack.filled(), len(pack.latitude), len(pack.longitude)), (list(range(12, 241, 12)), 37, 47))
        self.assertAlmostEqual(pack.at("t850", 24, 37, 127), -3.15, places=2)

    def test_nothing_is_downloaded_before_the_mean_is_there(self):
        cycles, events = self.collect(Store())
        self.assertFalse(cycles)
        self.assertEqual({event["event"] for event in events} - {"meteogram_stations_missing", "meteogram_summary"}, {"meteogram_waiting"})

    def test_it_runs_twice_a_day_and_is_not_scored_yet(self):
        self.assertEqual(collector.candidate_cycles("aifsens", self.now), ["2026122900", "2026122812"])
        self.assertEqual(set(job.SURFACE_MODELS), set(scores.MODEL_MAX_LEAD))
        self.assertNotIn("aifsens", scores.MODEL_MAX_LEAD)
        self.assertNotIn("aifsens", upper.MODELS)


if __name__ == "__main__":
    unittest.main()
