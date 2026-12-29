import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import itertools
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

from public_charts import r2_keys, weathernext_charts, weathernext_cloud, weathernext_daily as daily, weathernext_upper
from public_charts.meteogram import weathernext
from public_charts.verify import upper

NOW = datetime(2026, 12, 23, 20, tzinfo=timezone.utc)
NAMES = ("temperature_850", "temperature_700", "specific_humidity_700", "geopotential_500", "wind_u_850", "wind_v_850",
         "wind_u_300", "wind_v_300", "temperature_925", "wind_u_925", "wind_v_925")
FIELDS = weathernext_upper.pack({name: np.full((21, 29), {"t": 260., "s": .001, "g": 54000., "w": 10.}[name[0]]) for name in NAMES},
                                np.arange(31, 41.1, .5), np.arange(121, 135.1, .5), {"lead": 6})


def add_upper(private, cycle, leads):
    """The surface job has stored the run: weathernext.add_upper itself is tested with that job."""
    for lead, latitude, longitude, fields in leads:
        assert latitude[0] <= 33 and latitude[-1] >= 38.7 and longitude[0] <= 124.5 and longitude[-1] >= 132
        assert all(values.shape == (len(latitude), len(longitude)) for values in fields.values())
        GUIDANCE.append((cycle, lead, sorted(fields), round(float(fields["t850"].max()), 2)))
    return True


GUIDANCE = []
INDEX, USAGE = r2_keys.STATE_CHART_INDEX("weathernext"), r2_keys.STATE_CHART_USAGE("weathernext")


class Storage:
    def __init__(self):
        self.objects, self.puts = {}, []

    def get(self, key, **options):
        return self.objects.get(r2_keys.check(key))

    def put(self, key, body, *, cache_control, **options):
        assert cache_control.startswith("private")
        self.objects[r2_keys.check(key)] = body
        self.puts.append(key)

    def delete(self, key):
        self.objects.pop(r2_keys.check(key), None)

    def json(self, key):
        return json.loads(self.objects[key])


class Bucket:
    def __init__(self, missing=()):
        self.missing, self.asked = missing, []

    def list(self, prefix, delimiter="/", limit=20000):
        self.asked.append(prefix)
        depth = prefix.partition("/c/")[2].count("/")
        names = [prefix + "0"]
        if depth == 1:       # a member's folder: lead/level/latitude/longitude
            names = [f"{prefix}{lead}/{level}/0/0" for lead in range(40) for level in range(13)]
        elif depth == 3:
            names = [prefix + "0/0"]
        return [], [(name, 1, "") for name in names if not any(part in name for part in self.missing)]


def paid(cloud, storage, cycle, commit, leads, emit, *, tasks):
    for lead in leads:
        storage.objects[r2_keys.STATE_CHART_FIELDS("weathernext", cycle, lead)] = FIELDS
    return {"task_seconds": 3800, "objects": daily.planned(leads)["objects"], "bytes": len(leads) * 8_000_000}


def frames(storage, store, ground, cycle, leads, emit, *, keep=None):
    for lead in leads:
        if lead % 6:
            keep(lead, weathernext_upper.unpack(FIELDS)[0])
        yield lead, None, None, None


def draw_lead(cycle, lead, asia, korea, totals, folder, note):
    assert note == "Data sourced from Google DeepMind"
    names = [f"weathernext_{cycle}_{lead:03}_{chart}.webp" for chart in ("gph500_asia", "acptot_hkor")]
    for name in names:
        (Path(folder) / name).write_bytes(name.encode())
    return names


class DailyTest(unittest.TestCase):
    def setUp(self):
        self.storage, self.events, self.members = Storage(), [], Bucket()
        GUIDANCE.clear()
        self.paid = mock.Mock(side_effect=paid)
        for target, name, value in ((weathernext_cloud, "run", self.paid), (weathernext_charts, "lead_fields", frames),
                                    (weathernext_charts, "draw_lead", draw_lead), (weathernext, "add_upper", add_upper),
                                    (weathernext, "Store", lambda bucket, cycle: SimpleNamespace(bucket=bucket, root=f"{cycle}/"))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def run_daily(self, now=NOW, statistics=None, **options):
        with ThreadPoolExecutor(2) as pool:
            return daily.run(None, self.storage, self.members, statistics or Bucket(), lambda: "terrain", "abc",
                             self.events.append, now=now, pool=pool, **options)

    def names(self):
        return [event["event"] for event in self.events]

    def test_leads_end_at_240(self):
        self.assertEqual((daily.daily_leads()[0], daily.daily_leads()[-1], len(daily.daily_leads())), (6, 240, 28))
        self.assertEqual(sorted(daily.averaged_leads()), list(range(6, 241, 6)))        # the model's own interval

    def test_only_recent_00_and_12(self):
        self.assertEqual(daily.candidate_cycles(NOW), ["2026122312", "2026122300"])
        self.assertEqual(daily.candidate_cycles(NOW.replace(hour=21)), ["2026122312"])

    def test_each_run_is_paid_and_drawn_once(self):
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual([call.args[2] for call in self.paid.call_args_list], ["2026122312", "2026122300"])
        entry = self.storage.json(INDEX)["cycles"]["2026122312"]
        self.assertTrue(entry["complete"])
        self.assertEqual(len(entry["charts"]), 28)
        self.assertEqual(entry["charts"]["6"], ["gph500_asia", "acptot_hkor"])
        self.assertIn("state/charts/weathernext/2026122312/240_acptot_hkor.webp", self.storage.objects)
        pack = upper.UpperPack.decode(self.storage.objects["state/verify/upper/weathernext/2026122312.bin.gz"])
        self.assertEqual((pack.filled()[0], pack.filled()[-1], len(pack.filled())), (12, 240, 20))
        self.assertAlmostEqual(pack.at("z500", 24, 37.1, 127.), 54000 / 9.80665, delta=1)
        self.assertEqual(self.storage.json(USAGE)["2026-12"]["2026122312"]["task_seconds"], 3800)
        self.run_daily()
        self.assertEqual(self.paid.call_count, 2)

    def test_new_runs_store_full_names_and_expire_by_them(self):
        now = NOW + timedelta(days=1)
        self.assertEqual(self.run_daily(now=now, cycles=["2026122412"]), 0)
        names = self.storage.json(INDEX)["cycles"]["2026122412"]["charts"]["6"]
        self.assertRegex(names[1], r"\Awn3_hkor_acptot_s006_2026122412_[a-f0-9]{16}\Z")
        images = [key for key in self.storage.objects if key.endswith(".webp")]
        self.assertIn(f"state/charts/weathernext/2026122412/{names[1]}.webp", images)
        self.assertEqual(len(images), 56)
        self.run_daily(now=now + timedelta(days=9), cycles=["2026122412"])
        self.assertFalse([key for key in self.storage.objects if key.endswith(".webp")])

    def test_waits_for_missing_data_without_paying(self):
        self.members.missing = ("specific_humidity/c/63/39/",)
        self.assertEqual(self.run_daily(), 0)
        self.members.missing = ("temperature/c/31/2/9/",)       # one object of a member in the middle: 700 hPa, +18 h
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.names(), ["charts_waiting"] * 4)
        self.assertEqual(self.events[-1]["detail"], "temperature of member 31 is missing 1 objects")
        self.paid.assert_not_called()
        self.assertEqual(self.storage.objects, {})

    def test_averages_do_not_wait_for_the_statistics(self):
        late = Bucket(["total_precipitation_1hr_mean/c/239/"])
        options = {"cycles": ["2026122312"]}
        self.assertEqual([self.run_daily(statistics=late, **options) for _ in range(2)], [0, 0])
        self.paid.assert_called_once()
        self.assertEqual(self.storage.json(INDEX)["cycles"]["2026122312"], {"charts": {}, "upper": True, "averages": True})
        listed = len(self.members.asked)
        self.assertEqual(self.run_daily(**options), 0)
        self.assertTrue(self.storage.json(INDEX)["cycles"]["2026122312"]["complete"])
        self.paid.assert_called_once()
        self.assertEqual(len(self.members.asked), listed)       # nothing of the paid bucket is asked again

    def test_a_failed_run_counts_and_is_tried_three_times(self):
        self.paid.side_effect = SystemExit("The averages are incomplete")
        cycles = ["2026122312"]
        self.assertEqual([self.run_daily(cycles=cycles) for _ in range(4)], [1, 1, 1, 0])
        self.assertEqual(self.paid.call_count, 3)
        used = self.storage.json(USAGE)["2026-12"]["2026122312"]
        self.assertEqual((used["tries"], used["objects"]), (3, 3 * daily.planned(daily.averaged_leads())["objects"]))
        self.assertEqual(self.names()[-1], "charts_not_paid")

    def test_pays_only_for_missing_leads(self):
        for lead in daily.daily_leads()[:20]:
            self.storage.objects[r2_keys.STATE_CHART_FIELDS("weathernext", "2026122312", lead)] = FIELDS
        self.run_daily(cycles=["2026122312"])
        self.assertEqual(self.paid.call_args.args[4], daily.averaged_leads()[20:])

    def test_the_month_has_a_limit(self):
        run = {"tries": 1, "task_seconds": 4300, "objects": daily.planned(daily.averaged_leads())["objects"], "bytes": 28 * 8_000_000}
        month = {f"202612{day:02}{hour}": run for day in range(1, 32) for hour in ("00", "12")}
        self.assertLess(weathernext_cloud.month_cost(list(month.values())), 4)        # a whole month fits
        run["objects"] *= 3
        self.storage.objects[USAGE] = json.dumps({"2026-12": month}).encode()
        self.assertEqual(self.run_daily(cycles=["2026122312"]), 0)
        self.paid.assert_not_called()
        self.assertEqual(self.names(), ["charts_not_paid"])

    def test_drawing_continues_where_it_stopped(self):
        def broken(cycle, lead, *rest):
            if lead == 36:
                raise RuntimeError("detail that may not be printed")
            return draw_lead(cycle, lead, *rest)
        with mock.patch.object(weathernext_charts, "draw_lead", broken):
            self.assertEqual(self.run_daily(cycles=["2026122312"]), 1)
        self.assertEqual(list(self.storage.json(INDEX)["cycles"]["2026122312"]["charts"]), ["6", "12", "18", "24", "30"])
        self.assertNotIn("printed", json.dumps(self.events))
        self.assertEqual(self.run_daily(cycles=["2026122312"]), 0)
        self.assertEqual(self.paid.call_count, 1)
        self.assertEqual(self.storage.puts.count("state/charts/weathernext/2026122312/006_gph500_asia.webp"), 1)

    def test_the_index_keeps_when_a_run_was_first_and_fully_listed(self):
        start = datetime(2026, 12, 23, 20, 5, tzinfo=timezone.utc)
        minutes = itertools.count()
        wall = lambda: start + timedelta(minutes=next(minutes))
        def broken(cycle, lead, *rest):
            if lead == 36:
                raise RuntimeError("stop")
            return draw_lead(cycle, lead, *rest)
        with mock.patch.object(weathernext_charts, "draw_lead", broken):
            self.run_daily(cycles=["2026122312"], wall=wall)
        entry = self.storage.json(INDEX)["cycles"]["2026122312"]
        self.assertEqual((entry["first_at"], entry.get("last_at")), ("2026-12-23T20:05:00+00:00", None))
        with mock.patch.object(daily, "INDEX_SECONDS", 0):      # the index is written after every lead
            self.run_daily(cycles=["2026122312"], wall=wall)
        entry = self.storage.json(INDEX)["cycles"]["2026122312"]
        self.assertEqual((entry["first_at"], entry["last_at"]), ("2026-12-23T20:05:00+00:00", "2026-12-23T20:29:00+00:00"))
        stored = self.storage.objects[INDEX]
        self.run_daily(cycles=["2026122312"], wall=wall)        # a finished run is left alone
        self.assertEqual(self.storage.objects[INDEX], stored)

    def test_the_times_stay_in_the_private_bucket(self):
        self.run_daily(cycles=["2026122312"])
        self.assertFalse([key for key in self.storage.puts if not key.startswith("state/")])

    def test_a_run_that_was_finished_before_gets_no_made_up_times(self):
        old = {"charts": {"6": ["gph500_asia"]}, "upper": True, "complete": True, "guidance": True}
        self.storage.objects[INDEX] = json.dumps({"cycles": {"2026122300": old}}).encode()
        self.run_daily()
        cycles = self.storage.json(INDEX)["cycles"]
        self.assertEqual(cycles["2026122300"], old)
        self.assertIn("last_at", cycles["2026122312"])

    def test_the_guidance_gets_every_six_hours_once_the_surface_is_stored(self):
        with mock.patch.object(weathernext, "add_upper", lambda *arguments: False):
            self.assertEqual(self.run_daily(cycles=["2026122312"]), 0)
        entry = lambda: self.storage.json(INDEX)["cycles"]["2026122312"]
        self.assertEqual((entry()["complete"], entry().get("guidance"), self.names()[-1]), (True, None, "guidance_upper_waiting"))
        self.assertTrue([key for key in self.storage.objects if key.endswith(".npz")])      # kept for the next pass
        self.run_daily(cycles=["2026122312"])
        self.assertTrue(entry()["guidance"])
        self.assertEqual([lead for _, lead, *_ in GUIDANCE], list(range(6, 241, 6)))
        self.assertEqual(GUIDANCE[0][2:], (sorted(daily.UPPER_NAMES), -13.15))
        self.run_daily(cycles=["2026122312"])
        self.assertEqual((len(GUIDANCE), self.paid.call_count), (40, 1))

    def test_the_averages_stay_two_days_for_another_drawing(self):
        self.run_daily(cycles=["2026122312"])
        fields = lambda: [key for key in self.storage.objects if key.endswith(".npz")]
        self.assertEqual(len(fields()), 40)
        with mock.patch.object(daily, "candidate_cycles", lambda now: []):
            self.run_daily(now=datetime(2026, 12, 25, 11, tzinfo=timezone.utc))
            self.assertEqual(len(fields()), 40)
            self.run_daily(now=datetime(2026, 12, 25, 13, tzinfo=timezone.utc))
        self.assertEqual(fields(), [])
        self.assertNotIn("averages", self.storage.json(INDEX)["cycles"]["2026122312"])

    def test_the_hours_between_are_drawn_and_given_to_the_guidance_but_not_paid(self):
        now, cycle = datetime(2026, 12, 30, 8, tzinfo=timezone.utc), "2026123000"
        self.assertEqual(self.run_daily(now=now, cycles=[cycle]), 0)
        self.assertEqual(sorted(self.paid.call_args.args[4]), list(range(6, 241, 6)))
        drawn = [int(lead) for lead in self.storage.json(INDEX)["cycles"][cycle]["charts"]]
        self.assertEqual(drawn, [*range(6, 85, 3), 90, 96, *range(108, 241, 12)])
        self.assertEqual([lead for _, lead, *_ in GUIDANCE], sorted({*range(6, 85, 3), *range(90, 241, 6)}))
        self.assertEqual(GUIDANCE[1][2:], GUIDANCE[0][2:])
        self.run_daily(now=now + timedelta(days=9), cycles=[cycle])
        self.assertFalse([key for key in self.storage.objects if f"/{cycle}/" in key and "charts" in key])

    def test_a_run_averaged_at_the_chart_leads_only_still_gets_its_guidance(self):
        with mock.patch.object(weathernext, "add_upper", lambda *arguments: False):
            self.run_daily(cycles=["2026122312"])
        for lead in daily.guidance_only_leads():
            self.storage.delete(r2_keys.STATE_CHART_FIELDS("weathernext", "2026122312", lead))
        self.assertEqual(self.run_daily(cycles=["2026122312"]), 0)
        self.assertEqual([lead for _, lead, *_ in GUIDANCE], daily.daily_leads())

    def test_a_run_whose_averages_are_gone_gives_the_guidance_the_verification_levels(self):
        self.run_daily(cycles=["2026122312"])
        daily.delete_fields(self.storage, "2026122312")
        index = self.storage.json(INDEX)
        del index["cycles"]["2026122312"]["guidance"]
        self.storage.objects[INDEX] = json.dumps(index).encode()
        GUIDANCE.clear()
        self.run_daily(cycles=["2026122312"])
        self.assertEqual([lead for _, lead, *_ in GUIDANCE], list(range(12, 241, 12)))
        self.assertEqual(GUIDANCE[0][2:], (["t700", "t850", "u850", "v850", "z500"], -13.15))

    def test_a_failure_in_a_drawing_process_says_where_but_not_what(self):
        def broken(*arguments):
            raise KeyError("value 271.3")
        with mock.patch.object(weathernext_charts, "draw_lead", broken):
            self.assertEqual(self.run_daily(cycles=["2026122312"]), 1)
        failure = next(event for event in self.events if event["event"] == "charts_failed")
        self.assertEqual((failure["error"], failure["detail"]), ("KeyError", ""))
        self.assertTrue(any(place.endswith(" broken") for place in failure["at"]))
        self.assertNotIn("271.3", json.dumps(self.events))

    def test_old_runs_go(self):
        self.run_daily(cycles=["2026122312"])
        self.run_daily(now=datetime(2026, 12, 31, 13, tzinfo=timezone.utc), cycles=["2026123100"])
        self.assertEqual(list(self.storage.json(INDEX)["cycles"]), ["2026123100"])
        self.assertFalse([key for key in self.storage.objects if "2026122312/" in key])
        self.assertIn("state/verify/upper/weathernext/2026122312.bin.gz", self.storage.objects)     # still being scored
        self.run_daily(now=datetime(2027, 2, 8, 8, tzinfo=timezone.utc), cycles=["2027020800"])
        self.assertNotIn("state/verify/upper/weathernext/2026122312.bin.gz", self.storage.objects)


if __name__ == "__main__":
    unittest.main()
