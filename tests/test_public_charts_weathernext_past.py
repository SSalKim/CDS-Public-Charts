import json
import unittest
from datetime import datetime, timezone
from unittest import mock

import numpy as np

from public_charts import r2_keys, weathernext_past as past, weathernext_upper
from public_charts.verify import upper as verify_upper

NOW = datetime(2026, 12, 26, 3, tzinfo=timezone.utc)
COST = {"task_seconds": 500, "objects": 7168, "bytes": 400_000, "usd": .014}


class Storage:
    def __init__(self):
        self.objects = {}

    def get(self, key, **options):
        return self.objects.get(key)

    def put(self, key, body, **options):
        self.objects[key] = body

    def delete(self, key):
        self.objects.pop(key, None)


class Bucket:
    """Every object of every member, except the ones of ``gone`` runs."""

    def __init__(self, gone=()):
        self.gone = gone

    def list(self, folder, delimiter="/"):
        if any(cycle in folder for cycle in self.gone):
            return [], []
        return [], [(f"{folder}{lead // 6 - 1}/{level}/0/0", 1, "") for lead in past.LEADS for level in range(13)]


class PastTest(unittest.TestCase):
    def setUp(self):
        self.storage, self.events, self.cloud = Storage(), [], mock.Mock()
        self.cloud.prepare.return_value = "jobs/ready"

    def paid(self, cloud, storage, cycle, commit, leads, emit, **options):
        self.assertEqual((options["name"], options["verify"]), ("jobs/ready", True))
        latitude, longitude = weathernext_upper.area(12, True)[2:]
        shape = (len(latitude), len(longitude))
        fields = {"temperature_850": np.full(shape, 275.), "temperature_700": np.full(shape, 265.), "specific_humidity_700": np.full(shape, .002),
                  "geopotential_500": np.full(shape, 54000.), **{f"wind_{part}_{level}": np.full(shape, 5.) for part in "uv" for level in (850, 300)}}
        for lead in leads:
            storage.put(options["key"](past.MODEL, cycle, lead), weathernext_upper.pack(fields, latitude, longitude, {"lead": lead}))
        return dict(COST)

    def run_past(self, cycles, run=None, gone=(), **options):
        with mock.patch.object(past.weathernext_cloud, "run", side_effect=run or self.paid) as called:
            status = past.run(self.cloud, self.storage, Bucket(gone), cycles, "abc", self.events.append, now=NOW, **options)
        return status, called

    def test_the_daily_job_leaves_packs_of_the_last_month(self):
        from datetime import datetime, timedelta, timezone
        from public_charts import weathernext_daily
        now, deleted = datetime(2026, 12, 26, 3, tzinfo=timezone.utc), []
        storage = type("Storage", (), {"delete": lambda self, key: deleted.append(key)})()
        weathernext_daily.expire(storage, {"cycles": {}}, now)
        self.assertEqual(len(deleted), 8)
        kept = (now - timedelta(days=40)).strftime("%Y%m%d%H")
        self.assertLess(max(key.split("/")[-1][:10] for key in deleted), kept)

    def test_a_dry_run_only_looks(self):
        status, called = self.run_past(["2026111800", "2026111812"], gone=("20261118_12",))
        self.assertEqual((status, called.call_count, self.storage.objects), (0, 0, {}))
        self.assertEqual((self.events[0]["whole"], list(self.events[0]["gaps"])), (1, ["2026111812"]))
        self.cloud.prepare.assert_not_called()

    def test_packs_and_use(self):
        held = r2_keys.STATE_GUEST_UPPER(past.MODEL, "2026122200")
        self.storage.objects[held] = b"daily"
        usage = r2_keys.STATE_CHART_USAGE(past.MODEL)
        self.storage.objects[usage] = json.dumps({"2026-12": {"2026122200": {"tries": 1, **COST}}}).encode()
        status, called = self.run_past(["2026112000", "2026112012", "2026122200"], dry_run=False)
        self.assertEqual((status, called.call_count), (0, 2))
        self.assertEqual(self.storage.objects[held], b"daily")
        pack = verify_upper.UpperPack.decode(self.storage.objects.pop(r2_keys.STATE_GUEST_UPPER(past.MODEL, "2026112000")))
        self.assertEqual((pack.leads, pack.filled()), (list(range(12, 169, 12)),) * 2)
        self.assertAlmostEqual(pack.at("t850", 12, 37., 127.), 1.85, places=2)
        month = json.loads(self.storage.objects[usage])["2026-12"]
        self.assertEqual(month["past"], {"tries": 2, "task_seconds": 1000, "objects": 14336, "bytes": 800_000})
        self.assertIn("2026122200", month)
        self.assertFalse([key for key in self.storage.objects if key.endswith(".npz")])     # the leads are gone again

    def test_the_month_has_a_limit(self):
        self.storage.objects[r2_keys.STATE_CHART_USAGE(past.MODEL)] = json.dumps(
            {"2026-12": {"a": {"tries": 1, "task_seconds": 464_500, "objects": 0, "bytes": 0}}}).encode()
        status, called = self.run_past(["2026112000"], dry_run=False)
        self.assertEqual((status, called.call_count), (1, 0))
        self.assertIn("limit", self.events[1]["detail"])

    def test_failures_stop_the_rest(self):
        with mock.patch.object(past, "AT_ONCE", 1):
            status, called = self.run_past([f"202611{day}00" for day in range(18, 28)], run=SystemExit("The averages are incomplete"), dry_run=False)
        self.assertEqual((status, called.call_count), (1, past.STOP_AFTER))

    def test_cycles(self):
        self.assertEqual(past.cycles_between("2026111800", "2026111900"), ["2026111800", "2026111812", "2026111900"])
        for wrong in (("2026111806", "2026111900"), ("2026111900", "2026111800"), ("", "")):
            with self.assertRaises(SystemExit):
                past.cycles_between(*wrong)


if __name__ == "__main__":
    unittest.main()
