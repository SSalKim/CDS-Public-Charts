from datetime import datetime, timedelta, timezone
import json
import os
import tempfile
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

    def get(self, cycle, lead):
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
            self.assertEqual(files.calls[:8], [0, 1, 2, 3, 4, 5, 6, 7])  # strictly in order, stops at the gap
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
            self.assertEqual(sorted(job.state[CYCLE]["leads"]), [0, 1])
            self.assertEqual(job.state[CYCLE]["failed"], set())
            self.assertFalse(json.loads(storage.get(stage.done_key(CYCLE)))["complete"])
            self.assertEqual(waits[0], 60.0)
            self.assertEqual(max(waits), 300.0)
            self.assertTrue(any(event["event"] == "ecmwf_ingest_deferred" for event in events))

    def network_run(self, leads, ready=2, deadline=1500.0):
        now = datetime(2026, 12, 21, 6, 30, tzinfo=timezone.utc)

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
        events, waits, tick = [], [], [0.0]

        def sleep(seconds):
            waits.append(seconds)
            tick[0] += seconds
        job = ecmwf_ingest.Ingest(storage, Timeouts(work.name), now=lambda: now, sleep=sleep, emit=events.append,
                                  clock=lambda: tick[0])
        with mock.patch.object(ecmwf_ingest, "addresses", return_value=["192.0.2.1"]), \
                mock.patch.object(mg, "leads", lambda model, cycle: leads):
            summary = job.run(deadline=deadline, order=[CYCLE])
        return job, storage, summary, events, waits

    def test_connection_failures_retry_soon_and_a_stuck_runner_hands_over(self):
        job, storage, summary, events, waits = self.network_run([0, 1, 2, 3])
        self.assertEqual(sorted(job.state[CYCLE]["leads"]), [0, 1])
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

    def test_connection_failures_before_the_first_lead_keep_the_run(self):
        job, _, summary, events, waits = self.network_run([0, 1], ready=0)
        self.assertNotIn("stopped", summary)
        self.assertFalse(any(event["event"] == "ecmwf_ingest_network_stuck" for event in events))
        self.assertGreater(sum(waits), 1400)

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
            status_code = 403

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

    def test_cycles_window(self):
        now = datetime(2026, 12, 19, 5, 40, tzinfo=timezone.utc)
        self.assertEqual(ecmwf_ingest.cycles(now), ["2026121900", "2026121812"])
        self.assertEqual(ecmwf_ingest.cycles(datetime(2026, 12, 19, 18, 0, tzinfo=timezone.utc)), ["2026121912", "2026121900"])
        self.assertEqual(ecmwf_ingest.cycles(datetime(2026, 12, 19, 4, 0, tzinfo=timezone.utc)), ["2026121812"])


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


class AuxAccountTest(unittest.TestCase):
    def test_small_calls_use_the_auxiliary_key_and_host_only_when_it_is_set(self):
        from public_charts import apihub_aux
        url = "https://apihub-pub.kma.go.kr/api/typ01/url/kma_sfctm2.php"
        with mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY": "main", "KMA_APIHUB_AUTH_KEY_2": ""}):
            self.assertEqual(apihub_aux.small_key(), "main")
            self.assertEqual(apihub_aux.rehost(url, "main"), url)
        with mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY": "main", "KMA_APIHUB_AUTH_KEY_2": "aux"}):
            self.assertEqual(apihub_aux.small_key(), "aux")
            self.assertEqual(apihub_aux.rehost(url, "aux"), url.replace("apihub-pub", "apihub"))
            self.assertEqual(apihub_aux.rehost(url, "main"), url)  # the ECMWF key keeps its host
