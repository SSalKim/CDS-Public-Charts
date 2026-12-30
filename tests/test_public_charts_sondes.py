"""Radiosondes of the weekly guidance, read before the verification (12-31, user)."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from public_charts import r2_keys
from public_charts.meteogram import sondes
from public_charts.verify import obs

NINE = (102, 104, 135, 138, 155, 169, 186, 230, 269)


def at(hour, minute=0, day=30):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


def ascent(t=0.0):
    return [{"p": float(p), "z": z, "t": t, "td": t - 5, "rh": None, "wd": 270.0, "ws": 10.0, "lat": 37.0, "lon": 127.0}
            for p, z in ((1000, 100.0), (925, 780.0), (850, 1500.0), (700, 3000.0), (500, 5600.0), (300, 9200.0), (200, 11800.0), (100, 16000.0))]


class Memory(dict):
    writes = 0

    def put(self, key, body, **_):
        self[key] = body
        self.writes += 1


class SondesTest(unittest.TestCase):
    def made(self, storage=None, now=at(12, 20)):
        return sondes.Sondes(Memory() if storage is None else storage, None, ["k"], now=now, emit=lambda event: None)

    def look(self, job, ascents, day="20261230"):
        with mock.patch.object(obs, "sonde_ascents", return_value=ascents):
            job.look(day)

    def test_every_hour_and_925_for_the_guidance_and_the_scored_part_for_the_verification(self):
        job = self.made()
        self.look(job, {(138, at(0, 45)): ascent(), (102, at(5, 19)): ascent(), (102, at(11, 19)): ascent(-3.0), (191, at(11, 19)): ascent()})
        stored = sondes._read(job.storage, sondes.KEY)
        self.assertEqual({stn: list(rows) for stn, rows in stored["stations"].items()}, {"102": ["2026123006", "2026123012"], "138": ["2026123000"]})
        self.assertEqual(stored["stations"]["102"]["2026123012"]["925"], [-3.0, 780.0, 10.0, 0.0])
        handed = sondes._read(job.storage, r2_keys.VERIFY_OBS("sonde", "20261230"))
        self.assertEqual({hour: list(rows) for hour, rows in handed["hours"].items()}, {"12": ["102", "191"]})   # 138 left too late
        self.assertEqual(list(handed["hours"]["12"]["102"]), ["850", "700", "500", "300", "200"])
        writes = job.storage.writes
        self.look(job, {(102, at(11, 19)): ascent(-3.0)})
        self.assertEqual(job.storage.writes, writes)      # nothing new, and nothing is lost by a shorter answer

    def test_looks_every_few_minutes_until_the_nine_are_in(self):
        job = self.made(now=at(12, 2))
        job.record["days"] = [f"{at(0) - timedelta(days=back):%Y%m%d}" for back in range(1, sondes.KEEP_DAYS)]
        self.assertIsNone(job.due())
        job.fixed_now = at(12, 6)
        self.assertEqual(job.due(), "20261230")
        self.look(job, {(stn, at(11, 19)): ascent() for stn in NINE[1:]})
        job.fixed_now = at(12, 8)
        self.assertIsNone(job.due())
        job.fixed_now = at(12, 9)
        self.assertEqual(job.due(), "20261230")
        self.look(job, {(stn, at(11, 19)): ascent() for stn in NINE})
        job.fixed_now = at(12, 30)
        self.assertIsNone(job.due())

    def test_special_ascents_are_expected_after_a_day_with_some(self):
        job = self.made(now=at(6, 10))
        job.record["days"] = [f"{at(0) - timedelta(days=back):%Y%m%d}" for back in range(1, sondes.KEEP_DAYS)]
        self.assertIsNone(job.due())
        job.fixed_now = at(6, 20)
        self.assertEqual(job.due(), "20261230")          # none so far: every ten minutes, one may come
        job.record["stations"] = {"104": {"2026122918": {}}}
        self.assertEqual(job.missing(at(6)), {"104"})
        job.record["stations"]["104"]["2026123006"] = {}
        self.assertIsNone(job.due())

    def test_a_day_is_read_once_more_when_it_is_over(self):
        job = self.made(now=at(23, 50))
        job.record["days"] = [f"{at(0) - timedelta(days=back):%Y%m%d}" for back in range(1, sondes.KEEP_DAYS)]
        self.assertIsNone(job.due())
        job.fixed_now = at(0, 1, day=31)
        self.assertEqual(job.due(), "20261230")
        self.look(job, {(102, at(11, 19)): ascent()})
        self.assertIn("20261230", job.record["days"])
        self.assertIsNone(job.due())

    def test_the_verdicts_of_the_verification_are_copied(self):
        storage = Memory({r2_keys.VERIFY_INDEX: json.dumps({"obs": {"sonde": {"20261230": {"faults": {"12/102": ["mass"]}}}}}).encode()})
        job = self.made(storage)
        job.publish()
        self.assertEqual(sondes._read(storage, sondes.KEY)["faults"], {"2026123012": {"102": ["mass"]}})

    def test_a_failure_stays_beside_the_collection(self):
        events = []
        with mock.patch.object(obs, "sonde_ascents", side_effect=ValueError("x")), \
                sondes.Watch(Memory(), ["k"], emit=events.append, pause=0.01) as watch:
            watch.stop.wait(0.05)
        self.assertFalse(watch.thread.is_alive())
        self.assertIn("guidance_sondes_failed", {event["event"] for event in events})
        with sondes.Watch(Memory(), []) as watch:
            self.assertFalse(watch.thread.is_alive())


if __name__ == "__main__":
    unittest.main()
