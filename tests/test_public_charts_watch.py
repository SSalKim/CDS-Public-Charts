from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from public_charts import policy, r2, r2_keys, r2_refusals, watch_targets
from public_charts.heartbeat import CoordinatorHeartbeat

NOW = datetime(2026, 12, 22, 9, 30, tzinfo=timezone.utc)


class Response:
    def __init__(self, status):
        self.status_code, self.content, self.headers = status, b"", {}


def client(statuses):
    session = mock.Mock()
    session.request.side_effect = [Response(status) for status in statuses]
    return r2.R2Client("0" * 32, "key", "secret", "charts", session=session, sleep=lambda seconds: None)


class RunnerFile(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = mock.patch.dict("os.environ", {"RUNNER_TEMP": folder.name})
        patcher.start()
        self.addCleanup(patcher.stop)


class RefusalTests(RunnerFile):
    def test_a_key_outside_the_rules_is_noted_on_put_and_on_the_read_before_it(self):
        target = client([])
        with self.assertRaises(r2.R2Error):
            target.put("status/unlisted.json", b"{}", cache_control="no-store")
        with self.assertRaises(r2.R2Error):   # schedule_history and grib_stage read before they write
            target.get("stage/unlisted/gfs/2026122200/f006.npz")
        self.assertEqual({(item["family"], item["reason"], item["count"]) for item in r2_refusals.summary()},
                         {("status/unlisted.json", "rule", 1), ("stage/unlisted", "rule", 1)})

    def test_a_key_refused_while_it_is_built_is_noted_too(self):
        with self.assertRaises(r2.R2Error):
            r2_keys.VERIFY_OBS("unlisted", "20261222")
        self.assertEqual([(item["family"], item["reason"]) for item in r2_refusals.summary()], [("verify/obs", "rule")])

    def test_a_refusing_bucket_counts_at_once_and_a_passing_fault_only_when_it_repeats(self):
        with self.assertRaises(r2.R2Error):
            client([403]).put("status/coordinator.json", b"{}", cache_control="no-store")
        for _ in range(2):
            with self.assertRaises(r2.R2Error):
                client([503] * 3).put("manifest/index.json", b"{}", cache_control="no-store")
        self.assertEqual([item["reason"] for item in r2_refusals.summary()], ["http 403"])
        with self.assertRaises(r2.R2Error):
            client([503] * 3).put("manifest/index.json", b"{}", cache_control="no-store")
        self.assertEqual([(item["reason"], item["count"]) for item in r2_refusals.summary()],
                         [("http 503", 3), ("http 403", 1)])

    def test_success_and_a_missing_object_are_not_refusals(self):
        client([200]).put("status/coordinator.json", b"{}", cache_control="no-store")
        self.assertIsNone(client([404]).get("status/coordinator.json"))
        self.assertEqual(r2_refusals.summary(), [])

    def test_mark_sets_and_clears_the_field(self):
        r2_refusals.note("status/x.json", r2.R2Error("Unexpected R2 object key"))
        self.assertEqual(len(r2_refusals.mark({})["refused"]), 1)
        r2_refusals.path().unlink()
        self.assertEqual(r2_refusals.mark({"refused": [1], "format": 1}), {"format": 1})

    def test_noting_never_raises_and_a_half_written_line_is_skipped(self):
        r2_refusals.note("status/x.json", r2.R2Error("Unexpected R2 object key"), file=Path("/nonexistent/x"))
        r2_refusals.path().write_text('{"family": "a", "reason": "rule", "at": "2026"}\n{"fam', encoding="utf-8")
        self.assertEqual([item["family"] for item in r2_refusals.summary()], ["a"])


class DueTests(RunnerFile):
    def test_every_produced_cycle_of_the_last_30_hours_has_limits_and_its_full_count(self):
        items = {item["run"]: item for item in watch_targets.due(NOW)}
        self.assertIn("gfs/2026122106", items)
        self.assertNotIn("gfs/2026122100", items)
        self.assertNotIn("cmc/2026122106", items)
        # Counts of complete runs in manifest/index.json on 2026-12-21.
        for run, count in (("aifs/2026122200", 936), ("cmc/2026122200", 1032), ("ecmwf/2026122200", 240),
                           ("ecmwf/2026122206", 840), ("gfs/2026122200", 1272), ("icon/2026122200", 912),
                           ("icon/2026122206", 792), ("ukmo/2026122200", 188), ("ukmo/2026122206", 576)):
            self.assertEqual(items[run]["count"], count, run)
        self.assertEqual(items["gfs/2026122200"]["first_by"], "2026-12-22T04:20+00:00")
        self.assertEqual([run for run in items if run.startswith("ingest/")], ["ingest/2026122200", "ingest/2026122112"])

    def test_a_cycle_left_to_the_open_data_has_later_limits_and_no_ingest(self):
        items = {item["run"]: item for item in watch_targets.due(datetime(2026, 12, 27, 6, tzinfo=timezone.utc))}
        self.assertEqual(items["ecmwf/2026122612"]["complete_by"], "2026-12-27T01:00+00:00")
        self.assertEqual(items["ecmwf/2026122700"]["complete_by"], "2026-12-27T08:40+00:00")
        self.assertEqual([run for run in items if run.startswith("ingest/")], ["ingest/2026122700", "ingest/2026122600"])

    def test_every_model_cycle_has_ordered_limits_after_its_source_check(self):
        for model in policy.RETENTION:
            for hour in (0, 6, 12, 18):
                cycle = f"20261222{hour:02}"
                if policy.supports_cycle(model, cycle):
                    first, complete = watch_targets.LIMITS[model, hour % 12]
                    self.assertLess(first, complete)
                    self.assertGreater(timedelta(minutes=first), policy.source_check_delay(model))


class HeartbeatTests(RunnerFile):
    def beat(self, extra):
        puts, events = [], []
        target = mock.Mock(put=lambda key, body, **options: puts.append(json.loads(body)))
        beat = CoordinatorHeartbeat(target, 42, 1, wall=lambda: NOW, emit=events.append, extra=extra)
        self.assertTrue(beat.write())
        return puts[0], events

    def test_the_heartbeat_carries_the_due_list_and_refusals(self):
        r2_refusals.note("status/x.json", r2.R2Error("Unexpected R2 object key"))
        payload, _ = self.beat(watch_targets.fields)
        self.assertEqual((payload["run_id"], payload["schema"]), (42, 1))
        self.assertTrue(payload["due"])
        self.assertEqual(payload["refused"][0]["family"], "status/x.json")

    def test_a_broken_extra_never_costs_the_heartbeat(self):
        payload, events = self.beat(mock.Mock(side_effect=KeyError("x")))
        self.assertEqual(payload["loop_at"], NOW.isoformat())
        self.assertEqual(events[0]["event"], "coordinator_heartbeat_extra_failed")


if __name__ == "__main__":
    unittest.main()
