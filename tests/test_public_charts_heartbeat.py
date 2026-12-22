from datetime import datetime, timedelta, timezone
import json
import tempfile
import unittest
from unittest import mock

from public_charts import r2, r2_refusals
from public_charts.heartbeat import CACHE_CONTROL, KEY, CoordinatorHeartbeat


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 15, 22, 30, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


class Client:
    def __init__(self, fail=0):
        self.puts, self.fail = [], fail

    def put(self, key, body, *, cache_control):
        if self.fail:
            self.fail -= 1
            raise r2.R2Error("R2 request failed: 500", operation="put", http_status=500)
        self.puts.append((key, json.loads(body), cache_control))


class CoordinatorHeartbeatTests(unittest.TestCase):
    def test_the_written_time_is_the_main_loop_pass_not_the_write(self):
        clock, client = Clock(), Client()
        heartbeat = CoordinatorHeartbeat(client, "49659315290", "1", wall=clock)
        clock.now += timedelta(minutes=1)
        heartbeat.beat()
        clock.now += timedelta(minutes=9)  # the loop stalls; only the writer thread is alive
        self.assertTrue(heartbeat.write())
        key, payload, cache = client.puts[-1]
        self.assertEqual((key, cache), (KEY, CACHE_CONTROL))
        self.assertEqual((payload["schema"], payload["run_id"], payload["attempt"]), (1, 49659315290, 1))
        self.assertEqual(payload["loop_at"], "2026-12-15T22:31:00+00:00")
        self.assertEqual(payload["written_at"], "2026-12-15T22:40:00+00:00")

    def test_r2_failures_are_reported_sparingly_and_never_raise(self):
        events = []
        heartbeat = CoordinatorHeartbeat(Client(fail=6), 7, 2, wall=Clock(), emit=events.append)
        for _ in range(6):
            self.assertFalse(heartbeat.write())
        self.assertEqual([event["failures"] for event in events], [1, 5])
        self.assertTrue(heartbeat.write())
        self.assertEqual(heartbeat.failures, 0)

    def test_run_identity_must_be_numeric(self):
        for run_id, attempt in (("abc", "1"), ("12", "x"), ("", "1")):
            with self.subTest(run_id=run_id, attempt=attempt), self.assertRaises(ValueError):
                CoordinatorHeartbeat(Client(), run_id, attempt)

    def test_from_env_defaults_to_the_first_attempt(self):
        env = {"GITHUB_RUN_ID": "42", "PUBLIC_CHARTS_R2_ACCOUNT_ID": "0"*32, "PUBLIC_CHARTS_R2_ACCESS_KEY_ID": "key",
               "PUBLIC_CHARTS_R2_SECRET_ACCESS_KEY": "secret", "PUBLIC_CHARTS_R2_BUCKET": "charts"}
        heartbeat = CoordinatorHeartbeat.from_env(env)
        self.assertEqual((heartbeat.run_id, heartbeat.attempt), (42, 1))

    def test_the_writer_thread_writes_at_once_and_stops_on_close(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict("os.environ", {"RUNNER_TEMP": folder}):
            client = Client()
            heartbeat = CoordinatorHeartbeat(client, 42, 1, wall=Clock(), interval=60).start()
            heartbeat.close()
            self.assertFalse(heartbeat.thread.is_alive())
            self.assertEqual(len(client.puts), 1)
            # A refusal of a run shorter than the interval still reaches the stall alert.
            heartbeat = CoordinatorHeartbeat(client, 42, 1, wall=Clock(), interval=60).start()
            r2_refusals.note_reason("charts/ecmwf01", "rule")
            heartbeat.close()
            self.assertEqual(len(client.puts), 3)

    def test_r2_accepts_the_heartbeat_key(self):
        self.assertTrue(r2.KEY_PATTERN.fullmatch(KEY))
        self.assertTrue(r2.KEY_PATTERN.fullmatch("status/releases.json"))
        self.assertFalse(r2.KEY_PATTERN.fullmatch("status/other.json"))


if __name__ == "__main__":
    unittest.main()
