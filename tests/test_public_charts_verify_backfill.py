import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import numpy as np
import requests

from public_charts.meteogram import collector
from public_charts.verify import backfill, job, scores, sonde_check, upper
from tests.test_public_charts_verify_om_archive import FakeArchive

QUIET = lambda event: None
NOW = datetime(2026, 12, 26, 3, tzinfo=timezone.utc)


def sonde_days(first, count, lat=37.0, lon=127.3):
    level = lambda **values: {"lat": lat, "lon": lon, **values}
    row = {"850": level(t=1.0, td=-3.0, z=1500, u=3.0, v=0.0), "700": level(t=-5.0, td=-9.0, z=3000, u=5.0, v=0.0),
           "500": level(t=-20.0, td=-30.0, z=5500, u=9.0, v=0.0), "300": level(t=-45.0, td=None, z=9000, u=40.0, v=0.0)}
    start = datetime.strptime(first, "%Y%m%d")
    days = [(start + timedelta(days=n)).strftime("%Y%m%d") for n in range(count)]
    return {day: {"format": 1, "date": day, "levels": [], "hours": {"00": {"102": row}, "12": {"102": row}}} for day in days}


def write_sondes(folder, days):
    for day, value in days.items():
        path = backfill.obs_path(folder, day)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")


def flat_pack(model, cycle, error=1.0):
    lat, lon = backfill.lattice(model)
    pack = upper.UpperPack(model, cycle, lat, lon, backfill.LEADS)
    for name, value in dict(t850=1.0 + error, t700=-5.0, td700=-9.0, z500=5500, u850=3.0, v850=0, u_top=40.0, v_top=0).items():
        pack.data[upper.FIELD_NAMES.index(name)] = value
    return pack


class Answer:
    def __init__(self, status, value=None, content=b""):
        self.status_code, self.content = status, json.dumps(value).encode() if value is not None else content

    def close(self):
        pass


class BudgetTest(unittest.TestCase):
    def test_a_call_without_an_answer_counts_too(self):
        inner = mock.Mock()
        inner.get.side_effect = requests.Timeout
        session = backfill.CountedSession(inner, 2)
        for _ in range(2):
            with self.assertRaises(requests.Timeout):
                session.get("x")
        with self.assertRaises(backfill.BudgetSpent):
            session.get("x")
        self.assertEqual(inner.get.call_count, 2)

    def test_the_budget_ends_kim_with_the_newest_cycles_whole(self):
        """Every retry goes through the counted session; the unfinished cycle leaves no file."""
        calls = []
        class Session:
            def get(self, url, **kwargs):
                calls.append(url)
                if len(calls) == 3:
                    raise requests.Timeout
                return Answer(200, content=b"\x89HDF")
        class Source:
            def __init__(self, model, client):
                pass
            def lead(self, cycle, lead):
                for _ in range(8):
                    self._kim.get(cycle, lead, "T", data="P", reader=lambda body, name: None)
                pack = flat_pack("kim", cycle)
                return pack.latitude, pack.longitude, {name: pack.data[f, 0] for f, name in enumerate(upper.FIELD_NAMES)}
        whole = 8 * len(backfill.LEADS)
        self.assertEqual(whole, 112)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(backfill.apihub_aux, "small_key", return_value="k"):
            cycles = backfill.cycles_of(["20261201", "20261202"])
            written = backfill.cut("kim", cycles, folder, work=folder, session=Session(), kim_calls=2 * whole + 5, emit=QUIET,
                                   sleep=lambda _: None, source_factory=Source)
            self.assertEqual(written, ["2026120212", "2026120200"])
            self.assertFalse(backfill.pack_path(folder, "kim", "2026120112").exists())
        self.assertEqual(len(calls), 2 * whole + 5)

    def test_without_a_budget_kim_makes_no_call(self):
        session = mock.Mock()
        class Source:
            def __init__(self, model, client):
                pass
            def lead(self, cycle, lead):
                self._kim.get(cycle, lead, "T")
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(backfill.apihub_aux, "small_key", return_value="k"):
            self.assertEqual(backfill.cut("kim", ["2026120200"], folder, work=folder, session=session, emit=QUIET,
                                          source_factory=Source), [])
        session.get.assert_not_called()

    def test_kim_uses_the_main_account_in_the_workflow(self):
        text = (Path(__file__).parents[1] / ".github/workflows/verify_backfill.yml").read_text(encoding="utf-8")
        cut = text[text.index("- name: Cut the packs"):text.index("backfill-cut")]
        self.assertIn("secrets.KMA_APIHUB_AUTH_KEY }}", cut)
        self.assertNotIn("KMA_APIHUB_AUTH_KEY_2", cut)

    def test_parts_cover_every_cycle_once(self):
        days = backfill.days_between("20261128", "20261217")
        self.assertEqual(len(days), 20)
        parts = [cycle for part in (1, 2, 3) for cycle in backfill.cycles_of(days, part, 3)]
        self.assertEqual(sorted(parts), sorted(backfill.cycles_of(days)))


class OpenMeteoTest(unittest.TestCase):
    CYCLE = "2026120100"
    CELLS = tuple(axis.ravel() for axis in np.meshgrid(np.arange(35.0, 39.0, 0.1), np.arange(125.0, 130.0, 0.1), indexing="ij"))

    def pack(self, model, gap=None):
        def value(name, lat, lon, lead):
            return np.nan if name == gap else {
                "temperature_850hPa": lat, "wind_u_component_850hPa": 10.0, "wind_v_component_850hPa": 0.0,
                "wind_u_component_300hPa": 0.0, "wind_v_component_300hPa": 50.0, "temperature_700hPa": -5.0,
                "relative_humidity_700hPa": 100.0, "geopotential_height_500hPa": 5000.0 + lon}[name]
        sondes = backfill.obs.sonde_lookup(sonde_days("20261201", 9, lat=37.061, lon=127.313).values())
        archive = FakeArchive(model, self.CYCLE, value, self.CELLS)
        with archive.patch():
            return backfill.open_meteo_pack(archive, model, self.CYCLE, sondes, cells=self.CELLS, sleep=lambda _: None)

    def test_both_are_read_between_the_grid_points_around_the_sounding(self):
        for model in ("icon", "aigfs"):
            with self.subTest(model=model):
                pack = self.pack(model)
                read = lambda name, lead=24: pack.at(name, lead, 37.061, 127.313)
                self.assertAlmostEqual(read("t850"), 37.061, 1)
                self.assertAlmostEqual(read("z500"), 5127.313, 0)
                self.assertAlmostEqual(read("u850"), 10.0, 2)
                self.assertAlmostEqual(read("v_top", 168), 50.0, 2)
                self.assertAlmostEqual(read("td700"), {"icon": -5.0, "aigfs": -5.26}[model], 2)   # AIGFS: om_archive.over_water
                self.assertIsNone(pack.at("t850", 24, 35.0, 129.0))

    def test_a_missing_value_stays_missing(self):
        pack = self.pack("icon", gap="wind_v_component_850hPa")
        self.assertIsNone(pack.at("t850", 24, 37.061, 127.313))
        self.assertIsNotNone(pack.at("z500", 24, 37.061, 127.313))


class ScoreTest(unittest.TestCase):
    def run_score(self, folder, days, storage=None, skip=()):
        for day in days:
            for number, model in enumerate(upper.MODELS):
                for hour in scores.CYCLES:
                    if (model, day + hour) in skip:
                        continue
                    path = backfill.pack_path(folder, model, day + hour)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(flat_pack(model, day + hour, error=1.0 + number).encode())
        write_sondes(folder, sonde_days(days[0], 7 + len(days) + 1))
        storage = storage or collector.LocalStorage(Path(folder) / "r2")
        events = []
        verifier = job.Verifier(storage, now=NOW, emit=events.append)
        backfill.score(verifier, folder, days)
        self.assertEqual(verifier.summary["errors"], [])
        return storage, events

    def test_a_whole_day_is_ranked_with_its_top_wind(self):
        with tempfile.TemporaryDirectory() as folder:
            storage, _ = self.run_score(folder, ["20261201", "20261202"])
            index, summary = (json.loads(storage.get(key)) for key in (job.INDEX_KEY, job.SUMMARY_KEY))
            self.assertEqual([day["date"] for day in summary["days"]], ["20261201", "20261202"])
            for day in summary["days"]:
                self.assertEqual(sorted(day["ranked"]), sorted(scores.UPPER_VARS))
            cell = summary["days"][0]["sums"]["t850"]
            self.assertAlmostEqual(cell["ecmwf"][1] / cell["ecmwf"][0], 1.0, 2)
            self.assertTrue(index["daily"]["20261201"]["final"])
            self.assertEqual(index["upper"], {})  # no pack of a finished day is stored
            self.assertIn("20261208", index["obs"]["sonde"])

    def test_a_cycle_without_one_pack_is_left_out_and_the_other_ranks_the_day(self):
        with tempfile.TemporaryDirectory() as folder:
            storage, events = self.run_score(folder, ["20261201", "20261202"], skip={("kim", "2026120112")})
            first, second = json.loads(storage.get(job.SUMMARY_KEY))["days"]
            self.assertEqual(sorted(first["ranked"]), sorted(scores.UPPER_VARS))
            self.assertEqual([{cell[0] for cell in day["sums"]["t850"].values()} for day in (first, second)], [{14}, {28}])
            self.assertIn({"event": "backfill_cycle_left_out", "cycle": "2026120112", "missing": ["kim"]}, events)

    def test_a_day_without_a_whole_cycle_is_left_out(self):
        with tempfile.TemporaryDirectory() as folder:
            storage, events = self.run_score(folder, ["20261201", "20261202"], skip={("kim", "2026120112"), ("icon", "2026120100")})
            self.assertEqual(sorted(json.loads(storage.get(job.INDEX_KEY))["daily"]), ["20261202"])
            self.assertIn({"event": "backfill_day_left_out", "day": "20261201"}, events)

    def test_a_day_the_daily_job_still_scores_gets_its_packs(self):
        with tempfile.TemporaryDirectory() as folder:
            storage = collector.LocalStorage(Path(folder) / "r2")
            collector.put_json(storage, job.INDEX_KEY, {"format": 1, "daily": {"20261217": {
                "key": job.daily_key("20261217"), "digest": "x", "final": False, "models": []}}}, job.FRESH)
            self.run_score(folder, ["20261217"], storage)
            index = json.loads(storage.get(job.INDEX_KEY))
            self.assertFalse(index["daily"]["20261217"]["final"])
            self.assertEqual(sorted(index["upper"]), sorted(upper.MODELS))
            again = job.Verifier(storage, now=NOW, emit=QUIET)
            again.run(("score", "summary"))
            self.assertIn("wind_top", json.loads(storage.get(job.SUMMARY_KEY))["days"][0]["ranked"])

    def test_a_final_day_keeps_its_surface_scores_and_station_files(self):
        with tempfile.TemporaryDirectory() as folder:
            storage = collector.LocalStorage(Path(folder) / "r2")
            old = {"t2m": {"24": [1, 1.0, 1.0, 1.0]}, "z500": {"24": [9, 9.0, 9.0, 9.0], "240": [9, 9.0, 9.0, 9.0]}}
            record = {"format": 1, "date": "20261201", "models": ["gfs"], "lacking": {"precip6": [6]}, "sums": {"00": {"gfs": old}},
                      "contingency": {}, "paired_sums": {"00": {"gfs": old}}, "paired_contingency": {},
                      "guests": {"weathernext": {"date": "20261201", "lacking": {"precip6": [6]}, "paired_contingency": {},
                                                 "paired_sums": {"00": {"gfs": {"t2m": old["t2m"]}, "weathernext": {"t2m": old["t2m"]}}}}}}
            job.put_gz(storage, job.daily_key("20261201"), record)
            job.put_gz(storage, job.station_daily_key("rank", "20261201"), {"stations": "kept"})
            collector.put_json(storage, job.INDEX_KEY, {"format": 1, "daily": {"20261201": {
                "key": job.daily_key("20261201"), "digest": "x", "final": True, "models": ["gfs"], "station_days": ["rank", "lead"]}}}, job.FRESH)
            verifier = job.Verifier(storage, now=NOW, emit=QUIET)
            for model in upper.MODELS:
                for hour in scores.CYCLES:
                    path = backfill.pack_path(folder, model, "20261201" + hour)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(flat_pack(model, "20261201" + hour).encode())
            write_sondes(folder, sonde_days("20261201", 9))
            with mock.patch.object(verifier, "run", side_effect=lambda steps, before: before(json.loads(storage.get(job.INDEX_KEY)) | {"obs": {}, "upper": {}, "forecast": {}})):
                backfill.score(verifier, folder, ["20261201"])
            self.assertEqual(verifier.summary["errors"], [])
            found = job.get_gz(storage, job.daily_key("20261201"))
            self.assertEqual((found["models"], found["lacking"]), (sorted(upper.MODELS), record["lacking"]))
            self.assertEqual(found["sums"]["00"]["gfs"]["t2m"], old["t2m"])
            self.assertEqual(found["guests"], record["guests"])
            self.assertNotIn("240", found["sums"]["00"]["gfs"]["z500"])   # the old upper-air scores are gone
            self.assertIn("z500", found["paired_sums"]["12"]["kim"])
            self.assertEqual(job.get_gz(storage, job.station_daily_key("rank", "20261201")), {"stations": "kept"})
            ranks = job.get_gz(storage, job.station_daily_key("sonde-rank", "20261201"))["stations"]
            whole = scores.summarize_day(found, {"surface": [], "upper": list(upper.MODELS)})
            self.assertTrue(ranks and set(ranks) <= set(sonde_check.STATION_IDS.values()))
            for model in upper.MODELS:
                np.testing.assert_allclose(np.sum([one["sums"]["z500"][model] for one in ranks.values()], axis=0),
                                           whole["sums"]["z500"][model], atol=0.01)
            self.assertTrue(all("z500" in one["ranked"] and "t2m" not in one["sums"] for one in ranks.values()))
            index = {"daily": {"20261201": {"station_days": ["rank", "lead"], "sonde_days": ["rank", "lead"], "models": found["models"]}}}
            verifier._station_summaries(index, sonde=True)
            page = json.loads(storage.get(job.sonde_key("47102")))
            self.assertEqual((set(index["sonde_files"]), page["days"][0]["missing"]), (set(ranks), []))
            self.assertEqual(page["leads"]["sums"]["z500"]["kim"]["24"][0], 2)   # both cycles


if __name__ == "__main__":
    unittest.main()
