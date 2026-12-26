import io
import json
import os
from collections import deque
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import eccodes as ec
import numpy as np
import requests

from public_charts import apihub_ecmwf as apihub
from public_charts import monitor, policy, sources
from public_charts.sources import Decoded, NotReady, Provider

KEY = "SECRET-TEST-KEY"
CYCLE = "2026121800"


def message(parameter, value, *, level=None, hour=252, cycle=CYCLE):
    """One GRIB1 field (ECMWF table 128) on the APIHUB nhem grid (0.25 deg, 0-90N, north first)."""
    handle = ec.codes_grib_new_from_samples("regular_ll_pl_grib1" if level else "regular_ll_sfc_grib1")
    try:
        for name, setting in dict(Ni=1440, Nj=361, latitudeOfFirstGridPointInDegrees=90.,
                                  latitudeOfLastGridPointInDegrees=0., longitudeOfFirstGridPointInDegrees=0.,
                                  longitudeOfLastGridPointInDegrees=359.75, iDirectionIncrementInDegrees=.25,
                                  jDirectionIncrementInDegrees=.25, table2Version=128,
                                  indicatorOfParameter=parameter, dataDate=int(cycle[:8]),
                                  dataTime=int(cycle[8:]) * 100, stepRange=str(hour)).items():
            ec.codes_set(handle, name, setting)
        if level:
            ec.codes_set(handle, "level", level)
        ec.codes_set_values(handle, np.full(1440 * 361, float(value)))
        return ec.codes_get_message(handle)
    finally:
        ec.codes_release(handle)


def nhem_file(hour=252):
    # msl 151, tp 228 (run total, m), t 130, r 157, gh 156 (gpm)
    return b"".join([message(151, 101000, hour=hour), message(228, .012, hour=hour),
                     message(130, 280, level=850, hour=hour), message(157, 50, level=850, hour=hour),
                     message(156, 5500, level=500, hour=hour), message(156, 110, level=1000, hour=hour)])


class Response:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def iter_content(self, size):
        if isinstance(self.body, Exception):
            raise self.body
        for start in range(0, len(self.body), size):
            yield self.body[start:start + size]

    @property
    def content(self):
        return b"".join(self.iter_content(1000))


class SlowResponse(Response):
    """Sends ``body`` in 1 kB chunks while a fake clock runs 70 s per chunk."""

    def __init__(self, body, clock):
        super().__init__(200, body)
        self.clock = clock

    def iter_content(self, size):
        for start in range(0, len(self.body), 1024):
            self.clock[0] += 70.0
            yield self.body[start:start + 1024]


class Session:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def get(self, url, params=None, **_):
        self.calls.append(params["file"])
        reply = self.replies.pop(0)
        return reply if isinstance(reply, Response) else Response(200, reply)


class Client:
    def __init__(self, root, session):
        self.root, self.session = Path(root), session
        self.requests = self.bytes = self.hits = 0
        self.records, self.deadline, self.context = [], None, {"model": "ecmwf"}


@mock.patch("public_charts.apihub_ecmwf.time.sleep", lambda _: None)
@mock.patch.dict(os.environ, {"ECMWF_APIHUB": "on", "KMA_APIHUB_AUTH_KEY": KEY})
class ApihubEcmwfTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "grib-cache"
        self.root.mkdir()

    def test_switch_only_for_ecmwf_00_12_with_key(self):
        self.assertTrue(apihub.use("ecmwf", "2026121812"))
        self.assertFalse(apihub.use("ecmwf", "2026121806"))
        self.assertFalse(apihub.use("aifs", "2026121800"))
        self.assertEqual(apihub.tag("ecmwf", CYCLE), "ecmwf-kma")
        with mock.patch.dict(os.environ, {"ECMWF_APIHUB": ""}):
            self.assertFalse(apihub.use("ecmwf", CYCLE))
            self.assertEqual(apihub.tag("ecmwf", CYCLE), "ecmwf")
        with mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY": ""}):
            self.assertFalse(apihub.use("ecmwf", CYCLE))

    def test_backup_key_takes_a_file_the_main_key_is_refused(self):
        from public_charts import apihub_aux
        asked, main_status = [], [403]
        said = json.dumps({"result": {"status": 403, "message": f"한도를 초과하였습니다. {KEY}"}}).encode()

        class Closable(Response):
            def close(self):
                pass

        class KeySession:
            def get(self, url, params=None, **_):
                asked.append(params["authKey"])
                return Closable(200, nhem_file()) if params["authKey"] == "BACKUP" else Closable(main_status[0], said)

        with mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY_BACKUP": "BACKUP"}):
            self.assertEqual(apihub_aux.pub_keys(), [KEY, "BACKUP"])
            self.assertTrue(apihub.probe(KeySession(), CYCLE, 252))
            self.assertEqual(asked, [KEY, "BACKUP"])
            out = io.StringIO()
            with redirect_stdout(out):
                fields = apihub.fetch(Client(self.root, KeySession()), CYCLE, 252, {"pressure_msl"}, "nhem")
            self.assertEqual(asked, [KEY, "BACKUP"] * 2)
            self.assertIn("pressure_msl", fields)
            self.assertIn('{"event": "apihub_key_refused", "status": 403, "keys_left": 1, '
                          '"message": "한도를 초과하였습니다. ***"}', out.getvalue())
            self.assertNotIn(KEY, out.getvalue())
            self.assertNotIn("BACKUP", out.getvalue())
            asked.clear()
            main_status[0] = 503            # a server error is no refusal: the key stays
            self.assertIsNone(apihub.probe(KeySession(), CYCLE, 252))
            self.assertEqual(asked, [KEY])
        with mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY_BACKUP": KEY}):
            self.assertEqual(apihub_aux.pub_keys(), [KEY])          # the same key twice is one key
        with mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY": "", "KMA_APIHUB_AUTH_KEY_BACKUP": "BACKUP"}):
            self.assertTrue(apihub.use("ecmwf", CYCLE))

    def test_file_path(self):
        self.assertEqual(apihub.file_path("nhem", "2026121712", 252),
                         "/ARCV/GRIB/MODL/ECMW/T127/202612/1712/e025_v025_hfp_nhem_h252.202612171200.gb1")
        self.assertEqual(apihub.file_path("asia", "2026121712", 6, ext=True),
                         "/ARCV/GRIB/MODL/ECMW/T127/202612/1712/e010_v025_hfp_ext_asia_h006.202612171200.gb2")

    def test_specific_humidity_inverts_the_ifs_relative_humidity(self):
        t, p, q = np.array([300., 270., 240.]), 85000., np.array([.015, .002, .0002])
        vapour = p * q / (.621981 + (1 - .621981) * q)
        rh = 100 * vapour / apihub.saturation_pressure(t)
        np.testing.assert_allclose(apihub.specific_humidity(rh, t, p), q, rtol=1e-3)

    def test_download_decodes_open_data_conventions_and_never_records_the_key(self):
        session = Session([Response(504, b""), Response(200, requests.ConnectionError("chunked")), nhem_file(),
                           nhem_file(240)])
        client = Client(self.root, session)
        out = io.StringIO()
        with redirect_stdout(out):
            fields = apihub.fetch(client, CYCLE, 252, {"pressure_msl", "precipitation", "geopotential_500",
                                                         "specific_humidity_850", "temperature_850", "geopotential_1000"}, "nhem")
            again = apihub.fetch(client, CYCLE, 252, {"precipitation"}, "nhem")
            previous = apihub.fetch(client, CYCLE, 240, {"precipitation"}, "nhem")
        self.assertEqual(len(session.calls), 4)  # two retries, then one download per lead
        lat, lon = apihub.axes("nhem")
        rain = fields["precipitation"]
        np.testing.assert_array_equal(rain.latitude, lat)
        np.testing.assert_array_equal(rain.longitude, lon)
        self.assertEqual((rain.metadata["startStep"], rain.metadata["endStep"], rain.metadata["stepType"]),
                         (0, 252, "accum"))
        self.assertAlmostEqual(float(rain.values.mean()), 12, places=3)
        self.assertAlmostEqual(float(fields["geopotential_500"].values.mean()), 5500 * sources.GRAVITY, places=0)
        self.assertGreater(float(fields["specific_humidity_850"].values.mean()), .002)
        # Rain over the window is the difference of two run totals, as with the open data.
        window = sources.rainfall_interval(again["precipitation"], previous["precipitation"], 252, 12)
        self.assertAlmostEqual(float(window.mean()), 0, places=3)
        text = out.getvalue() + json.dumps(client.records) + " ".join(str(path) for path in self.root.rglob("*"))
        self.assertNotIn(KEY, text)
        self.assertEqual(client.records[0]["file"], apihub.file_path("nhem", CYCLE, 252))

    def test_leads_share_one_decoded_cache_and_download_each_file_once(self):
        # 12-21 12Z: lead 264 downloaded nhem 252 again, which lead 252 had just fetched into its own workspace.
        shared = Path(self.temp.name) / "shared"
        session = Session([nhem_file(252), nhem_file(240), nhem_file(264)])
        lead252 = Client(Path(self.temp.name) / "lead252" / "grib-cache", session)
        lead264 = Client(Path(self.temp.name) / "lead264" / "grib-cache", session)
        with mock.patch.dict(os.environ, {apihub.SHARED_ENV: str(shared)}), redirect_stdout(io.StringIO()):
            for client, hours in ((lead252, (252, 240)), (lead264, (264, 252))):
                for hour in hours:
                    apihub.fetch(client, CYCLE, hour, {"precipitation"}, "nhem")
        self.assertEqual([path.rsplit("_h", 1)[1][:3] for path in session.calls], ["252", "240", "264"])
        self.assertEqual(lead264.hits, 1)
        self.assertEqual(sorted(path.name for path in (shared / CYCLE).glob("*.npz")),
                         ["nhem-240.npz", "nhem-252.npz", "nhem-264.npz"])
        self.assertEqual(list(shared.rglob("*.tmp")) + list(shared.rglob("*.grb")), [])
        self.assertFalse((lead252.root / apihub.DIRECTORY).exists())
        # Without the variable each client keeps its own cache, as before.
        alone = Client(Path(self.temp.name) / "alone" / "grib-cache", Session([nhem_file(252)]))
        with redirect_stdout(io.StringIO()):
            apihub.fetch(alone, CYCLE, 252, {"precipitation"}, "nhem")
        self.assertTrue((alone.root / apihub.DIRECTORY / CYCLE / "nhem-252.npz").exists())

    def test_a_torn_or_partial_shared_file_is_never_read(self):
        shared = Path(self.temp.name) / "shared"
        client = Client(Path(self.temp.name) / "lead" / "grib-cache", Session([nhem_file(252), nhem_file(252)]))
        with mock.patch.dict(os.environ, {apihub.SHARED_ENV: str(shared)}), redirect_stdout(io.StringIO()):
            apihub.fetch(client, CYCLE, 252, {"precipitation"}, "nhem")
            path = shared / CYCLE / "nhem-252.npz"
            path.write_bytes(path.read_bytes()[:100])   # another writer cut short: the hash no longer matches
            fields = apihub.fetch(client, CYCLE, 252, {"precipitation"}, "nhem")
        self.assertEqual(len(client.session.calls), 2)
        self.assertAlmostEqual(float(fields["precipitation"].values.mean()), 12, places=3)

    def test_shared_cache_drops_the_oldest_files_above_its_limit(self):
        shared = Path(self.temp.name) / "shared"
        session = Session([nhem_file(hour) for hour in (240, 252, 264)])
        client = Client(Path(self.temp.name) / "lead" / "grib-cache", session)
        with mock.patch.dict(os.environ, {apihub.SHARED_ENV: str(shared)}), redirect_stdout(io.StringIO()):
            apihub.fetch(client, CYCLE, 240, {"precipitation"}, "nhem")
            size = (shared / CYCLE / "nhem-240.npz").stat().st_size
            with mock.patch.object(apihub, "SHARED_MAX_BYTES", int(size * 2.5)):
                for hour in (252, 264):
                    os.utime(shared / CYCLE / f"nhem-{hour - 12:03}.npz", (1, 1))
                    apihub.fetch(client, CYCLE, hour, {"precipitation"}, "nhem")
        names = sorted(path.name for path in (shared / CYCLE).iterdir())
        self.assertEqual(names, ["nhem-252.json", "nhem-252.npz", "nhem-264.json", "nhem-264.npz"])

    def test_unpublished_file_waits_then_falls_back_after_the_cycle_is_old(self):
        session = Session([b"file is not exist " + KEY.encode(), b"file is not exist"])
        client = Client(self.root, session)
        files = apihub.Files(client, now=lambda: datetime(2026, 12, 18, 6, tzinfo=timezone.utc))
        with self.assertRaises(sources.NotReady):
            files.fields("nhem", CYCLE, 252)
        self.assertTrue(apihub.use("ecmwf", CYCLE, self.root))
        files.now = lambda: datetime(2026, 12, 18, 10, tzinfo=timezone.utc)
        with redirect_stdout(io.StringIO()), self.assertRaises(sources.NotReady):
            files.fields("nhem", CYCLE, 252)
        self.assertFalse(apihub.use("ecmwf", CYCLE, self.root))
        self.assertEqual(apihub.tag("ecmwf", CYCLE, self.root), "ecmwf")

    def test_hard_error_falls_back_without_the_key(self):
        client = Client(self.root, Session([b"<html>error authKey=" + KEY.encode()]))
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(sources.NotReady) as raised:
            apihub.fetch(client, CYCLE, 252, {"pressure_msl"}, "nhem")
        self.assertFalse(apihub.use("ecmwf", CYCLE, self.root))
        marker = (self.root / apihub.DIRECTORY / f"fallback-{CYCLE}").read_text(encoding="utf-8")
        self.assertNotIn(KEY, marker + out.getvalue() + str(raised.exception))

    def test_provider_routes_only_apihub_cycles(self):
        client = Client(self.root, Session([]))
        with mock.patch.object(apihub, "fetch", return_value={"x": 1}) as routed:
            self.assertEqual(sources.Provider("ecmwf", client).fetch(CYCLE, 252, {"x"}), {"x": 1})
            self.assertEqual(routed.call_args.args[-1], "nhem")
            sources.Provider("ecmwf", client, apihub="asia").fetch(CYCLE, 6, {"x"})
            self.assertEqual(routed.call_args.args[-1], "asia")
            with mock.patch.object(sources.Provider, "_mirrors", return_value={"open": 1}):
                self.assertEqual(sources.Provider("ecmwf", client).fetch("2026121806", 6, {"x"}), {"open": 1})
                self.assertEqual(sources.Provider("ecmwf", client, apihub=False).fetch(CYCLE, 6, {"x"}), {"open": 1})
            self.assertEqual(routed.call_count, 2)

    def test_a_cycle_left_to_the_open_data_never_asks_apihub(self):
        """policy.ECMWF_OPEN_CYCLES: the base from 0.25 deg, the Korea map from 0.1 deg once that is out."""
        cycle = CYCLE
        with mock.patch.object(policy, "ECMWF_OPEN_CYCLES", frozenset({cycle})), \
                mock.patch.object(apihub.Files, "fields", side_effect=NotReady("not staged")) as files:
            self.assertFalse(apihub.use("ecmwf", cycle))
            self.assertTrue(apihub.korea("ecmwf", cycle))
            self.assertTrue(apihub.covers("ecmwf", cycle))    # these leads stay off the helper
            self.assertTrue(all("0p25" in url for url, _ in monitor.probe_sources(
                {"model": "ecmwf", "cycle": cycle, "hour": 252})))
            with tempfile.TemporaryDirectory() as root:
                client = Client(root, None)
                with mock.patch.object(apihub, "age", return_value=apihub.FINE_AFTER / 2), \
                        mock.patch.object(Provider, "ecmwf_fine", side_effect=AssertionError("Too early")), \
                        self.assertRaises(NotReady):
                    apihub.korea_fields(client, cycle, 252, {"pressure_msl"})
                lat, lon = apihub.axes("asia")
                fine = {"pressure_msl": Decoded(np.ones((len(lat), len(lon))), lat, lon, {})}
                with mock.patch.object(apihub, "age", return_value=apihub.FINE_AFTER), \
                        mock.patch.object(Provider, "ecmwf_fine", return_value=fine):
                    self.assertEqual(set(apihub.korea_fields(client, cycle, 252, {"pressure_msl"})), {"pressure_msl"})
            files.assert_not_called()    # neither APIHUB nor its stage

    def test_an_open_cycle_draws_korea_from_the_quarter_degree_first_and_again_from_the_fine_one(self):
        row = {"model": "ecmwf", "cycle": CYCLE, "hour": 252, "product": "gph500", "domain": "hkor",
               "render_version": policy.render_version(CYCLE, "ecmwf", "gph500", "hkor"),
               "file_id": f"r2_ecmw2_hkor_gph500_s252_{CYCLE}_0123456789abcdef"}
        fine = {**row, "file_id": row["file_id"].replace("ecmw2", "ecmw1")}
        asia = {**row, "domain": "asia", "file_id": row["file_id"].replace("hkor", "asia")}
        opened = mock.patch.object(policy, "ECMWF_OPEN_CYCLES", frozenset({CYCLE}))
        for hours, korea, current in ((8, False, True), (9.5, True, False), (14, True, False), (15, True, True)):
            with self.subTest(hours=hours), mock.patch.object(apihub, "age", return_value=timedelta(hours=hours)):
                with opened:
                    self.assertEqual(apihub.korea("ecmwf", CYCLE), korea)
                    self.assertEqual(policy.render_is_current(row), current)
                    self.assertTrue(policy.render_is_current(fine) and policy.render_is_current(asia))
                self.assertTrue(apihub.korea("ecmwf", CYCLE) and policy.render_is_current(row))    # other cycles

    def test_a_lead_out_of_work_budget_keeps_the_fine_korea_map(self):
        for error, coarse in ((sources.SourceDeferred(), False), (NotReady("not indexed"), True)):
            with self.subTest(error=str(error)), tempfile.TemporaryDirectory() as root, \
                    mock.patch.object(policy, "ECMWF_OPEN_CYCLES", frozenset({CYCLE})), \
                    mock.patch.object(apihub, "age", return_value=apihub.FINE_UNTIL), \
                    mock.patch.object(Provider, "ecmwf_fine", side_effect=error):
                with self.assertRaises(NotReady):
                    apihub.korea_fields(Client(root, None), CYCLE, 252, {"pressure_msl"})
                self.assertEqual(apihub.korea("ecmwf", CYCLE, root), not coarse)

    def test_monitor_probes_apihub_first(self):
        from public_charts import monitor
        urls = monitor.probe_sources({"model": "ecmwf", "cycle": CYCLE, "hour": 252})
        self.assertEqual(urls[0][1], "apihub")
        self.assertNotIn(KEY, urls[0][0])
        self.assertEqual(urls[1][1], "ecmwf")
        with mock.patch.dict(os.environ, {"ECMWF_APIHUB": ""}):
            self.assertEqual(monitor.probe_sources({"model": "ecmwf", "cycle": CYCLE, "hour": 252})[0][1], "ecmwf")

    def test_trickling_transfer_is_cut_and_asked_again_except_on_the_last_attempt(self):
        clock = [0.0]
        session = Session([SlowResponse(nhem_file(), clock), nhem_file()])
        client = Client(self.root, session)
        out = io.StringIO()
        with mock.patch.object(apihub.time, "monotonic", lambda: clock[0]), redirect_stdout(out):
            fields = apihub.fetch(client, CYCLE, 252, {"pressure_msl"}, "nhem")
        self.assertIn("pressure_msl", fields)
        self.assertEqual(len(session.calls), 2)
        retries = [json.loads(line) for line in out.getvalue().splitlines() if "apihub_ecmwf_retry" in line]
        self.assertEqual([retry["error"] for retry in retries], ["SlowTransfer"])
        # The last attempt is never cut: a server slow for everyone still delivers.
        shutil.rmtree(self.root / apihub.DIRECTORY, ignore_errors=True)
        session = Session([SlowResponse(nhem_file(), clock)])
        with mock.patch.object(apihub, "ATTEMPTS", 1), mock.patch.object(apihub.time, "monotonic", lambda: clock[0]), \
                redirect_stdout(io.StringIO()):
            self.assertIn("pressure_msl", apihub.fetch(Client(self.root, session), CYCLE, 252, {"pressure_msl"}, "nhem"))

    def test_check_rate(self):
        total = apihub.FILE_BYTES["asia"]
        with mock.patch.object(apihub.time, "monotonic", lambda: 61.0), \
                mock.patch.object(apihub, "_rates", deque(maxlen=5)) as rates:
            apihub.check_rate(130 * 1024 * 1024, 0.0)                  # fast enough
            apihub.check_rate(1024, 0.0, guard=False)                  # last attempt: never cut
            apihub.check_rate(60_000_000, 0.0, total=total)            # slow, but nearly there
            with self.assertRaises(apihub.SlowTransfer):
                apihub.check_rate(18_000_000, 0.0, total=total)        # 170 s to go, a new one takes about 30
            with self.assertRaises(apihub.SlowTransfer):
                apihub.check_rate(18_000_000, 0.0)                     # unknown size
            rates.extend([300_000.0] * 5)
            apihub.check_rate(18_000_000, 0.0, total=total)            # slow for everyone: a new one is no faster
            rates.extend([9_000_000.0] * 5)
            with self.assertRaises(apihub.SlowTransfer):
                apihub.check_rate(40_000_000, 0.0, total=total)        # this one only: 43 s against 8
            apihub.note_rate(100, 0.0)                                 # a "not exist" answer is no sample
            self.assertEqual(list(rates), [9_000_000.0] * 5)
            self.assertTrue(issubclass(apihub.SlowTransfer, requests.RequestException))
        with mock.patch.object(apihub.time, "monotonic", lambda: 20.0):
            apihub.check_rate(1024, 0.0)                               # too early to judge

    def test_check_rate_judges_the_recent_rate(self):
        total, clock = apihub.FILE_BYTES["nhem"], [0.0]

        def run(sizes):
            """Second at which a transfer with these sizes after 1, 2, ... seconds is cut, or None."""
            marks = []
            for clock[0], size in enumerate(sizes, 1):
                try:
                    apihub.check_rate(size, 0.0, total=total, marks=marks)
                except apihub.SlowTransfer:
                    return clock[0]
            return None
        with mock.patch.object(apihub.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(apihub, "_rates", deque([8_000_000.0] * 5, maxlen=5)):
            fast_then_trickle = [min(second * 6_000_000, 120_000_000 + (second - 20) * 100_000) if second > 20
                                 else second * 6_000_000 for second in range(1, 460)]
            self.assertLessEqual(run(fast_then_trickle), 45)       # by its average it looks nearly done
            slow_then_fast = [second * 200_000 if second < 20 else 4_000_000 + (second - 20) * 8_000_000
                              for second in range(1, 41)]
            self.assertIsNone(run(slow_then_fast))                 # it has recovered: leave it alone
            total = apihub.FILE_BYTES["asia"]
            nearly_done = [second * 5_000_000 if second < 9 else 45_000_000 + (second - 9) * 600_000
                           for second in range(1, 47)]
            self.assertIsNone(run(nearly_done))                    # less to go than RESTART_SECONDS

    def test_apihub_cycles_are_probed_every_minute_from_6_45(self):
        from public_charts import policy
        start = datetime.strptime(CYCLE, "%Y%m%d%H").replace(tzinfo=timezone.utc)
        self.assertEqual(policy.source_probe_wait("ecmwf", CYCLE, start + timedelta(hours=6, minutes=45)), 0)
        self.assertEqual(policy.source_probe_wait("ecmwf", CYCLE, start + timedelta(hours=6, minutes=40)), 300)
        with mock.patch.dict(os.environ, {"ECMWF_APIHUB": ""}):
            self.assertEqual(policy.source_probe_wait("ecmwf", CYCLE, start + timedelta(hours=6, minutes=45)), 600)

    def test_monitor_gives_the_apihub_probe_a_long_connect_timeout(self):
        from public_charts import monitor
        with mock.patch.object(apihub, "probe", return_value=True) as probe, \
                mock.patch.object(monitor, "_announced", return_value=None):   # no ingest running
            result = monitor.probe_source({"model": "ecmwf", "cycle": CYCLE, "hour": 252})
        self.assertTrue(result["available"])
        self.assertEqual(probe.call_args.kwargs["timeout"][0], monitor.APIHUB_CONNECT_SECONDS)

    def test_a_collected_lead_is_seen_from_the_ingest_list_without_asking_apihub(self):
        """12-22 00Z: the ingest had +252 h, but the chart runner's own APIHUB probes all timed out."""
        from public_charts import ecmwf_stage, monitor
        now = [1000.0]
        wall = datetime(2026, 12, 22, 7, 0, tzinfo=timezone.utc)
        objects, reads = {}, []
        def get(key):
            reads.append(key)
            return objects.get(key)
        def staged(leads, *, age=0, progress=0, failed=(), complete=False):
            objects[ecmwf_stage.done_key(CYCLE)] = ecmwf_stage.state_body(
                CYCLE, leads, failed, complete, wall - timedelta(seconds=age), wall - timedelta(seconds=progress))
        reader = ecmwf_stage.StageReader(get, clock=lambda: wall.timestamp() + now[0] - 1000, state_ttl=5,
                                         stall_seconds=ecmwf_stage.STALL_SECONDS)
        lead = lambda hour: monitor.probe_source({"model": "ecmwf", "cycle": CYCLE, "hour": hour})
        direct = {"available": None}
        with mock.patch.object(monitor, "_stage_reader", reader), \
                mock.patch.object(monitor, "probe_sources", return_value=[]) as elsewhere:
            staged([240, 246, 252])
            seen = lead(252)
            self.assertIs(seen["available"], True)
            self.assertEqual(seen["probe_kind"], "stage")
            waiting = lead(264)
            self.assertIs(waiting["available"], False)
            self.assertEqual(waiting["retry_after"], monitor.STAGE_INTERVAL_SECONDS)
            elsewhere.assert_not_called()               # the ingest is alive: no second question to APIHUB
            self.assertEqual(len(reads), 1)             # both leads read the list once
            now[0] += 6
            staged([240, 246, 252, 258, 264])
            self.assertIs(lead(264)["available"], True)
            # No list, a silent or stuck ingest, or a lead it gave up on: the direct probes decide, as before.
            for change in (objects.clear, lambda: staged([252], age=400), lambda: staged([252], progress=500),
                           lambda: staged([252], failed=[276]), lambda: staged([252], complete=True)):
                now[0] += 6
                change()
                elsewhere.reset_mock()
                self.assertIs(lead(276)["available"], direct["available"])
                elsewhere.assert_called_once()
            with mock.patch.dict(os.environ, {"ECMWF_STAGE": "off"}):
                staged([276])
                now[0] += 6
                elsewhere.reset_mock()
                lead(276)
                elsewhere.assert_called_once()

    def test_prune_keeps_kma_checkpoints_like_ecmwf(self):
        import public_charts_runtime as runtime
        root = Path(self.temp.name) / "checkpoints"
        for cycle in ("2026121612", "2026121700", "2026121712", "2026121800"):
            (root / cycle / "ecmwf-kma").mkdir(parents=True)
            (root / cycle / "ecmwf-kma" / "x.npz").write_bytes(b"x")
        runtime.prune_checkpoints(root, keep_cycles=3, emit=lambda _: None)
        self.assertEqual(sorted(path.parent.name for path in root.glob("*/ecmwf-kma")),
                         ["2026121700", "2026121712", "2026121800"])


if __name__ == "__main__":
    unittest.main()
