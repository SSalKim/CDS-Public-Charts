import gzip
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import numpy as np

from public_charts import policy, r2_keys, sources as base
from public_charts.meteogram import collector, grid, weathernext
from public_charts.meteogram.sources import MeteogramSource
from public_charts.verify import backfill, backfill_surface as surface, job, obs, om_archive, scores
from tests import test_public_charts_weathernext as wn
from tests.test_public_charts_verify_om_archive import FakeArchive

QUIET = lambda event: None
NOW = datetime(2026, 12, 26, 3, tzinfo=timezone.utc)
STATIONS = [{"id": "47108", "stn": 108, "lat": 37.57, "lon": 126.97, "elevation_m": 86.0, "panel": True}]
CYCLE = "2026120100"


def ground(step=0.125):
    axis = lambda low, high: np.arange(low, high + step / 2, step)
    lat, lon = axis(32.75, 39.0), axis(124.25, 132.25)
    return lat, lon, np.full((len(lat), len(lon)), 86.0), np.ones((len(lat), len(lon))), "x"


def write_stations(folder):
    (Path(folder) / "stations.json").write_text(json.dumps({"stations": STATIONS}), encoding="utf-8")


def pack(model, cycle, error=0.0, leads=surface.LEADS, rain=0.0):
    values = {"t2m": 2.0 + error, "td2m": -3.0 + error, "u10": 0.0, "v10": -2.0 - error, "mslp": 1020.0 + error, "precip": rain}
    own = {name: [value] * len(leads) for name, value in values.items()}
    terrain = None if model == weathernext.MODEL else 86.0
    return {"format": 1, "model": model, "cycle": cycle, "leads": list(leads), "source": "gcs",
            "stations": {"47108": {"grid": {"lat": 37.5, "lon": 127.0, "terrain_m": terrain}, **own}}}


def asos_days(first, count):
    row = {"ta": 2.0, "td": -3.0, "ps": 1020.0, "ws": 2.0, "wd": 0, "rn": 0.0, "sd3": None, "sdt": None, "rnd": 0.0}
    hours = {f"{hour:02}": {"108": [row[name] for name in obs.ASOS_FIELDS]} for hour in range(24)}
    days = backfill.days_between(first, (datetime.strptime(first, "%Y%m%d") + timedelta(days=count - 1)).strftime("%Y%m%d"))
    return {day: {"format": 1, "date": day, "columns": list(obs.ASOS_FIELDS), "hours": hours, "failed_hours": []} for day in days}


class ReaderTest(unittest.TestCase):
    def test_the_archive_readers_take_six_hours_of_rain_and_nothing_else(self):
        source = surface.source_for("ecmwf", mock.Mock())
        self.assertEqual((source.variant, source.previous(CYCLE, 6), source.previous(CYCLE, 168)), ("0p1", 0, 162))
        self.assertIsNone(source.extremes(CYCLE, 6, 0))
        self.assertEqual(source.with_upper(CYCLE, 12, None, None, {"t2m": 1}), {"t2m": 1})
        asked = []
        def fetch(cycle, lead, wanted):
            asked.append((lead, tuple(sorted(wanted))))
            lat, lon = ground()[:2]
            value = lambda number: base.Decoded(np.full((len(lat), len(lon)), number), lat, lon, {"startStep": 0, "endStep": lead})
            return {key: value(float(lead)) for key in wanted}
        source.provider.fetch = fetch
        fields = source.lead(CYCLE, 12)
        self.assertEqual(float(fields["precip"][0, 0]), 6.0)
        self.assertEqual({lead for lead, _ in asked}, {6, 12})
        self.assertNotIn("tmax", fields)

    def test_kim_costs_six_calls_a_lead_and_no_first_hour(self):
        calls = []
        class Api:
            def get(self, cycle, lead, name):
                calls.append((lead, name))
                lat, lon = ground(1 / 12)[:2]
                return lat, lon, np.full((len(lat), len(lon)), {"prec_acc": lead / 6, "psl": 101000.0, "topo": 86.0, "slmsk": 1}.get(name, 280.0))
        source = surface.SixHourlyKim(Api())
        found = surface.archive_pack(source, "kim", CYCLE, STATIONS, workers=1)
        self.assertEqual(len(calls), 6 * len(surface.LEADS) + 2)
        self.assertEqual({name for lead, name in calls if lead == 0}, {"topo", "slmsk"})
        self.assertEqual(set(found["stations"]["47108"]["precip"]), {1.0})
        self.assertEqual(found["stations"]["47108"]["mslp"][0], 1010.0)

    def test_the_budget_leaves_the_unfinished_run_out(self):
        class Source:
            def __init__(self, api):
                self.api = api
            def static(self, cycle):
                self.api.session.get("x")
                return ground()
            def lead(self, cycle, lead):
                self.api.session.get("x")
                shape = ground()[2].shape
                return {name: np.zeros(shape) for name in grid.REQUIRED_NAMES}
        whole = len(surface.LEADS)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(surface, "SixHourlyKim", Source):
            write_stations(folder)
            session = mock.Mock()
            written = surface.cut("kim", ["2026120212", "2026120200", "2026120112"], folder, work=folder, session=session,
                                  kim_calls=1 + 2 * whole + 3, emit=QUIET, sleep=lambda _: None)
            self.assertEqual(written, ["2026120212", "2026120200"])
            self.assertEqual(session.get.call_count, 1 + 2 * whole + 3)
            self.assertFalse(surface.pack_path(folder, "kim", "2026120112").exists())


class OpenMeteoTest(unittest.TestCase):
    def pack(self, model, ground, gap=None, **options):
        def value(name, lat, lon, lead):
            if gap == (name, lead):
                return np.nan
            return {"temperature_2m": lat, "wind_u_component_10m": 10.0, "wind_v_component_10m": -1.0, "wind_u_component_925hPa": 3.0,
                    "wind_v_component_925hPa": 4.0, "pressure_msl": 1000.0 + lon,
                    "precipitation": 0.5 if lead <= 78 or model == "aigfs" else 1.5}.get(name, 60.0 if "humidity" in name else -4.0)
        archive = FakeArchive(model, CYCLE, value, options.get("cells"))
        with archive.patch():
            return surface.open_meteo_pack(archive, model, CYCLE, STATIONS, ground, sleep=lambda _: None, **options)

    def test_icon_is_averaged_over_four_native_cells_as_our_own_field(self):
        cells = np.array([37.52, 37.57, 37.42, 37.52, 38.52]), np.array([127.02, 127.12, 127.02, 126.82, 129.02])
        found = self.pack("icon", ground(), cells=cells)
        own = found["stations"]["47108"]
        point = own["grid"]["lat"], own["grid"]["lon"]
        expected = sum(place[0] * weight for place, weight in om_archive.icon_mix(cells, [point])[point])
        self.assertAlmostEqual(own["t2m"][0], expected, 2)
        self.assertEqual((own["u10"][0], own["v10"][0]), (10.0, -1.0))
        self.assertEqual(set(own["precip"]), {3.0})   # hourly steps, then 3-hourly ones
        self.assertAlmostEqual(own["td2m"][0], float(surface.dew_point(expected, 60.0)), 1)
        self.assertEqual(found["leads"], list(surface.LEADS))

    def aigfs(self, gap=None):
        lat, lon = np.arange(28.0, 46.1, 0.25), np.arange(114.0, 139.1, 0.25)
        reference = tuple(base.Decoded(np.full((len(lat), len(lon)), value), lat, lon, {}) for value in (86.0, 1.0))
        return self.pack("aigfs", ground(0.25), gap, reference=reference)

    def test_aigfs_dew_point_is_the_estimate_of_the_daily_pack(self):
        found = self.aigfs()["stations"]["47108"]
        lat, lon = np.arange(28.0, 46.1, 0.25), np.arange(114.0, 139.1, 0.25)
        whole = lambda value: base.Decoded(np.broadcast_to(value, (len(lat), len(lon))).astype(float), lat, lon, {})
        vapour = om_archive.over_water(60.0, -4.0) / 100 * om_archive.vapour_pressure(269.15)

        def fetch(cycle, lead, wanted):
            values = {"temperature_2m": lat[:, None] + 273.15, "pressure_msl": (1000 + lon) * 100, "wind_u_10m": 10.0, "wind_v_10m": -1.0,
                      "wind_u_925": 3.0, "wind_v_925": 4.0}
            for level in (1000, 925, 850):
                values.update({f"temperature_{level}": 269.15, f"specific_humidity_{level}": .622 * vapour / (level - .378 * vapour)})
            return {key: whole(values[key]) for key in wanted}
        source = MeteogramSource("aigfs", mock.Mock())
        source.provider, source._reference = mock.Mock(fetch=fetch), (whole(86.0), whole(1.0))
        with mock.patch.multiple(policy, aigfs_learned=lambda cycle: True, aigfs_sea_full=lambda cycle: True):
            for lead in (6, 168):
                expected = source.aigfs_surface(CYCLE, lead)["dewpoint_2m"]
                j, i = (np.abs(axis - found["grid"][name]).argmin() for axis, name in ((expected.latitude, "lat"), (expected.longitude, "lon")))
                self.assertAlmostEqual(found["td2m"][surface.LEADS.index(lead)], expected.values[j, i] - 273.15, 1)

    def test_only_the_first_rain_may_be_missing(self):
        own = self.aigfs()["stations"]["47108"]
        self.assertEqual((own["precip"][0], own["precip"][1]), (None, 0.5))
        for gap in (("precipitation", 12), ("temperature_2m", 24)):
            with self.assertRaisesRegex(ValueError, "missing"):
                self.aigfs(gap=gap)


class GuestTest(unittest.TestCase):
    def cut(self, folder, bucket, private, **options):
        write_stations(folder)
        events = []
        failed = surface.cut_guest(bucket, private, [wn.CYCLE], folder, wn.static, now=wn.NOW, emit=events.append, **options)
        self.assertEqual(failed, 0, events)
        return events

    def test_only_the_hours_needed_are_read_and_only_the_private_bucket_is_written(self):
        with tempfile.TemporaryDirectory() as folder:
            bucket, private = wn.FakeBucket(), collector.LocalStorage(Path(folder) / "private")
            self.cut(folder, bucket, private, dry_run=False)
            chunks = [name for name, chunk in bucket.opened if name in weathernext.FIELDS]
            self.assertEqual(chunks.count(weathernext.RAIN), 168)
            self.assertEqual(chunks.count("station_head_temperature_2m_mean"), len(surface.LEADS))
            key = r2_keys.STATE_GUEST_FORECAST("weathernext", wn.CYCLE)
            found = weathernext.get_gz(private, key)
            own = found["stations"]["47108"]
            self.assertEqual((found["source"], found["leads"], own["precip"][0], own["mslp"][0]), ("gcs", list(surface.LEADS), 6.0, 1010.0))
            self.assertIsNone(own["grid"]["terrain_m"])
            self.assertFalse((Path(folder) / "surface").exists())   # what the workflow uploads
            again = wn.FakeBucket()
            self.cut(folder, again, private, dry_run=False)
            self.assertEqual(again.opened, [])

    def test_a_dry_run_compares_with_the_stored_pack_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            bucket, private = wn.FakeBucket(), collector.LocalStorage(Path(folder) / "private")
            weathernext.run(bucket, private, STATIONS, wn.static, now=wn.NOW, cycles=[wn.CYCLE], emit=QUIET)
            writes = private.writes
            events = self.cut(folder, bucket, private, dry_run=True)
            self.assertEqual(private.writes, writes)
            self.assertEqual(set(events[0]["difference_to_gcs"].values()), {0.0})


class ScoreTest(unittest.TestCase):
    DAYS = ["20261201", "20261202"]

    def run_score(self, folder, storage, skip=(), guests=True):
        for day in self.DAYS:
            for number, model in enumerate(surface.MODELS):
                for hour in scores.CYCLES:
                    if (model, day + hour) in skip:
                        continue
                    path = surface.pack_path(folder, model, day + hour)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    own = pack(model, day + hour, error=1.0 + number)
                    if model == "aigfs":
                        own["stations"]["47108"]["precip"][0] = None
                    path.write_bytes(gzip.compress(json.dumps(own).encode()))
        private = collector.LocalStorage(Path(folder) / "private")
        for day in self.DAYS if guests else ():
            for hour in scores.CYCLES:
                job.put_gz(private, job.guest_key("weathernext", day + hour), pack("weathernext", day + hour, error=0.5))
        for day, value in asos_days("20261201", 10).items():
            path = backfill.obs_path(folder, day, "asos")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value), encoding="utf-8")
        collector.put_json(storage, collector.STATIONS_KEY, {"stations": STATIONS}, job.FRESH)
        events = []
        verifier = job.Verifier(storage, now=NOW, emit=events.append, private=private)
        surface.score(verifier, folder, self.DAYS)
        self.assertEqual(verifier.summary["errors"], [])
        return events

    def test_a_day_is_ranked_with_the_guest_and_keeps_its_upper_air_scores(self):
        with tempfile.TemporaryDirectory() as folder:
            storage = collector.LocalStorage(Path(folder) / "r2")
            cells = {model: {"z500": {str(lead): [9, 1.0, 9.0, 3.0] for lead in backfill.LEADS}} for model in surface.MODELS}
            job.put_gz(storage, job.daily_key("20261201"), {"format": 1, "date": "20261201", "models": list(surface.MODELS), "contingency": {},
                "sums": {"00": cells, "12": cells}, "paired_sums": {"00": cells, "12": cells}, "paired_contingency": {}})
            collector.put_json(storage, job.INDEX_KEY, {"format": 1, "daily": {"20261201": {
                "key": job.daily_key("20261201"), "digest": "x", "final": True, "models": list(surface.MODELS)}}}, job.FRESH)
            self.run_score(folder, storage)
            index, summary = (json.loads(storage.get(key)) for key in (job.INDEX_KEY, job.SUMMARY_KEY))
            first, second = summary["days"]
            self.assertEqual(sorted(first["ranked"]), sorted([*scores.SURFACE_VARS, "z500"]))
            self.assertEqual(first["sums"]["z500"]["gfs"][0], 9 * 28)
            self.assertEqual(sorted(second["ranked"]), sorted(scores.SURFACE_VARS))
            guest = second["guests"]["weathernext"]
            self.assertEqual(sorted(guest["ranked"]), sorted(scores.SURFACE_VARS))
            self.assertIn("weathernext", guest["sums"]["t2m"])
            self.assertEqual(second["sums"]["t2m"]["ecmwf"][:2], [56, 56.0])
            self.assertEqual({cell[0] for cell in second["sums"]["precip6"].values()}, {54})   # no model at +6 h
            self.assertTrue(all(index["daily"][day]["final"] for day in self.DAYS))
            self.assertEqual(index["forecast"], {})   # the guidance's station note keeps its own days
            station = json.loads(storage.get(job.station_key("47108")))
            self.assertIn("precip6", station["days"][0]["ranked"])
            self.assertIn("weathernext", station["days"][0]["guests"])

    def test_a_cycle_without_a_pack_and_a_day_without_the_guest_are_left_out(self):
        with tempfile.TemporaryDirectory() as folder:
            storage = collector.LocalStorage(Path(folder) / "r2")
            events = self.run_score(folder, storage, skip={("icon", "2026120112")})
            first = json.loads(storage.get(job.SUMMARY_KEY))["days"][0]
            self.assertEqual(sorted(first["ranked"]), sorted(scores.SURFACE_VARS))
            self.assertEqual({cell[0] for cell in first["sums"]["t2m"].values()}, {28})
            self.assertIn({"event": "backfill_cycle_left_out", "cycle": "2026120112", "missing": ["icon"]}, events)
        with tempfile.TemporaryDirectory() as folder:
            storage = collector.LocalStorage(Path(folder) / "r2")
            events = self.run_score(folder, storage, guests=False)
            self.assertEqual(json.loads(storage.get(job.INDEX_KEY))["daily"], {})
            self.assertIn({"event": "backfill_day_left_out", "day": "20261201", "guest": []}, events)


class PacksHeldTest(unittest.TestCase):
    """The days the daily job scored itself: only AIGFS's dew point is made again."""
    DAY = "20261220"
    CYCLES = [f"20261220{hour}" for hour in ("00", "12")]

    def cut(self, folder, cycles):
        lat, lon = np.arange(28.0, 46.1, 0.25), np.arange(114.0, 139.1, 0.25)
        reference = tuple(base.Decoded(np.full((len(lat), len(lon)), value), lat, lon, {}) for value in (86.0, 1.0))
        write_stations(folder)
        archives = {cycle: FakeArchive("aigfs", cycle, lambda name, y, x, lead: 1000.0 if name == "pressure_msl" else 50.0 if "humidity" in name else 1.0)
                    for cycle in cycles}
        session = mock.Mock()
        session.get = lambda url, **options: archives["".join(url.split("/")[-5:-2]) + url.split("/")[-2][:2]].get(url)
        with next(iter(archives.values())).patch(), mock.patch.object(surface.om_archive, "recent", lambda fetch, now: ground(0.25)), \
                mock.patch.object(surface, "MeteogramSource", lambda *_: mock.Mock(_reference=reference)):
            return surface.cut("aigfs", cycles, folder, work=folder, session=session, now=NOW, emit=QUIET, sleep=lambda _: None)

    def test_the_new_dew_points_reach_the_last_lead_and_a_cycle_that_has_them_is_not_read(self):
        with tempfile.TemporaryDirectory() as folder:
            with mock.patch.object(policy, "AIGFS_LEARNED_CUTOVER", self.CYCLES[1]):
                self.assertEqual(sorted(self.cut(folder, self.CYCLES)), self.CYCLES)
            self.assertFalse(surface.dewpoint_path(folder, self.CYCLES[1]).exists())
            self.assertFalse(surface.pack_path(folder, "aigfs", self.CYCLES[0]).exists())
            found = json.loads(gzip.decompress(surface.dewpoint_path(folder, self.CYCLES[0]).read_bytes()))
            self.assertEqual((found["leads"][0], found["leads"][-1], len(found["stations"]["47108"])), (6, 360, 60))
            self.assertEqual(found["points"], {"47108": [37.5, 127.0]})
        self.assertEqual([surface.packs_held(day, NOW) for day in ("20261217", "20261218", "20261226")], [False, True, True])
        self.assertEqual([surface.packs_held("20261218", NOW + timedelta(days=more)) for more in (5, 6)], [True, False])

    def store(self, folder, storage):
        models = {}
        for number, model in enumerate(surface.MODELS):
            for cycle in self.CYCLES:
                key = r2_keys.METEOGRAM_PACK(model, cycle, "0123456789ab")
                collector.put_json(storage, key, pack(model, cycle, error=1.0 + number, leads=(0, *surface.LEADS)), job.FRESH)
                models.setdefault(model, {"cycles": {}})["cycles"][cycle] = {"stations": key}
        collector.put_json(storage, collector.INDEX_KEY, {"models": models}, job.FRESH)
        collector.put_json(storage, collector.STATIONS_KEY, {"stations": STATIONS}, job.FRESH)
        index = {"format": 1, "obs": {"asos": {}}}
        for day, value in asos_days("20261215", 12).items():
            job.put_gz(storage, job.day_key("asos", day), value)
            index["obs"]["asos"][day] = {"key": job.day_key("asos", day), "hours": 24, "complete": True, "rev": obs.ASOS_REV}
        collector.put_json(storage, job.INDEX_KEY, index, job.FRESH)

    def again(self, folder, cycle, point):
        path = surface.dewpoint_path(folder, cycle)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(json.dumps({"format": 1, "model": "aigfs", "cycle": cycle, "rev": "x", "leads": list(surface.DEWPOINT_LEADS),
            "points": {"47108": point}, "stations": {"47108": [-3.0] * len(surface.DEWPOINT_LEADS)}}).encode()))

    def test_the_daily_job_scores_the_new_dew_points_from_then_on(self):
        with tempfile.TemporaryDirectory() as folder:
            storage = collector.LocalStorage(Path(folder) / "r2")
            self.store(folder, storage)
            daily = lambda: job.Verifier(storage, now=NOW, emit=QUIET).run(("score",))
            errors = lambda: {var: {model: sum(cell[2] for cell in own[var].values()) for model, own in json.loads(gzip.decompress(
                storage.get(job.daily_key(self.DAY))))["sums"]["00"].items()} for var in ("td2m", "t2m")}
            daily()
            before, forecast = errors(), storage.get(job.forecast_key(self.DAY))
            self.assertGreater(before["td2m"]["aigfs"], 0)
            for cycle in self.CYCLES:
                self.again(folder, cycle, [37.5, 127.0])
            verifier = job.Verifier(storage, now=NOW, emit=QUIET)
            surface.score(verifier, folder, [self.DAY])
            self.assertEqual((verifier.summary["errors"], verifier.summary["scored"]), ([], [self.DAY]))
            after = errors()
            self.assertEqual(after["td2m"].pop("aigfs"), 0)
            before["td2m"].pop("aigfs")
            self.assertEqual(after, before)
            self.assertNotEqual(storage.get(job.forecast_key(self.DAY)), forecast)
            index = daily()
            self.assertEqual(errors()["td2m"]["aigfs"], 0)
            self.assertFalse(index["daily"][self.DAY]["final"])

    def test_dew_points_of_another_grid_point_are_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            storage = collector.LocalStorage(Path(folder) / "r2")
            self.store(folder, storage)
            self.again(folder, self.CYCLES[0], [37.25, 127.0])
            verifier = job.Verifier(storage, now=NOW, emit=QUIET)
            surface.score(verifier, folder, [self.DAY])
            self.assertIn("another grid point", verifier.summary["errors"][0]["detail"])
            self.assertNotIn("dewpoint", json.loads(storage.get(job.INDEX_KEY)))


class PlanTest(unittest.TestCase):
    def test_the_plan_names_every_model(self):
        self.assertEqual({item["model"] for item in backfill.plan("surface")}, {*surface.MODELS, weathernext.MODEL})
        self.assertEqual(backfill.plan("surface", ["aigfs"]), [{"model": "aigfs", "part": "1/1"}])
        with self.assertRaises(ValueError):
            backfill.plan("upper", ["weathernext"])

    def test_observations_are_asked_for_a_week_at_a_time(self):
        asked = []
        def fetch(session, key, first, last, **kwargs):
            asked.append((first, last))
            return asos_days(first, 7)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(obs, "asos_days", fetch):
            backfill.fetch_asos(None, "k", ["20261118", "20261217"], folder)
            self.assertEqual(len(asked), 6)
            self.assertEqual(len(backfill.load_observations(folder, "asos")), 37)
        def until(hour):
            def fetch(session, key, first, last, **kwargs):
                days = asos_days(first, 7)
                if "20261225" in days:
                    days["20261225"]["hours"] = {name: rows for name, rows in days["20261225"]["hours"].items() if int(name) <= hour}
                return days
            return fetch
        with tempfile.TemporaryDirectory() as folder:   # the day that has not ended yet needs its hours to 12 UTC
            with mock.patch.object(obs, "asos_days", until(12)):
                backfill.fetch_asos(None, "k", ["20261218"], folder)
            with mock.patch.object(obs, "asos_days", until(11)), tempfile.TemporaryDirectory() as other, self.assertRaises(obs.ObsError):
                backfill.fetch_asos(None, "k", ["20261218"], other)

    def test_a_silent_server_is_asked_again_and_days_at_hand_are_not_asked_for(self):
        waits, answers = [], [obs.NoAnswer("x"), obs.NoAnswer("x")]
        def fetch(session, key, first, last, **kwargs):
            if answers:
                raise answers.pop()
            return asos_days(first, 7)
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(obs, "asos_days", side_effect=fetch) as asked:
            backfill.fetch_asos(None, "k", ["20261118"], folder, sleep=waits.append)
            self.assertEqual((waits, asked.call_count), ([45, 45], 4))
            backfill.fetch_asos(None, "k", ["20261118"], folder)
            self.assertEqual(asked.call_count, 4)
            with mock.patch.object(obs, "sonde_day", side_effect=lambda s, k, day, **_: {"hours": {"00": {}}, "date": day}) as sonde:
                backfill.fetch_sondes(None, "k", ["20261118"], folder)
                backfill.fetch_sondes(None, "k", ["20261118"], folder)
            self.assertEqual(sonde.call_count, 8)

    def test_a_range_of_days_in_one_call(self):
        line = "{} 108 18  2.0   -9   -9.0  -9  1010.0 1020.5 -9 -9.0   3.5  -5.0  50.0   4.0  -9.0  -9.0  -9.0  -9.0   1.2  -9.0   3.0 -9 -9 -"
        text = "\n".join(["#START7777", *(line.format(tm) for tm in ("202612180800", "202612180900", "202612190900", "202612200900")), "#7777END"])
        with mock.patch.object(obs, "fetch_text", return_value=text) as fetch:
            days = obs.asos_days(None, "k", "20261218", "20261219")
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual({day: list(value["hours"]) for day, value in days.items()}, {"20261218": ["00"], "20261219": ["00"]})
        self.assertEqual(days["20261218"]["hours"]["00"]["108"][0], 3.5)


if __name__ == "__main__":
    unittest.main()
