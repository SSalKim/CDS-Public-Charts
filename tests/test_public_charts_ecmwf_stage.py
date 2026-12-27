import contextlib
import dataclasses
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

import numpy as np

from public_charts import apihub_ecmwf, ecmwf_stage as stage
from public_charts import sources as base
from public_charts.meteogram import collector, ecmwf_ingest, ecmwf_kma, sources as mg
from test_public_charts_meteogram import KmaEcmwfTest, kma_ecmwf_file

CYCLE = "2026121312"


def decoded(value, shape=(5, 6)):
    lat, lon = np.linspace(31.0, 41.0, shape[0]), np.linspace(122.0, 134.5, shape[1])
    return base.Decoded(np.full(shape, value, dtype=np.float32), lat, lon, {"startStep": np.int64(3)})


class FakeFiles:
    def __init__(self, work, ready_until=360):
        self.work, self.ready_until, self.calls = work, ready_until, []
        self.nhem_calls, self.nhem_answer = [], None   # an exception to raise, or None for a file

    def get(self, cycle, lead, grid="asia"):
        if grid == "nhem":
            self.nhem_calls.append(lead)
            if self.nhem_answer is not None:
                raise self.nhem_answer
            path = f"{self.work}/nhem{lead}.gb1"
            open(path, "wb").close()
            return path
        self.calls.append(lead)
        if lead > self.ready_until:
            raise base.NotReady("not yet")
        path = f"{self.work}/{lead}.gb1"
        kma_ecmwf_file(path, lead)
        return path


class StageFormatTest(unittest.TestCase):
    def test_pack_round_trip_and_crop(self):
        wide = base.Decoded(np.arange(21 * 31, dtype=np.float64).reshape(21, 31), np.linspace(30, 42, 21),
                            np.linspace(120, 136, 31), {"startStep": np.int64(90)})
        cut = stage.crop({"t": wide})["t"]
        self.assertEqual(cut.values.dtype, np.float32)
        self.assertGreaterEqual(cut.latitude.min(), 31.0 - 1e-6)
        self.assertLessEqual(cut.longitude.max(), 134.5 + 1e-6)
        back = stage.unpack(stage.pack({"t": cut}, CYCLE, 93), CYCLE, 93)["t"]
        np.testing.assert_array_equal(back.values, cut.values)
        np.testing.assert_array_equal(back.latitude, cut.latitude)
        self.assertEqual(back.metadata, {"startStep": 90})
        with self.assertRaises(ValueError):
            stage.unpack(stage.pack({"t": cut}, CYCLE, 93), CYCLE, 96)

    def test_reader_waits_only_while_the_ingest_is_alive(self):
        now = datetime(2026, 12, 13, 20, 0, tzinfo=timezone.utc)
        objects = {}
        reader = stage.StageReader(objects.get, clock=lambda: now.timestamp(), state_ttl=0)
        self.assertIsNone(reader.fields("mg", CYCLE, 3))          # no state: download yourself
        objects[stage.done_key(CYCLE)] = stage.state_body(CYCLE, [0], [], False, now - timedelta(seconds=60))
        with self.assertRaises(base.NotReady):                    # alive and not staged yet: wait
            reader.fields("mg", CYCLE, 3)
        objects[stage.done_key(CYCLE)] = stage.state_body(CYCLE, [0], [3], False, now - timedelta(seconds=60))
        self.assertIsNone(reader.fields("mg", CYCLE, 3))          # the ingest gave up on it
        objects[stage.done_key(CYCLE)] = stage.state_body(CYCLE, [0], [], False, now - timedelta(seconds=900))
        self.assertIsNone(reader.fields("mg", CYCLE, 3))          # heartbeat is stale: ingest is dead
        objects[stage.done_key(CYCLE)] = stage.state_body(CYCLE, [0], [], True, now)
        self.assertIsNone(reader.fields("mg", CYCLE, 3))          # complete: leftovers are not coming
        objects[stage.lead_key("mg", CYCLE, 3)] = stage.pack({"t": decoded(1.0)}, CYCLE, 3)
        self.assertEqual(float(reader.fields("mg", CYCLE, 3)["t"].values[0, 0]), 1.0)
        objects[stage.lead_key("mg", CYCLE, 6)] = b"corrupt"
        self.assertIsNone(reader.fields("mg", CYCLE, 6))

    def test_stage_keys_are_accepted_by_the_r2_client(self):
        from public_charts import r2
        for key in (stage.lead_key("mg", CYCLE, 0), stage.lead_key("asia", CYCLE, 360), stage.done_key(CYCLE)):
            self.assertTrue(r2.KEY_PATTERN.fullmatch(key), key)
        self.assertFalse(r2.KEY_PATTERN.fullmatch("stage/ecmwf/x/y.npz"))

    def test_chart_leads(self):
        self.assertEqual([lead for lead in (0, 1, 3, 90, 96, 99, 102, 144, 147, 150, 153, 252, 253, 360)
                          if stage.chart_lead(lead)], [0, 3, 90, 96, 99, 102, 144, 150, 252, 360])
        # Every step the Korea snow and rain chains read is staged, so the charts download no asia file.
        for hour in (252, 360):
            self.assertTrue(all(stage.chart_lead(step) for step in base.native_steps("ecmwf", hour)))

    def test_charts_stop_waiting_for_a_stalled_ingest_but_the_meteogram_waits(self):
        now = datetime(2026, 12, 21, 7, 0, tzinfo=timezone.utc)
        objects = {}
        charts = stage.StageReader(objects.get, clock=lambda: now.timestamp(), state_ttl=0,
                                   stall_seconds=stage.STALL_SECONDS)
        meteogram = stage.StageReader(objects.get, clock=lambda: now.timestamp(), state_ttl=0)
        objects[stage.done_key(CYCLE)] = stage.state_body(CYCLE, [144], [], False, now - timedelta(seconds=30),
                                                          now - timedelta(seconds=120))
        for reader in (charts, meteogram):
            with self.assertRaises(base.NotReady):            # staging moves: wait
                reader.fields("asia", CYCLE, 150)
        objects[stage.done_key(CYCLE)] = stage.state_body(CYCLE, [144], [], False, now - timedelta(seconds=30),
                                                          now - timedelta(minutes=20))
        self.assertIsNone(charts.fields("asia", CYCLE, 150))      # heartbeat only, no lead for 20 min
        with self.assertRaises(base.NotReady):
            meteogram.fields("mg", CYCLE, 150)
        objects[stage.done_key(CYCLE)] = stage.state_body(CYCLE, [], [], False, now - timedelta(seconds=30))
        with self.assertRaises(base.NotReady):                # old state without progress: as before
            charts.fields("asia", CYCLE, 0)


class IngestTest(unittest.TestCase):
    def run_ingest(self, work, storage, ready_until, now, upper=()):
        files = FakeFiles(work, ready_until)
        events = []
        job = ecmwf_ingest.Ingest(storage, files, now=lambda: now, sleep=lambda s: None, emit=events.append,
                                  upper_leads=upper)
        return job, files, events

    def test_stages_in_order_then_consumers_skip_the_download(self):
        now = datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as out:
            storage = collector.LocalStorage(out)
            job, files, events = self.run_ingest(work, storage, 6, now, upper=(6,))
            # Only waiting moves the clock, so a slow runner cannot reach the deadline before the gap.
            elapsed = [0.0]
            job.clock = lambda: elapsed[0]
            job.sleep = lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)
            summary = job.run(deadline=job.clock() + 0.3, order=[CYCLE])
            self.assertEqual(summary["staged"], 7)
            # The chart leads that are out first, then the hourly ones; stops at the gap.
            self.assertEqual(files.calls[:9], [0, 3, 6, 9, 1, 2, 4, 5, 7])
            state = json.loads(storage.get(stage.done_key(CYCLE)))
            self.assertEqual(state["leads"], [0, 1, 2, 3, 4, 5, 6])
            self.assertFalse(state["complete"])
            lead_events = [event for event in events if event["event"] == "ecmwf_ingest_lead"]
            self.assertEqual(len(lead_events), 7)
            self.assertIn("download_seconds", lead_events[0])
            # A consumer with the stage reads every staged lead without downloading and gets the direct result.
            direct_files = FakeFiles(work, 96)
            with mock.patch.object(KmaEcmwfTest.Static, "static", KmaEcmwfTest.Static.static):
                direct = ecmwf_kma.KmaEcmwfSource(direct_files, KmaEcmwfTest.Static({CYCLE}))
                staged_files = FakeFiles(work, -1)  # any download attempt raises NotReady
                staged = ecmwf_kma.KmaEcmwfSource(staged_files, KmaEcmwfTest.Static({CYCLE}),
                                                  stage.StageReader(storage.get, state_ttl=0))
                direct.upper_leads = staged.upper_leads = {6}
                for lead in (0, 3, 6):
                    a, b = direct.lead(CYCLE, lead), staged.lead(CYCLE, lead)
                    self.assertEqual(a.keys(), b.keys())
                    for key in a:
                        np.testing.assert_allclose(a[key], b[key], atol=1e-3, err_msg=f"{lead} {key}")
                self.assertEqual(staged_files.calls, [])
                self.assertEqual(sorted(staged.upper), sorted(direct.upper))

    def replay(self, published, transfer_seconds, leads=range(0, 13), errors=()):
        """Leads in the order they are staged: lead n is out at ``published(n)`` s, a file takes ``transfer_seconds``."""
        now = datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)
        errors, clock, staged, asked = dict(errors), [0.0], [], []
        with tempfile.TemporaryDirectory() as out:
            job = ecmwf_ingest.Ingest(collector.LocalStorage(out), mock.Mock(), now=lambda: now, clock=lambda: clock[0],
                                      sleep=lambda s: clock.__setitem__(0, clock[0] + s), emit=lambda event: None)

            def stage_lead(cycle, lead):
                asked.append((clock[0], lead, any(earlier not in staged for earlier in leads if earlier < lead)))
                if clock[0] < published(lead):
                    raise base.NotReady("not yet")
                clock[0] += transfer_seconds
                if errors.get(lead):
                    errors[lead] -= 1
                    raise ValueError("bad file")
                staged.append(lead)
            job.stage_lead, job.stage_isen, job.isen_pending = stage_lead, lambda *args: None, lambda cycle: []
            with mock.patch.object(mg, "leads", lambda model, cycle: list(leads)):
                job.run(deadline=3600.0, order=[CYCLE])
        return staged, asked, job

    def test_behind_the_chart_leads_go_first_and_the_hourly_ones_still_come(self):
        staged, _, job = self.replay(lambda lead: 0, 30.0)
        self.assertEqual(staged, [0, 3, 6, 9, 12, 1, 2, 4, 5, 7, 8, 10, 11])
        self.assertEqual(job.state[CYCLE]["failed"], set())

    def test_up_to_date_the_leads_keep_their_order(self):
        staged, asked, _ = self.replay(lambda lead: 30.0 * lead, 8.0)
        self.assertEqual(staged, list(range(13)))
        # The next chart lead is asked for ahead of its turn at most once per POLL_SECONDS.
        for lead in range(0, 13, 3):
            times = [at for at, wanted, ahead in asked if wanted == lead and ahead]
            self.assertTrue(all(b - a >= ecmwf_ingest.POLL_SECONDS for a, b in zip(times, times[1:])), times)

    def test_a_chart_lead_that_fails_does_not_block_the_others_and_is_asked_again(self):
        staged, _, job = self.replay(lambda lead: 0, 5.0, leads=range(0, 7), errors={3: 1})
        self.assertEqual(staged, [0, 6, 1, 2, 4, 5, 3])
        self.assertEqual(job.state[CYCLE]["failed"], set())

    def test_failed_lead_is_marked_and_given_up_after_the_deadline_hours(self):
        late = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc) + timedelta(hours=10)
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as out:
            storage = collector.LocalStorage(out)
            job, files, events = self.run_ingest(work, storage, 2, late)
            with mock.patch.object(mg, "leads", lambda model, cycle: [0, 1, 2, 3, 4]):
                job.run(deadline=job.clock() + 5, order=[CYCLE])
            state = json.loads(storage.get(stage.done_key(CYCLE)))
            self.assertEqual(state["leads"], [0, 1, 2])
            self.assertTrue(state["complete"])
            self.assertEqual(sorted(job.state[CYCLE]["failed"]), [3, 4])

    def test_a_cut_file_is_asked_again_instead_of_ending_the_run(self):
        from gribapi.errors import PrematureEndOfFileError
        now = datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as out:
            storage = collector.LocalStorage(out)
            job, files, events = self.run_ingest(work, storage, 4, now)
            tick, cut = [0.0], {2: 1}
            job.clock = lambda: tick[0]
            job.sleep = lambda seconds: tick.__setitem__(0, tick[0] + seconds)
            stage_lead = job.stage_lead

            def flaky(cycle, lead):
                if cut.get(lead):
                    cut[lead] -= 1
                    raise PrematureEndOfFileError("End of resource reached when reading message")
                return stage_lead(cycle, lead)
            job.stage_lead = flaky
            job.run(deadline=60.0, order=[CYCLE])
            self.assertEqual(sorted(job.state[CYCLE]["leads"]), [0, 1, 2, 3, 4])
            self.assertEqual(job.state[CYCLE]["failed"], set())

    def test_quota_403_backs_off_and_never_marks_leads_failed(self):
        now = datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)

        class Quota(FakeFiles):
            def get(self, cycle, lead):
                if lead >= 2:
                    raise base.SourceDeferred("kma_ecmwf_http_403")
                return super().get(cycle, lead)

        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as out:
            storage = collector.LocalStorage(out)
            events, waits, tick = [], [], [0.0]

            def sleep(seconds):
                waits.append(seconds)
                tick[0] += seconds
            job = ecmwf_ingest.Ingest(storage, Quota(work), now=lambda: now, sleep=sleep, emit=events.append,
                                      clock=lambda: tick[0])
            job.run(deadline=1500.0, order=[CYCLE])
            self.assertEqual(sorted(job.state[CYCLE]["leads"]), [0])   # lead 3 is asked for before lead 1
            self.assertEqual(job.state[CYCLE]["failed"], set())
            self.assertFalse(json.loads(storage.get(stage.done_key(CYCLE)))["complete"])
            self.assertEqual(waits[0], 60.0)
            self.assertEqual(max(waits), 300.0)
            self.assertTrue(any(event["event"] == "ecmwf_ingest_deferred" for event in events))

    def network_run(self, leads, ready=2, deadline=1500.0, now=None, successor=lambda: True, record=None,
                    start=lambda: False):
        now = now or datetime(2026, 12, 21, 6, 30, tzinfo=timezone.utc)

        class Timeouts(FakeFiles):
            def get(self, cycle, lead):
                if lead >= ready:
                    self.calls.append(lead)
                    raise base.SourceDeferred("kma_ecmwf_ConnectTimeout")
                return super().get(cycle, lead)

        work, out = tempfile.TemporaryDirectory(), tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.addCleanup(out.cleanup)
        storage = collector.LocalStorage(out.name)
        if record is not None:
            storage.put(stage.done_key(CYCLE), json.dumps(record).encode(), cache_control=stage.FRESH,
                        content_type="application/json")
        events, waits, tick = [], [], [0.0]

        def sleep(seconds):
            waits.append(seconds)
            tick[0] += seconds
        job = ecmwf_ingest.Ingest(storage, Timeouts(work.name), now=lambda: now, sleep=sleep, emit=events.append,
                                  clock=lambda: tick[0], successor=successor, start=start)
        with mock.patch.object(ecmwf_ingest, "addresses", return_value=["192.0.2.1"]), \
                mock.patch.object(mg, "leads", lambda model, cycle: leads):
            summary = job.run(deadline=deadline, order=[CYCLE])
        return job, storage, summary, events, waits

    def test_connection_failures_retry_soon_and_a_stuck_runner_hands_over(self):
        job, storage, summary, events, waits = self.network_run([0, 1, 2, 3])
        self.assertEqual(sorted(job.state[CYCLE]["leads"]), [0])   # lead 3 is asked for before lead 1
        self.assertEqual(set(waits), {ecmwf_ingest.NETWORK_RETRY_SECONDS})   # never the 60-300 s quota backoff
        self.assertEqual(summary.get("stopped"), "network_stuck")
        stuck = [event for event in events if event["event"] == "ecmwf_ingest_network_stuck"]
        self.assertEqual(len(stuck), 1)
        self.assertGreaterEqual(stuck[0]["failing_seconds"], ecmwf_ingest.NETWORK_STUCK_SECONDS)
        self.assertEqual(stuck[0]["addresses"], ["192.0.2.1"])
        self.assertLess(sum(waits), ecmwf_ingest.NETWORK_STUCK_SECONDS + 60)
        state = json.loads(storage.get(stage.done_key(CYCLE)))
        self.assertIn("progress", state)
        self.assertFalse(state["complete"])

    def test_connection_failures_before_h0_is_due_keep_the_run(self):
        early = ecmwf_ingest.parse(CYCLE) + timedelta(hours=5)   # h0 is due ~5.75 h after the cycle
        job, _, summary, events, waits = self.network_run([0, 1], ready=0, now=early)
        self.assertNotIn("stopped", summary)
        self.assertFalse(any(event["event"] == "ecmwf_ingest_network_stuck" for event in events))
        self.assertGreater(sum(waits), 1400)

    def test_a_runner_that_never_connected_hands_over_after_a_minute(self):
        # 12-22 12Z: every connection failed from before h0 for 25 min until the user cancelled the run.
        job, storage, summary, events, waits = self.network_run([0, 1], ready=0)
        self.assertEqual(summary.get("stopped"), "network_stuck")
        self.assertLessEqual(sum(waits), ecmwf_ingest.BLOCKED_RUNNER_SECONDS + 30)
        state = json.loads(storage.get(stage.done_key(CYCLE)))
        self.assertEqual(state["handovers"]["count"], 1)

    def test_the_wait_doubles_only_after_the_quick_handovers(self):
        record = {"cycle": CYCLE, "leads": [], "failed": [], "complete": False,
                  "handovers": {"count": 6, "at": "2026-12-21T06:20:00+00:00"}}
        job, storage, summary, events, waits = self.network_run([0, 1], ready=0, record=record, deadline=3000)
        stuck = [event for event in events if event["event"] == "ecmwf_ingest_network_stuck"]
        self.assertEqual((stuck[0]["limit_seconds"], stuck[0]["handovers"]), (360.0, 7))
        self.assertGreaterEqual(sum(waits), 360)
        self.assertEqual(json.loads(storage.get(stage.done_key(CYCLE)))["handovers"]["count"], 7)
        self.assertEqual([ecmwf_ingest.stuck_limit(n, False) for n in (0, 4, 5, 6, 20)], [60, 60, 180, 360, 1440])
        self.assertEqual(ecmwf_ingest.stuck_limit(0, True), 180)
        # Never longer than NETWORK_STUCK_MAX_SECONDS, and a staged lead resets the count.
        record["handovers"]["count"] = 9
        job, storage, summary, events, waits = self.network_run([0, 1, 2], ready=1, record=record, deadline=3000)
        stuck = [event for event in events if event["event"] == "ecmwf_ingest_network_stuck"]
        self.assertEqual(stuck[0]["limit_seconds"], 180.0)

    def test_without_a_queued_run_to_take_over_the_run_keeps_trying(self):
        job, storage, summary, events, waits = self.network_run([0, 1], ready=0, successor=lambda: False)
        self.assertNotIn("stopped", summary)
        self.assertTrue(any(event["event"] == "ecmwf_ingest_network_stuck_staying" for event in events))
        self.assertNotIn("handovers", json.loads(storage.get(stage.done_key(CYCLE))))

    def test_a_run_without_a_queued_one_starts_its_successor(self):
        started = []
        job, storage, summary, events, waits = self.network_run(
            [0, 1], ready=0, successor=lambda: False, start=lambda: started.append(1) or True)
        self.assertEqual((summary.get("stopped"), started), ("network_stuck", [1]))
        env = {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r"}
        with mock.patch("requests.post") as post:
            post.return_value.status_code = 204
            self.assertTrue(ecmwf_ingest.start_successor(env))
            self.assertEqual(post.call_args.kwargs["json"]["inputs"], {"dry_run": "false"})
            post.return_value.status_code = 403
            self.assertFalse(ecmwf_ingest.start_successor(env))
            post.reset_mock()
            self.assertFalse(ecmwf_ingest.start_successor({**env, "DRY_RUN": "true"}))
            post.assert_not_called()

    def test_successor_queued_asks_github_for_another_waiting_ingest_run(self):
        self.assertIsNone(ecmwf_ingest.successor_queued({}))
        env = {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "5"}

        class Answer:
            def __init__(self, runs):
                self.status_code, self.runs = 200, runs

            def json(self):
                return {"workflow_runs": self.runs}

        with mock.patch("requests.get", side_effect=[Answer([{"id": 7}])]):
            self.assertTrue(ecmwf_ingest.successor_queued(env))
        with mock.patch("requests.get", side_effect=[Answer([{"id": 5}]), Answer([]), Answer([])]):
            self.assertFalse(ecmwf_ingest.successor_queued(env))

    def test_receiver_cuts_a_trickling_transfer_and_asks_again(self):
        from public_charts import apihub_ecmwf
        from public_charts.meteogram.ecmwf_kma import KmaEcmwfFiles
        clock = [0.0]
        body = b"GRIB" + b"x" * 4000

        class Response:
            status_code = 200

            def __init__(self, slow):
                self.slow = slow

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, size):
                for start in range(0, len(body), 1024):
                    if self.slow:
                        clock[0] += 70.0
                    yield body[start:start + 1024]

        class Session:
            def __init__(self):
                self.replies = [Response(True), Response(False)]

            def get(self, *args, **kwargs):
                return self.replies.pop(0)

        with tempfile.TemporaryDirectory() as work, \
                mock.patch.object(apihub_ecmwf.time, "monotonic", lambda: clock[0]):
            session = Session()
            files = KmaEcmwfFiles(session, "KEY", work, sleep=lambda s: None)
            path = files.get(CYCLE, 3)
            self.assertEqual(os.path.getsize(path), len(body))
            self.assertEqual(session.replies, [])
            self.assertEqual(files.requests, 1)

    def trickling_files(self, work, clock, events, patient):
        """Every transfer brings 1 MB in 10 s; KmaEcmwfFiles over it."""
        from public_charts.meteogram.ecmwf_kma import KmaEcmwfFiles
        body = [b"GRIB" + b"x" * 999_996] + [b"x" * 1_000_000] * 67

        class Response:
            status_code = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, size):
                for chunk in body:
                    clock[0] += 10.0
                    yield chunk
        files = KmaEcmwfFiles(mock.Mock(get=lambda *args, **kwargs: Response()), "SECRET", work,
                              sleep=lambda s: None, emit=events.append)
        files.patient = patient
        return files

    def test_with_patience_one_request_gets_that_long(self):
        for patience, whole in ((60.0, False), (900.0, True)):
            clock, events = [0.0], []
            with tempfile.TemporaryDirectory() as work, \
                    mock.patch.object(apihub_ecmwf, "_rates", type(apihub_ecmwf._rates)(maxlen=5)), \
                    mock.patch.object(apihub_ecmwf.time, "monotonic", lambda: clock[0]):
                files = self.trickling_files(work, clock, events, False)
                files.patience = patience
                if whole:
                    self.assertEqual(os.path.getsize(files.get(CYCLE, 174)), 68_000_000)
                else:
                    with self.assertRaises(base.SourceDeferred) as caught:
                        files.get(CYCLE, 174)
                    self.assertEqual(caught.exception.reason, ecmwf_ingest.SLOW_REASON)
                    self.assertEqual(clock[0], 60.0)
            self.assertEqual(len(events), 0 if whole else 1)

    def test_the_last_attempt_is_cut_unless_there_is_nobody_else_to_ask(self):
        for patient in (False, True):
            clock, events = [0.0], []
            with tempfile.TemporaryDirectory() as work, \
                    mock.patch.object(apihub_ecmwf, "_rates", type(apihub_ecmwf._rates)(maxlen=5)), \
                    mock.patch.object(apihub_ecmwf.time, "monotonic", lambda: clock[0]):
                files = self.trickling_files(work, clock, events, patient)
                if patient:
                    self.assertEqual(os.path.getsize(files.get(CYCLE, 174)), 68_000_000)
                else:
                    with self.assertRaises(base.SourceDeferred) as caught:
                        files.get(CYCLE, 174)
                    self.assertEqual(caught.exception.reason, ecmwf_ingest.SLOW_REASON)
                    self.assertLess(clock[0], 120)
                    self.assertEqual(os.listdir(work), [])
            self.assertEqual([event["attempt"] for event in events], [1, 2] if patient else [1, 2, 3])
            self.assertEqual({(event["error"], event["lead"], event["bytes"]) for event in events},
                             {("SlowTransfer", 174, 3_000_000)})
            self.assertNotIn("SECRET", json.dumps(events))

    def test_the_meteogram_waits_while_the_ingest_downloads_one_file_for_minutes(self):
        """12-24 12Z: no heartbeat during a 13 min download, so the Meteogram downloaded 31 files itself."""
        with tempfile.TemporaryDirectory() as out, tempfile.TemporaryDirectory() as work, \
                mock.patch.object(apihub_ecmwf, "_rates", type(apihub_ecmwf._rates)(maxlen=5)):
            storage, clock, events, answers = collector.LocalStorage(out), [0.0], [], []
            start = datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)
            wall = lambda: start + timedelta(seconds=clock[0])
            readers = {"meteogram": stage.StageReader(storage.get, clock=lambda: wall().timestamp(), state_ttl=0),
                       "charts": stage.StageReader(storage.get, clock=lambda: wall().timestamp(), state_ttl=0,
                                                   stall_seconds=stage.STALL_SECONDS)}
            storage.put(stage.done_key(CYCLE), stage.state_body(CYCLE, [0], [], False, wall(), wall()),
                        cache_control=stage.FRESH, content_type="application/json")

            def sent(event):
                events.append(event)
            with mock.patch.object(apihub_ecmwf.time, "monotonic", lambda: clock[0]):
                files = self.trickling_files(work, clock, events, True)
                job = ecmwf_ingest.Ingest(storage, files, now=wall, clock=lambda: clock[0], emit=sent)
                job.load(CYCLE)
                job.working = CYCLE
                beat = files.tick

                def tick():
                    beat()
                    answers.append((clock[0], {name: reader.alive(CYCLE, 3) for name, reader in readers.items()}))
                files.tick = tick
                files.get(CYCLE, 3)
            self.assertGreater(clock[0], 600)
            self.assertTrue(all(alive["meteogram"] for _, alive in answers))
            self.assertEqual({alive["charts"] for at, alive in answers if at <= stage.STALL_SECONDS}, {True})
            self.assertEqual({alive["charts"] for at, alive in answers if at > stage.STALL_SECONDS}, {False})
            self.assertEqual(json.loads(storage.get(stage.done_key(CYCLE)))["leads"], [0])

    def test_a_heartbeat_that_fails_does_not_cost_the_download(self):
        with tempfile.TemporaryDirectory() as out:
            storage, clock, events = collector.LocalStorage(out), [0.0], []
            job = ecmwf_ingest.Ingest(storage, mock.Mock(), clock=lambda: clock[0], emit=events.append)
            job.tick()                                             # no cycle yet: nothing to say
            job.load(CYCLE)
            job.working = CYCLE
            with mock.patch.object(storage, "put", side_effect=OSError("R2")) as put:
                for clock[0] in (0.0, 1.0, 60.0, 119.0):
                    job.tick()
                self.assertEqual(put.call_count, 1)                # once per interval, not once per chunk
            self.assertEqual([event["event"] for event in events], ["ecmwf_ingest_beat_failed"])

    def test_parallel_workers_download_one_file_at_a_time(self):
        from concurrent.futures import ThreadPoolExecutor
        from public_charts.meteogram.ecmwf_kma import KmaEcmwfFiles
        guard, open_now, most = threading.Lock(), [0], [0]

        class Response:
            status_code = 200

            def __enter__(self):
                with guard:
                    open_now[0] += 1
                    most[0] = max(most[0], open_now[0])
                return self

            def __exit__(self, *args):
                with guard:
                    open_now[0] -= 1
                return False

            def iter_content(self, size):
                time.sleep(0.02)
                yield b"GRIB"
        with tempfile.TemporaryDirectory() as work:
            files = KmaEcmwfFiles(mock.Mock(get=lambda *args, **kwargs: Response()), "SECRET", work)
            with ThreadPoolExecutor(max_workers=4) as pool:
                paths = list(pool.map(lambda lead: files.get(CYCLE, lead), range(8)))
            self.assertEqual((len(set(paths)), most[0], files.requests), (8, 1, 8))

    def slow_run(self, storage, clock, successor=True, slow=(3,), slow_nhem=(), leads=(0, 3, 6), out=360,
                 deadline=3300.0):
        """One ingest run in which the ``slow`` files need 200 s in one request: 80 s for three cut attempts, or
        ``patience`` seconds, for nothing before that. Others take 8 s, "not published" (after +``out``h) 0.2 s."""
        calls = []

        class Files(FakeFiles):
            patient, patience = False, None

            def get(files, cycle, lead, grid="asia"):
                calls.append((clock[0], lead, grid, files.patience))
                if grid == "asia" and lead > out:
                    clock[0] += 0.2
                    raise base.NotReady("not yet")
                if lead in (slow_nhem if grid == "nhem" else slow):
                    allowed = 200.0 if files.patient else files.patience or 0.0
                    clock[0] += 200.0 if allowed >= 200.0 else files.patience or 80.0
                    if allowed < 200.0:
                        raise base.SourceDeferred(ecmwf_ingest.SLOW_REASON)
                else:
                    clock[0] += 8.0
                return super().get(cycle, lead, grid)

        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        events, started = [], clock[0]
        now = datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)
        job = ecmwf_ingest.Ingest(storage, Files(work.name), now=lambda: now + timedelta(seconds=clock[0]),
                                  clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                                  emit=lambda event: events.append({**event, "at": clock[0] - started}),
                                  successor=lambda: successor, start=lambda: False)
        job.calls = calls
        with mock.patch.object(ecmwf_ingest, "addresses", return_value=[]), \
                mock.patch.object(apihub_ecmwf, "decode", side_effect=lambda *args: {"t": decoded(1.0)}), \
                mock.patch.object(mg, "leads", lambda model, cycle: list(leads)):
            job.run(deadline=started + deadline, order=[CYCLE])
        return job, events, clock[0] - started

    @staticmethod
    def staged_at(events, kind="ecmwf_ingest_lead"):
        return {event["lead"]: event["at"] for event in events if event["event"] == kind}

    def test_a_trickling_file_does_not_hold_the_files_behind_it(self):
        with tempfile.TemporaryDirectory() as out:
            job, events, _ = self.slow_run(collector.LocalStorage(out), [0.0], leads=(0, 3, 6, 9, 12, 15))
            order = [(lead, patience) for _, lead, _, patience in job.calls]
            self.assertEqual(order[:3], [(0, None), (3, None), (6, None)])
            at = self.staged_at(events)
            self.assertLess(max(at[lead] for lead in (6, 9, 12, 15)), 8 + 2 * 80 + 5 * 8)
            self.assertIn(3, [lead for lead, _ in order[3:]])      # asked for again after ASIDE_SECONDS

    def test_runners_hand_a_file_over_and_the_one_that_stays_gives_it_more_time(self):
        with tempfile.TemporaryDirectory() as out:
            storage, clock = collector.LocalStorage(out), [0.0]
            for count in (1, 2):
                job, events, seconds = self.slow_run(storage, clock)
                self.assertTrue(job.stuck)
                self.assertLess(seconds, 300)
                self.assertEqual(json.loads(storage.get(stage.done_key(CYCLE)))["handovers"]["count"], count)
            # Slow on two runners: the third keeps the cycle, but still takes the other files first.
            job, events, _ = self.slow_run(storage, clock)
            self.assertFalse(job.stuck)
            self.assertEqual(sorted(job.state[CYCLE]["leads"]), [0, 3, 6])
            self.assertEqual([patience for _, lead, _, patience in job.calls if lead == 3],
                             [None, None, None, ecmwf_ingest.PATIENCE_SECONDS])
            self.assertTrue(json.loads(storage.get(stage.done_key(CYCLE)))["complete"])

    def test_the_run_that_stays_does_not_keep_later_files_waiting(self):
        """12-25 00Z: the third runner in a row let nhem h288 trickle for 610 s, with every later file behind it."""
        record = {"cycle": CYCLE, "leads": [276, 282], "failed": [], "complete": False, "nhem": [276],
                  "nhem_failed": [], "handovers": {"count": 2, "at": "2026-12-13T18:59:00+00:00"}}
        with tempfile.TemporaryDirectory() as out, mock.patch.object(stage, "isentropic_leads", return_value=()):
            storage = collector.LocalStorage(out)
            storage.put(stage.done_key(CYCLE), json.dumps(record).encode(), cache_control="x",
                        content_type="application/json")
            job, events, _ = self.slow_run(storage, [0.0], slow=(), slow_nhem=(288,),
                                           leads=(276, 282, 288, 294, 300, 306, 312, 318, 324))
            asia, nhem = self.staged_at(events), self.staged_at(events, "ecmwf_ingest_nhem")
            self.assertLess(asia[324], 8 * 10 + 3 * 80 + 60)
            self.assertEqual(sorted(nhem), [300, 312, 324])
            self.assertLess(nhem[300], 8 * 5 + 80)                 # the next one first, then +288h again
            tries = [patience for _, lead, grid, patience in job.calls if (lead, grid) == (288, "nhem")]
            self.assertEqual(tries, [None] * ecmwf_ingest.LEAD_ATTEMPTS)
            state = json.loads(storage.get(stage.done_key(CYCLE)))
            self.assertEqual((state["nhem_failed"], state["complete"]), ([288], True))   # the chart run's turn

    def test_an_unpublished_file_is_not_asked_for_in_a_row_while_another_is_set_aside(self):
        with tempfile.TemporaryDirectory() as out:
            job, events, seconds = self.slow_run(collector.LocalStorage(out), [0.0], out=3, successor=False,
                                                 leads=(0, 1, 2, 3, 6, 9), slow=(1,), deadline=600.0)
            asked = [at for at, lead, _, _ in job.calls if lead > 3]
            self.assertLess(len(asked), 30)
            self.assertGreater(len([1 for _, lead, _, _ in job.calls if lead == 1]), 3)

    def test_a_server_slow_for_every_file_still_delivers_them_all(self):
        with tempfile.TemporaryDirectory() as out:
            storage, leads = collector.LocalStorage(out), tuple(range(0, 60, 3))
            job, events, _ = self.slow_run(storage, [0.0], successor=False, slow=leads, leads=leads,
                                           deadline=9000.0)
            self.assertEqual(sorted(job.state[CYCLE]["leads"]), list(leads))
            state = json.loads(storage.get(stage.done_key(CYCLE)))
            self.assertEqual(state["handovers"]["level"], 0)       # and the next run knows it from the start
            at = sorted(self.staged_at(events).values())
            self.assertLess(at[0], 800)
            self.assertLess(at[-1] - at[0], 201 * len(leads))      # once it knows, one request a file

    def test_a_run_after_a_slow_one_starts_with_the_time_files_needed(self):
        record = {"cycle": CYCLE, "leads": [0], "failed": [], "complete": False,
                  "handovers": {"count": 2, "level": 0, "at": "2026-12-13T18:59:00+00:00"}}
        for slow, after in (((3, 6), {"count": 2, "level": 0}), ((), None)):
            with tempfile.TemporaryDirectory() as out:
                storage = collector.LocalStorage(out)
                storage.put(stage.done_key(CYCLE), json.dumps(record).encode(), cache_control="x",
                            content_type="application/json")
                job, _, _ = self.slow_run(storage, [0.0], slow=slow)
                self.assertEqual([lead for _, lead, _, _ in job.calls], [3, 6])     # once each
                kept = json.loads(storage.get(stage.done_key(CYCLE))).get("handovers")
                self.assertEqual(kept and {key: kept[key] for key in ("count", "level")}, after)

    def test_the_next_runner_gets_the_trickling_file_at_once(self):
        with tempfile.TemporaryDirectory() as out:
            storage, clock = collector.LocalStorage(out), [0.0]
            self.assertTrue(self.slow_run(storage, clock)[0].stuck)
            job, _, seconds = self.slow_run(storage, clock, slow=())
            self.assertEqual(sorted(job.state[CYCLE]["leads"]), [0, 3, 6])
            self.assertLess(seconds, 30)

    def test_without_another_runner_a_trickling_file_gets_more_time(self):
        with tempfile.TemporaryDirectory() as out:
            job, events, _ = self.slow_run(collector.LocalStorage(out), [0.0], successor=False)
            self.assertIn("ecmwf_ingest_network_stuck_staying", [event["event"] for event in events])
            self.assertFalse(job.stuck)
            self.assertEqual(sorted(job.state[CYCLE]["leads"]), [0, 3, 6])

    def test_network_failure_reasons(self):
        self.assertTrue(ecmwf_ingest.network_failure("kma_ecmwf_ConnectTimeout"))
        self.assertTrue(ecmwf_ingest.network_failure("kma_ecmwf_ChunkedEncodingError"))
        for reason in ("kma_ecmwf_http_403", "kma_ecmwf_http_503", "kma_ecmwf_quota_wait", "apihub_download_queue"):
            self.assertFalse(ecmwf_ingest.network_failure(reason), reason)

    def test_quota_wait_until_midnight_kst_sends_no_requests(self):
        from public_charts.meteogram.ecmwf_kma import KmaEcmwfFiles, next_quota_reset
        now = datetime(2026, 12, 19, 7, 55, tzinfo=timezone.utc)
        self.assertEqual(next_quota_reset(now), datetime(2026, 12, 19, 15, 1, tzinfo=timezone.utc))
        self.assertEqual(next_quota_reset(datetime(2026, 12, 19, 15, 30, tzinfo=timezone.utc)),
                         datetime(2026, 12, 20, 15, 1, tzinfo=timezone.utc))

        class Response:
            status_code, content = 403, b""

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class Session:
            calls = 0

            def get(self, *args, **kwargs):
                Session.calls += 1
                return Response()

        files = KmaEcmwfFiles(Session(), "KEY", tempfile.gettempdir(), sleep=lambda s: None)
        files.now = lambda: now
        for _ in range(3):
            with self.assertRaises(base.SourceDeferred):
                files.get(CYCLE, 3)
        self.assertEqual(Session.calls, 1)             # one probe, then silence until the reset
        files.now = lambda: datetime(2026, 12, 19, 15, 2, tzinfo=timezone.utc)
        with self.assertRaises(base.SourceDeferred):
            files.get(CYCLE, 3)
        self.assertEqual(Session.calls, 2)

    def key_run(self, *requests_at, answers, cut=False):
        """(results, keys asked, events) of one download per time in ``requests_at``; ``answers``: key -> status,
        or an exception, for a request at that time; ``cut``: the text of a refusal does not arrive."""
        from public_charts.meteogram.ecmwf_kma import KmaEcmwfError, KmaEcmwfFiles
        now, asked, events, results = [None], [], [], []

        class Response:
            def __init__(self, status, key):
                self.status_code, self.key = status, key

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            @property
            def content(self):
                if cut:
                    raise base.requests.ConnectionError(f"cut at authKey={self.key}")
                return f"한도 초과: {self.key}".encode("euc-kr")

            def close(self):
                pass

            def iter_content(self, size):
                yield b"GRIB"

        def get(url, params, **_):
            asked.append(params["authKey"])
            answer = answers(params["authKey"], now[0])
            if isinstance(answer, Exception):
                raise answer
            return Response(answer, params["authKey"])

        with tempfile.TemporaryDirectory() as work:
            files = KmaEcmwfFiles(mock.Mock(get=get), ["MAIN-KEY", "BACKUP-KEY"], work, sleep=lambda s: None,
                                  emit=events.append)
            files.now = lambda: now[0]
            for at in requests_at:
                now[0] = at
                try:
                    results.append(bool(files.get(CYCLE, 3)))
                except (base.SourceDeferred, KmaEcmwfError) as error:
                    results.append(str(getattr(error, "reason", error)))
        self.assertNotIn("-KEY", json.dumps(events) + "".join(map(str, results)))
        return results, asked, events

    def test_the_backup_key_takes_over_until_the_quota_reset(self):
        day = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
        reset = datetime(2026, 12, 26, 15, 1, tzinfo=timezone.utc)
        results, asked, events = self.key_run(
            day, day, reset, answers=lambda key, at: 403 if key == "MAIN-KEY" and at < reset else 200)
        self.assertEqual(results, [True] * 3)
        self.assertEqual(asked, ["MAIN-KEY", "BACKUP-KEY", "BACKUP-KEY", "MAIN-KEY"])
        self.assertEqual(events, [{"event": "apihub_key_refused", "status": 403, "keys_left": 1,
                                   "message": "한도 초과: ***"}])

    def test_the_backup_key_takes_over_when_the_text_of_the_refusal_does_not_arrive(self):
        day = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
        results, asked, events = self.key_run(day, answers=lambda key, at: 403 if key == "MAIN-KEY" else 200, cut=True)
        self.assertEqual((results, asked), ([True], ["MAIN-KEY", "BACKUP-KEY"]))
        self.assertEqual([event["message"] for event in events], [""])

    def test_a_refused_key_is_asked_again_after_the_reset_though_the_backup_did_not_answer(self):
        day = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
        reset = datetime(2026, 12, 26, 15, 1, tzinfo=timezone.utc)
        results, asked, _ = self.key_run(day, reset, answers=lambda key, at: 200 if at >= reset else (
            403 if key == "MAIN-KEY" else base.requests.ConnectTimeout("no answer")))
        self.assertEqual(results, ["kma_ecmwf_ConnectTimeout", True])
        self.assertEqual(asked, ["MAIN-KEY"] + ["BACKUP-KEY"] * 3 + ["MAIN-KEY"])

    def test_two_refused_keys_wait_for_the_reset_and_fail_no_lead(self):
        day = datetime(2026, 12, 26, 6, 0, tzinfo=timezone.utc)
        for status in (403, 401):       # the backup's quota is spent, or the key does not work
            results, asked, events = self.key_run(day, day,
                                                  answers=lambda key, at: 403 if key == "MAIN-KEY" else status)
            self.assertEqual(results, ["kma_ecmwf_http_403", "kma_ecmwf_quota_wait"])
            self.assertEqual(asked, ["MAIN-KEY", "BACKUP-KEY"])
            self.assertEqual([(event["status"], event["keys_left"], event["message"]) for event in events],
                             [(403, 1, "한도 초과: ***"), (status, 0, "한도 초과: ***")])

    def test_key_check_reads_one_old_file_with_each_key(self):
        from public_charts.meteogram import ecmwf_probe
        seen, lines = [], []

        class Response:
            headers = {}

            def __init__(self, status):
                self.status_code = status

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, size):
                yield b"GRIB" if self.status_code == 200 else b"no permission for BACKUP-KEY"

        def get(url, params, **_):
            seen.append((params["file"].rsplit(".", 2)[1], params["authKey"]))
            return Response(200 if params["authKey"] == "MAIN-KEY" else 403)

        now = datetime(2026, 12, 26, 1, 0, tzinfo=timezone.utc)
        self.assertFalse(ecmwf_probe.check_keys(mock.Mock(get=get), ["MAIN-KEY", "BACKUP-KEY"], lines.append, now))
        self.assertEqual(seen, [("202612250000", "MAIN-KEY"), ("202612250000", "BACKUP-KEY")])
        checks = [line for line in map(json.loads, lines) if line["event"] == "apihub_key_check"]
        self.assertEqual([(line["key"], line["ok"]) for line in checks], [(1, True), (2, False)])
        self.assertNotIn("-KEY", "".join(lines))
        self.assertTrue(ecmwf_probe.check_keys(mock.Mock(get=get), ["MAIN-KEY"], lines.append, now))
        lines.clear()                   # no connection is no verdict on the key: asked again, then null
        answers = [base.requests.ConnectTimeout("no answer for MAIN-KEY")] * 2 + [Response(200)]
        self.assertTrue(ecmwf_probe.check_keys(mock.Mock(get=mock.Mock(side_effect=answers)), ["MAIN-KEY"],
                                               lines.append, now, sleep=lambda s: None))
        silent = mock.Mock(side_effect=base.requests.ConnectTimeout("no answer for MAIN-KEY"))
        self.assertFalse(ecmwf_probe.check_keys(mock.Mock(get=silent), ["MAIN-KEY"], lines.append, now,
                                                sleep=lambda s: None))
        self.assertEqual(silent.call_count, ecmwf_probe.KEY_CHECK_TRIES)
        self.assertIsNone(json.loads(lines[-1])["ok"])
        self.assertNotIn("-KEY", "".join(lines))

    def test_cleanup_removes_old_cycles_only(self):
        now = datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as out, tempfile.TemporaryDirectory() as work:
            storage = collector.LocalStorage(out)
            for cycle in ("2026121300", "2026121412"):
                storage.put(stage.done_key(cycle), stage.state_body(cycle, [0], [], True), cache_control="x",
                            content_type="application/json")
                storage.put(stage.lead_key("mg", cycle, 0), b"x", cache_control="x", content_type="application/octet-stream")
            job, _, _ = self.run_ingest(work, storage, 0, now)
            job.cleanup()
            self.assertIsNone(storage.get(stage.done_key("2026121300")))
            self.assertIsNone(storage.get(stage.lead_key("mg", "2026121300", 0)))
            self.assertIsNotNone(storage.get(stage.done_key("2026121412")))

    def nhem_run(self, answer=None, leads=(234, 240, 246, 252, 258), hours=19, state=None, passes=4):
        """(job, files, events, storage) after some passes over the last leads of a cycle."""
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc) + timedelta(hours=hours - 12)
        work, out = tempfile.TemporaryDirectory(), tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.addCleanup(out.cleanup)
        storage = collector.LocalStorage(out.name)
        if state is not None:
            storage.put(stage.done_key(CYCLE), json.dumps(state).encode(), cache_control="x",
                        content_type="application/json")
        job, files, events = self.run_ingest(work.name, storage, 360, now)
        files.nhem_answer = answer
        tick = [0.0]
        job.clock, job.sleep = lambda: tick[0], lambda seconds: tick.__setitem__(0, tick[0] + seconds)
        with mock.patch.object(mg, "leads", lambda model, cycle: list(leads)), \
                mock.patch.object(apihub_ecmwf, "decode",
                                  side_effect=lambda path, grid, cycle, lead: {f"{grid}_{lead}": decoded(float(lead))}):
            job.run(deadline=passes * ecmwf_ingest.POLL_SECONDS - 1, order=[CYCLE])
        return job, files, events, storage

    def test_hemisphere_files_are_staged_after_their_asia_lead(self):
        job, files, events, storage = self.nhem_run()
        self.assertEqual(files.nhem_calls, [240, 252])          # drawn leads and the one 12 h before, once each
        state = json.loads(storage.get(stage.done_key(CYCLE)))
        self.assertEqual((state["nhem"], state["nhem_failed"], state["complete"]), ([240, 252], [], True))
        fields = stage.unpack(storage.get(stage.lead_key("nhem", CYCLE, 252)), CYCLE, 252)
        self.assertEqual(float(fields["nhem_252"].values[0, 0]), 252.0)
        order = [(event["event"], event["lead"]) for event in events if "lead" in event]
        self.assertLess(order.index(("ecmwf_ingest_lead", 252)), order.index(("ecmwf_ingest_nhem", 252)))
        self.assertLess(order.index(("ecmwf_ingest_nhem", 252)), order.index(("ecmwf_ingest_lead", 258)))

    def test_an_unpublished_hemisphere_file_is_asked_again_and_holds_no_asia_lead(self):
        job, files, _, storage = self.nhem_run(base.NotReady("not yet"))
        state = json.loads(storage.get(stage.done_key(CYCLE)))
        self.assertEqual(state["leads"], [234, 240, 246, 252, 258])
        self.assertEqual((state["nhem"], state["nhem_failed"], state["complete"]), ([], [], False))
        self.assertGreater(len(files.nhem_calls), 3)
        self.assertEqual(set(files.nhem_calls), {240})

    def test_a_failing_hemisphere_file_is_left_to_the_chart_run(self):
        for answer in (base.SourceDeferred("kma_ecmwf_ConnectTimeout"), ValueError("bad file")):
            job, files, events, storage = self.nhem_run(answer, passes=8)
            state = json.loads(storage.get(stage.done_key(CYCLE)))
            self.assertEqual(state["leads"], [234, 240, 246, 252, 258])
            self.assertEqual((state["failed"], state["nhem"], state["nhem_failed"]), ([], [], [240, 252]))
            self.assertTrue(state["complete"])
            self.assertEqual(files.nhem_calls.count(240), ecmwf_ingest.LEAD_ATTEMPTS)

    def test_a_spent_quota_does_not_give_the_hemisphere_file_up(self):
        _, _, _, storage = self.nhem_run(base.SourceDeferred("kma_ecmwf_http_403"), passes=8)
        state = json.loads(storage.get(stage.done_key(CYCLE)))
        self.assertEqual((state["nhem"], state["nhem_failed"], state["complete"]), ([], [], False))

    def test_hemisphere_files_of_older_lists_and_late_cycles_are_not_fetched(self):
        # Collected before the ingest took nhem (no "nhem" in the list): the charts already fetched them.
        old = {"cycle": CYCLE, "leads": [234, 240, 246], "failed": [], "complete": False}
        _, files, _, storage = self.nhem_run(state=old)
        self.assertEqual(files.nhem_calls, [252])
        self.assertEqual(json.loads(storage.get(stage.done_key(CYCLE)))["nhem_failed"], [240])
        done = {"cycle": CYCLE, "leads": [234, 240, 246, 252, 258], "failed": [], "complete": True}
        self.assertEqual(self.nhem_run(state=done)[1].nhem_calls, [])
        # A cycle nobody waits for any more costs no 166 MB files.
        _, files, _, storage = self.nhem_run(hours=12 + ecmwf_ingest.GIVE_UP_HOURS + 1)
        self.assertEqual(files.nhem_calls, [])
        self.assertEqual(json.loads(storage.get(stage.done_key(CYCLE)))["nhem_failed"], [240, 252])
        # A lead given up stays given up in the next run.
        kept = {**old, "nhem": [], "nhem_failed": [240]}
        self.assertEqual(self.nhem_run(state=kept)[1].nhem_calls, [252])

    def test_hemisphere_download_uses_its_own_file_and_size_limit(self):
        from public_charts.meteogram.ecmwf_kma import MAX_BYTES, NHEM_MAX_BYTES, KmaEcmwfFiles
        with tempfile.TemporaryDirectory() as work:
            files = KmaEcmwfFiles(mock.Mock(), "secret", work)
            with mock.patch.object(files, "_download", return_value=(4, b"GRIB")) as download:
                files.get(CYCLE, 252, "nhem")
                files.get(CYCLE, 252)
            (nhem, _, large), (asia, _, small) = (call.args[:3] for call in download.call_args_list)
        self.assertEqual(nhem, apihub_ecmwf.file_path("nhem", CYCLE, 252))
        self.assertEqual(asia, apihub_ecmwf.file_path("asia", CYCLE, 252))
        self.assertEqual((large, small), (NHEM_MAX_BYTES, MAX_BYTES))

    def test_cleanup_removes_the_hemisphere_files(self):
        now = datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as out, tempfile.TemporaryDirectory() as work:
            storage = collector.LocalStorage(out)
            storage.put(stage.done_key("2026121300"), stage.state_body("2026121300", [240], [], True, nhem=[240]),
                        cache_control="x", content_type="application/json")
            key = stage.lead_key("nhem", "2026121300", 240)
            storage.put(key, b"x", cache_control="x", content_type="application/octet-stream")
            self.run_ingest(work, storage, 0, now)[0].cleanup()
            self.assertIsNone(storage.get(key))

    def test_cycles_window(self):
        now = datetime(2026, 12, 19, 5, 40, tzinfo=timezone.utc)
        self.assertEqual(ecmwf_ingest.cycles(now), ["2026121900", "2026121812"])
        self.assertEqual(ecmwf_ingest.cycles(datetime(2026, 12, 19, 18, 0, tzinfo=timezone.utc)), ["2026121912", "2026121900"])
        self.assertEqual(ecmwf_ingest.cycles(datetime(2026, 12, 19, 4, 0, tzinfo=timezone.utc)), ["2026121812"])
        # policy.ECMWF_OPEN_CYCLES: 2026122612 and 2026122712 are left to the open data.
        self.assertEqual(ecmwf_ingest.cycles(datetime(2026, 12, 26, 18, 0, tzinfo=timezone.utc)), ["2026122600"])
        self.assertEqual(ecmwf_ingest.cycles(datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)), ["2026122800"])


class ChartStageTest(unittest.TestCase):
    def test_files_use_the_staged_asia_fields_and_wait_for_a_live_ingest(self):
        now = datetime.now(timezone.utc)
        fields = {"temperature_850": decoded(280.0)}
        objects = {stage.lead_key("asia", CYCLE, 102): stage.pack(fields, CYCLE, 102)}
        with tempfile.TemporaryDirectory() as root:
            client = mock.Mock(root=root, hits=0, deadline=None)
            client._stage_reader = stage.StageReader(objects.get, state_ttl=0)
            files = apihub_ecmwf.Files(client)
            with mock.patch.object(files, "_download", side_effect=AssertionError("downloaded")):
                got = files.fields("asia", CYCLE, 102)
                self.assertEqual(float(got["temperature_850"].values[0, 0]), 280.0)
                self.assertEqual(files.fields("asia", CYCLE, 102).keys(), got.keys())  # now cached on disk
                objects[stage.done_key(CYCLE)] = stage.state_body(CYCLE, [102], [], False, now)
                with self.assertRaises(base.NotReady):
                    files.fields("asia", CYCLE, 108)
                with self.assertRaises(AssertionError):   # not a chart lead: never waits on the stage
                    files.fields("asia", CYCLE, 101)

    def test_files_use_the_staged_hemisphere_fields(self):
        now = datetime.now(timezone.utc)
        objects = {stage.lead_key("nhem", CYCLE, 240): stage.pack({"temperature_850": decoded(280.0)}, CYCLE, 240)}

        def state(**nhem):
            objects[stage.done_key(CYCLE)] = stage.state_body(CYCLE, [240, 252], [], False, now, now, **nhem)
        with tempfile.TemporaryDirectory() as root:
            client = mock.Mock(root=root, hits=0, deadline=None)
            reader = client._stage_reader = stage.StageReader(objects.get, state_ttl=0)
            files = apihub_ecmwf.Files(client)
            with mock.patch.object(files, "_download", side_effect=AssertionError("downloaded")):
                self.assertEqual(float(files.fields("nhem", CYCLE, 240)["temperature_850"].values[0, 0]), 280.0)
                state(nhem=[240])
                self.assertFalse(reader.announced(CYCLE, 252))       # the ingest is still fetching nhem 252
                with self.assertRaises(base.NotReady):
                    files.fields("nhem", CYCLE, 252)
                state(nhem=[240, 252])
                self.assertTrue(reader.announced(CYCLE, 252))
                for given_up in ({"nhem": [240], "nhem_failed": [252]}, {}):   # {}: an older ingest
                    state(**given_up)
                    self.assertTrue(reader.announced(CYCLE, 252))
                    with self.assertRaises(AssertionError):          # downloaded here, as before
                        files.fields("nhem", CYCLE, 252)


class LeaveForStageTest(unittest.TestCase):
    """A chart run that started a download itself goes back to the ingest's file as soon as there is one."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.clock, self.objects, self.requests = [0.0], {}, []
        self.staged_at = None                    # clock at which the ingest stages nhem h288
        self.listed_only = False
        stale = datetime.now(timezone.utc) - timedelta(seconds=stage.STALL_SECONDS + 60)

        def get(key):
            here = self.staged_at is not None and self.clock[0] >= self.staged_at
            if key == stage.done_key(CYCLE):
                now = datetime.now(timezone.utc)
                return stage.state_body(CYCLE, [276, 288], [], False, now, now if here else stale,
                                        nhem=[276, 288] if here else [276])
            if key == stage.lead_key("nhem", CYCLE, 288) and here and not self.listed_only:
                return stage.pack({"temperature_850": decoded(288.0)}, CYCLE, 288)
            return None

        test = self

        class Response:
            status_code = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, size):
                for start in range(120):         # 1 MB in 10 s
                    test.clock[0] += 10.0
                    yield (b"GRIB" if start == 0 else b"") + b"x" * 1_000_000

        session = mock.Mock(get=lambda *args, **kwargs: self.requests.append(self.clock[0]) or Response())
        client = mock.Mock(root=self.temp.name, hits=0, deadline=None, session=session, context={}, requests=0,
                           bytes=0, records=[])
        client._stage_reader = stage.StageReader(get, state_ttl=0, stall_seconds=stage.STALL_SECONDS)
        self.files = apihub_ecmwf.Files(client, sleep=lambda seconds: self.clock.__setitem__(0, self.clock[0] + seconds))
        for patcher in (mock.patch.object(apihub_ecmwf.time, "monotonic", lambda: self.clock[0]),
                        mock.patch.object(apihub_ecmwf, "_rates", type(apihub_ecmwf._rates)(maxlen=5)),
                        mock.patch.object(apihub_ecmwf, "decode", return_value={
                            "temperature_850": dataclasses.replace(decoded(1.0), metadata={})}),
                        mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY": "SECRET"})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def value(self):
        with contextlib.redirect_stdout(io.StringIO()) as self.out:
            return float(self.files.fields("nhem", CYCLE, 288)["temperature_850"].values[0, 0])

    def test_a_running_download_is_dropped_for_the_staged_file(self):
        self.staged_at = 300.0                   # the last attempt runs by then
        self.assertEqual(self.value(), 288.0)
        self.assertLess(self.clock[0], 300 + 2 * apihub_ecmwf.STAGE_CHECK_SECONDS + 10)
        self.assertIn("instead_of_download", self.out.getvalue())
        self.assertEqual(list(Path(self.temp.name).rglob("*.grb")), [])
        self.assertEqual(self.value(), 288.0)    # kept like a downloaded one
        self.assertEqual(self.files.client.hits, 1)

    def test_the_download_goes_on_without_a_readable_staged_file(self):
        for self.listed_only, self.staged_at in ((False, None), (True, 300.0)):
            self.assertEqual(self.value(), 1.0)
            self.assertGreater(self.clock[0], 1200)
            for path in Path(self.temp.name).rglob("*.npz"):
                path.unlink()
            self.clock[0], self.files._look_at = 0.0, 0.0

    def test_waiting_for_another_download_ends_when_the_file_is_staged(self):
        import errno
        self.staged_at, self.files.client.deadline = 40.0, 180.0
        sleep = lambda seconds: self.clock.__setitem__(0, self.clock[0] + seconds)
        busy = mock.Mock(side_effect=OSError(errno.EACCES, "locked"))
        target = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
        with mock.patch(target, busy), mock.patch.object(apihub_ecmwf.time, "sleep", sleep):
            self.assertEqual(self.value(), 288.0)
        self.assertEqual(self.requests, [])
        self.assertLess(self.clock[0], 60)


class AuxAccountTest(unittest.TestCase):
    def test_small_calls_use_the_auxiliary_key_and_host_only_when_it_is_set(self):
        from public_charts import apihub_aux
        url = "https://apihub-pub.kma.go.kr/api/typ01/url/kma_sfctm2.php"
        with mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY": "main", "KMA_APIHUB_AUTH_KEY_2": ""}):
            self.assertEqual(apihub_aux.small_key(), "main")
            self.assertEqual(apihub_aux.rehost(url, "main"), url)
        with mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY": "main", "KMA_APIHUB_AUTH_KEY_2": "aux"}):
            self.assertEqual(apihub_aux.small_key(), "aux")
            self.assertEqual(apihub_aux.pub_keys(), ["main"])       # never the general account
            with mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY_BACKUP": "backup"}):
                self.assertEqual(apihub_aux.small_keys(), ["aux", "main"])      # the backup may read ECMWF only
                with mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY_2": ""}):
                    self.assertEqual(apihub_aux.small_keys(), ["main"])
                with mock.patch.dict(os.environ, {"KMA_APIHUB_SMALL_BACKUP": "on"}):     # 12-27, user
                    self.assertEqual(apihub_aux.small_keys(), ["aux", "main", "backup"])
            with mock.patch.dict(os.environ, {"KMA_APIHUB_SMALL_BACKUP": "on"}):
                self.assertEqual(apihub_aux.small_keys(), ["aux", "main"])
            self.assertEqual(apihub_aux.rehost(url, "aux"), url.replace("apihub-pub", "apihub"))
            self.assertEqual(apihub_aux.rehost(url, "main"), url)  # the ECMWF key keeps its host
