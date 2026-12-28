import json
import requests
import struct
import unittest
from datetime import datetime, timedelta, timezone

from public_charts import r2
from public_charts import release_status as rs

NOW = datetime(2026, 11, 23, 11, 0, tzinfo=timezone.utc)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 1200, 900) + b"\x00" * 40


class FakeClient:
    def __init__(self, payload=None):
        self.payload, self.writes = payload, []

    def get(self, key):
        self.assertKey(key)
        return self.payload

    def put(self, key, body, *, cache_control):
        self.assertKey(key)
        self.writes.append(json.loads(body))
        self.payload = body

    @staticmethod
    def assertKey(key):
        assert key == rs.STATUS_KEY


class FakeProbe:
    def __init__(self, times):
        self.times, self.calls = times, []

    def __call__(self, url):
        self.calls.append(url)
        return self.times.get(url)


class Clock:
    def __init__(self):
        self.value = 0.

    def __call__(self):
        return self.value


class FakeResponse:
    def __init__(self, status, body, headers):
        self.status_code, self.headers = status, headers
        self.raw = type("Raw", (), {"read": lambda _self, size: body[:size]})()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, response):
        self.response = response

    def get(self, url, **kwargs):
        return self.response


class Hosts:
    """Answers per host name; records which hosts were asked."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def get(self, url, **kwargs):
        host = url.split("/")[2] if "://" in url else url
        self.calls.append(host)
        answer = self.answers[host]
        if isinstance(answer, Exception):
            raise answer
        return answer


def status(probe, client=None, clock=None):
    # The fake answers both questions: whether a lead is out and its upload time.
    return rs.ReleaseStatus(client or FakeClient(), probe=probe, stamp=probe, wall=lambda: NOW, clock=clock or Clock(),
                            emit=lambda item: None)


class ReleaseStatusTest(unittest.TestCase):
    def test_recent_runs_skip_cycles_too_young_to_have_started(self):
        keys = {key for key, *_ in rs.recent_runs(NOW)}
        self.assertIn("kim_gdps/2026112306", keys)
        self.assertNotIn("kim_gdps/2026112312", keys)
        self.assertIn("ukmo/2026112300", keys)
        self.assertNotIn("ukmo/2026112306", keys)
        self.assertNotIn("kim_gdps/2026112118", keys)

    def test_complete_and_started_runs_get_their_times(self):
        probe = FakeProbe({
            rs.image_url("kim_gdps", "2026112300", 288): "2026-11-23T05:49:40+00:00",
            rs.image_url("kim_gdps", "2026112300", 0): "2026-11-23T03:20:54+00:00",
            rs.image_url("kim_gdps", "2026112306", 0): "2026-11-23T09:16:00+00:00",
        })
        tracker = status(probe)
        self.assertTrue(tracker.check())
        self.assertEqual(tracker.runs["kim_gdps/2026112300"],
                         {"first": "2026-11-23T03:20:54+00:00", "last": "2026-11-23T05:49:40+00:00", "leads": [0, 288]})
        self.assertEqual(tracker.runs["kim_gdps/2026112306"],
                         {"first": "2026-11-23T09:16:00+00:00", "latest": 0,
                          "latest_at": "2026-11-23T09:16:00+00:00", "leads": [0, 84]})
        self.assertNotIn("kim_rdps/2026112306", tracker.runs)

    def test_a_running_run_reports_its_furthest_lead_with_few_requests(self):
        run = "2026112300"
        times = {rs.image_url("kim_gdps", run, hour): f"2026-11-23T04:{hour % 60:02}:00+00:00"
                 for hour in range(0, 151, 3)}
        probe = FakeProbe(times)
        tracker = status(probe)
        tracker.check()
        self.assertEqual(tracker.runs["kim_gdps/" + run]["latest"], 144)
        self.assertEqual(tracker.runs["kim_gdps/" + run]["latest_at"], times[rs.image_url("kim_gdps", run, 144)])
        asked = [url for url in probe.calls if f"_{run}." in url and "kim_gdps" in url]
        self.assertLessEqual(len(asked), 2 + 6, "last, first and a binary search over 48 leads")
        for hour in range(153, 241, 3):
            times[rs.image_url("kim_gdps", run, hour)] = "2026-11-23T05:00:00+00:00"
        probe.calls.clear()
        tracker.check()
        self.assertEqual(tracker.runs["kim_gdps/" + run]["latest"], 240)
        self.assertEqual(tracker.runs["kim_gdps/" + run]["latest_at"], "2026-11-23T05:00:00+00:00")
        probe.calls.clear()
        tracker.check()
        self.assertEqual(tracker.runs["kim_gdps/" + run]["latest_at"], "2026-11-23T05:00:00+00:00",
                         "an unchanged lead keeps the time it first appeared")
        searched = [url for url in probe.calls if f"_{run}." in url and "kim_gdps" in url]
        self.assertFalse(any(f"_s{hour:03}_" in url for url in searched for hour in range(12, 144, 12)),
                         "the search starts above the lead already seen")
        times[rs.image_url("kim_gdps", run, 288)] = "2026-11-23T05:49:40+00:00"
        tracker.check()
        self.assertNotIn("latest", tracker.runs["kim_gdps/" + run])
        self.assertNotIn("latest_at", tracker.runs["kim_gdps/" + run])
        self.assertEqual(tracker.runs["kim_gdps/" + run]["last"], "2026-11-23T05:49:40+00:00")

    def test_finished_runs_are_not_asked_again(self):
        probe = FakeProbe({rs.image_url("ecmwf", "2026112300", 240): "2026-11-23T06:58:22+00:00",
                           rs.image_url("ecmwf", "2026112300", 0): "2026-11-23T05:51:25+00:00"})
        tracker = status(probe)
        tracker.check()
        probe.calls.clear()
        self.assertFalse(tracker.check())
        self.assertNotIn(rs.image_url("ecmwf", "2026112300", 240), probe.calls)
        self.assertNotIn(rs.image_url("ecmwf", "2026112300", 0), probe.calls)

    def test_load_keeps_recent_runs_and_drops_old_ones(self):
        published = {"schema": 1, "generated_at": "x", "runs": {
            "ukmo/2026112300": {"first": "a", "last": "b", "leads": [0, 144]},
            "ukmo/2026112000": {"first": "a", "last": "b", "leads": [0, 144]}}}
        tracker = status(FakeProbe({}), client=FakeClient(json.dumps(published).encode()))
        tracker.load()
        self.assertEqual(set(tracker.runs), {"ukmo/2026112300"})

    def test_a_new_process_does_not_rewrite_a_file_written_minutes_ago(self):
        for minutes, writes in ((4, 0), (11, 1)):
            client, clock = FakeClient(), Clock()
            tracker = status(FakeProbe({}), client=client, clock=clock)
            stamp = (tracker.wall() - timedelta(minutes=minutes)).isoformat()
            client.payload = json.dumps({"schema": 1, "generated_at": stamp, "runs": {}}).encode()
            tracker.load()
            tracker.check = lambda: False
            tracker.tick()
            self.assertEqual(len(client.writes), writes)

    def test_tick_writes_on_change_and_on_refresh_only(self):
        client, clock = FakeClient(), Clock()
        probe = FakeProbe({rs.image_url("kim_ldps", "2026112300", 48): "2026-11-23T04:47:18+00:00",
                           rs.image_url("kim_ldps", "2026112300", 0): "2026-11-23T03:52:25+00:00"})
        tracker = status(probe, client=client, clock=clock)
        tracker.tick()
        self.assertEqual(len(client.writes), 1)
        self.assertEqual(client.writes[0]["runs"]["kim_ldps/2026112300"]["last"], "2026-11-23T04:47:18+00:00")
        self.assertEqual(client.writes[0]["schema"], 1)
        clock.value = 100
        tracker.tick()
        self.assertEqual(len(client.writes), 1)
        clock.value = rs.REFRESH_SECONDS + 1
        tracker.tick()
        self.assertEqual(len(client.writes), 2)

    def test_ask_reads_last_modified_and_keeps_missing_apart_from_failed(self):
        ok = FakeSession(FakeResponse(206, PNG, {"Last-Modified": "Mon, 23 Nov 2026 03:20:54 GMT"}))
        self.assertEqual(rs.ask("u", session=ok), ("ok", "2026-11-23T03:20:54+00:00"))
        self.assertEqual(rs.ask("u", session=FakeSession(FakeResponse(206, PNG, {}))), ("ok", None))
        page = FakeSession(FakeResponse(200, b"<html>not found</html>" + b" " * 60, {}))
        self.assertEqual(rs.ask("u", session=page), ("missing", None))
        self.assertEqual(rs.ask("u", session=FakeSession(FakeResponse(404, b"", {}))), ("missing", None))
        self.assertEqual(rs.ask("u", session=FakeSession(FakeResponse(429, b"", {}))), ("failed", "http429"))
        self.assertEqual(rs.ask("u", session=Hosts({"u": requests.ConnectionError("x")})), ("failed", "ConnectionError"))

    def test_dmdw_says_whether_a_lead_is_out_and_data_kma_only_gives_its_time(self):
        image = FakeResponse(206, PNG, {"Last-Modified": "Tue, 22 Dec 2026 17:20:05 GMT"})
        hosts = Hosts({"dmdw.kma.go.kr": image, "data.kma.go.kr": image})
        prober = rs.Prober(session=hosts, now=lambda: NOW)
        url = rs.image_url("kim_rdps", "2026122212", 108)
        self.assertEqual(prober.exists(url), NOW.isoformat())    # dmdw's own header is not trusted
        self.assertEqual(hosts.calls, ["dmdw.kma.go.kr"])
        self.assertEqual(prober.upload_time(url), "2026-12-22T17:20:05+00:00")
        self.assertEqual(hosts.calls, ["dmdw.kma.go.kr", "data.kma.go.kr"])
        absent = rs.Prober(session=Hosts({"dmdw.kma.go.kr": FakeResponse(404, b"", {})}))
        self.assertIsNone(absent.exists(url))
        broken = rs.Prober(session=Hosts({"dmdw.kma.go.kr": requests.ReadTimeout("slow")}))
        with self.assertRaises(rs.ProbeFailed) as failed:
            broken.exists(url)
        self.assertTrue(failed.exception.reasons[0].startswith("dmdw:timeout"))

    def test_data_kma_is_asked_one_at_a_time_and_left_alone_after_failures(self):
        clock = Clock()
        gate = rs.DataGate(clock=clock)
        calls = []

        def failing():
            calls.append(1)
            return "failed", "http403"

        self.assertEqual(gate(failing), ("failed", "http403"))
        self.assertEqual(gate(failing), ("failed", "backoff"))    # not sent: backing off for 2 min
        clock.value = 121
        gate(failing)
        clock.value = 121 + 239
        self.assertEqual(gate(failing), ("failed", "backoff"))    # 4 min after the second failure
        self.assertEqual(len(calls), 2)
        clock.value = 121 + 241
        self.assertEqual(gate(lambda: ("ok", "t")), ("ok", "t"))
        self.assertEqual(gate.failures, 0)

    def test_dmdw_questions_per_check_are_capped(self):
        hosts = Hosts({"dmdw.kma.go.kr": FakeResponse(404, b"", {})})
        prober = rs.Prober(session=hosts)
        url = rs.image_url("kim_gdps", "2026122212", 216)
        for _ in range(rs.MIRROR_MAX_PER_CHECK):
            prober.exists(url)
        with self.assertRaises(rs.ProbeFailed):
            prober.exists(url)
        self.assertEqual(len(hosts.calls), rs.MIRROR_MAX_PER_CHECK)

    def test_the_progress_follows_every_lead_kma_draws(self):
        # 12-29 03:12 KST: the timetable stood at ECMWF +60 h while KMA had +69 h out (12-hourly search).
        run, wall = "2026122812", datetime(2026, 12, 28, 18, 14, tzinfo=timezone.utc)
        for model, reached, shown in (("ecmwf", 69, 69), ("ukmo", 90, 90), ("ukmo", 107, 96), ("kim_gdps", 252, 252),
                                      ("kim_rdps", 101, 99), ("kim_ldps", 47, 47)):
            drawn = {rs.image_url(model, run, hour) for hour in rs.STREAMS[model][3] if hour <= reached}
            probe = FakeProbe({url: wall.isoformat() for url in drawn})
            tracker = rs.ReleaseStatus(FakeClient(), probe=probe, stamp=probe, wall=lambda: wall, clock=Clock(),
                                       emit=lambda item: None)
            tracker.check()
            self.assertEqual(tracker.runs[f"{model}/{run}"]["latest"], shown, model)
        for model, (_, _, cycles, leads) in rs.STREAMS.items():
            for first, last in cycles.values():
                self.assertIn(first, leads)
                self.assertIn(last, leads, model)

    def test_a_lead_that_does_not_answer_never_hides_the_leads_after_it(self):
        # 12-22 12Z: KMA had KIM RDAPS out to +120 h while the timetable stayed at +96 h.
        run, wall = "2026122212", datetime(2026, 12, 22, 17, 30, tzinfo=timezone.utc)
        out = {rs.image_url("kim_rdps", run, hour) for hour in range(0, 109, 3)}
        failing = {rs.image_url("kim_rdps", run, 120)}

        def probe(url):
            if url in failing:
                raise rs.ProbeFailed(["dmdw:timeout5s"])
            return wall.isoformat() if url in out else None

        stamps, events, history = [], [], []

        def stamp(url):
            stamps.append(url)
            return None    # data.kma.go.kr gives no time now

        tracker = rs.ReleaseStatus(FakeClient(), probe=probe, stamp=stamp, wall=lambda: wall, clock=Clock(),
                                   emit=events.append)
        key = f"kim_rdps/{run}"
        tracker.runs[key] = {"first": "2026-12-22T15:50:00+00:00", "latest": 96,
                             "latest_at": "2026-12-22T17:14:48+00:00", "leads": [0, 120]}
        tracker.check()
        self.assertEqual((tracker.runs[key]["latest"], tracker.runs[key]["latest_at"]), (108, wall.isoformat()))
        self.assertNotIn("last", tracker.runs[key])
        self.assertTrue(tracker.active())
        self.assertTrue(any(event.get("failures") for event in events if event["event"] == "kma_release_requests"))
        self.assertEqual(stamps, [])    # nothing new to time: data.kma.go.kr not asked
        # The last lead answers on dmdw; without data.kma.go.kr's time it keeps the time it was seen,
        # marked, and the measured timetable does not take it.
        failing.clear()
        out.add(rs.image_url("kim_rdps", run, 120))
        tracker.check()
        entry = tracker.runs[key]
        self.assertEqual((entry["last"], entry["last_seen"]), (wall.isoformat(), True))
        self.assertEqual(len(stamps), 1)

        class History:
            def note(self, *args):
                history.append(args)

            def save(self):
                pass

        tracker.history = History()
        tracker.write()
        self.assertFalse([item for item in history if item[0] == "kim_rdps" and item[5] == "last"])
        # A later check asks data.kma.go.kr again once STAMP_RETRY_SECONDS have passed.
        tracker.stamp = lambda url: "2026-12-22T17:20:31+00:00"
        tracker.check()
        self.assertTrue(tracker.runs[key].get("last_seen"))
        tracker.clock.value = rs.STAMP_RETRY_SECONDS + 1
        tracker.check()
        self.assertEqual(tracker.runs[key]["last"], "2026-12-22T17:20:31+00:00")
        self.assertNotIn("last_seen", tracker.runs[key])

    def test_the_chart_gate_asks_dmdw_first_and_data_kma_only_when_dmdw_fails(self):
        from public_charts import kma_gate
        key = ("ecmwf", "2026122212", 240, "gph500", "asia")
        image = FakeResponse(206, b"GIF89a" + struct.pack("<HH", 900, 700) + b"\x00" * 60, {})
        found = Hosts({"dmdw.kma.go.kr": image})
        self.assertTrue(kma_gate.probe_kma(key, session=found))
        self.assertEqual(found.calls, ["dmdw.kma.go.kr"])
        absent = Hosts({"dmdw.kma.go.kr": FakeResponse(404, b"", {})})
        self.assertIsNone(kma_gate.probe_kma(key, session=absent))
        self.assertEqual(absent.calls, ["dmdw.kma.go.kr"])
        down = Hosts({"dmdw.kma.go.kr": requests.ConnectionError("x"), "data.kma.go.kr": image})
        self.assertTrue(kma_gate.probe_kma(key, session=down))
        self.assertEqual(down.calls, ["dmdw.kma.go.kr", "data.kma.go.kr"])

    def test_the_chart_gate_backs_off_data_kma_and_shares_its_limit_with_the_timetable(self):
        from public_charts import kma_gate
        key = ("ukmo", "2026122300", 0, "acptot", "hkor")
        gate = kma_gate.DataGate(clock=Clock())
        dead = Hosts({"dmdw.kma.go.kr": requests.ReadTimeout("x"), "data.kma.go.kr": requests.ReadTimeout("x")})
        for _ in range(3):
            self.assertIsNone(kma_gate.probe_kma(key, session=dead, data_gate=gate))
        # One failed answer, then data.kma.go.kr rests; dmdw is still asked every time.
        self.assertEqual(dead.calls.count("data.kma.go.kr"), 1)
        self.assertEqual(dead.calls.count("dmdw.kma.go.kr"), 3)
        closing = Hosts({"dmdw.kma.go.kr": requests.ReadTimeout("x")})
        self.assertIsNone(kma_gate.probe_kma(key, session=closing, data_gate=kma_gate.DataGate(),
                                             cancelled=lambda: True))
        self.assertEqual(closing.calls, ["dmdw.kma.go.kr"])
        self.assertIs(rs.ReleaseStatus(FakeClient()).prober.gate, kma_gate.DATA_GATE)

    def test_status_key_is_an_allowed_r2_object(self):
        self.assertTrue(r2.KEY_PATTERN.fullmatch(rs.STATUS_KEY))


if __name__ == "__main__":
    unittest.main()
