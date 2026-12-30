import gzip
import json
import os
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from public_charts import apihub_aux, r2, r2_keys
from public_charts import sources as base
from public_charts.meteogram import collector, kim, stations
from public_charts.verify import archive, due, job, obs, openmeteo, probe, scores, station_scores, upper

UTC = timezone.utc

ASOS_TEXT = """#START7777
# YYMMDDHHMI STN  WD   WS GST  GST  GST     PA     PS PT    PR    TA    TD    HM    PV     RN  RN  RN  RN
#        KST  ID  16  m/s  WD   WS   TM    hPa    hPa  -   hPa     C     C     %   hPa     mm DAY JUN INT
202612181200 108  4   2.0  -9  -9.0  -9 1010.0 1020.5 -9 -9.0   3.5  -5.0  50.0   4.0   -9.0 -9 -9 -9
202612181200 159  8   5.5  -9  -9.0  -9 1012.0 1021.0 -9 -9.0  80.0  -2.0  60.0   5.0    1.5 -9 -9 -9
202612181200 184 -9  -9.0  -9  -9.0  -9 1013.0 -999.0 -9 -9.0 -99.0 -99.0 -9.0  -9.0   -9.0 -9 -9 -9
#7777END
"""

SONDE_TEXT = """# STN TM PA GH TA TD WD WS LAT LON
47138 202612172315 1000 100 5.0 1.0 270 5 36.03 129.38
47138 202612172318 900 950 0.0 -2.0 270 10 36.04 129.40
47138 202612172320 800 1900 -4.0 -10.0 270 15 36.05 129.45
47138 202612172325 700 3000 -10.0 -20.0 270 20 36.06 129.50
47138 202612172335 500 5600 -25.0 -40.0 270 30 36.10 129.80
47138 202612172345 310 9000 -50.0 -60.0 270 50 36.20 130.30
47138 202612172346 290 9400 -52.0 -62.0 270 52 36.21 130.35
47138 202612172350 350 8100 -45.0 -55.0 270 40 36.25 130.50
"""


class AsosTest(unittest.TestCase):
    def test_compressed_answers_are_unpacked(self):
        import gzip
        import io
        import tarfile
        payload = SONDE_TEXT.encode("euc-kr")
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            info = tarfile.TarInfo("UPP_RAW_20261217.txt")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
        # A .tar.gz with newlines after the gzip stream, as upp_raw_down sends it.
        self.assertEqual(obs.decode_text(gzip.compress(buffer.getvalue()) + b"\n\n"), SONDE_TEXT)

    def test_asos_wind_unit_follows_the_help_line(self):
        # Live answer 12-18: help says 36방위, the unit row still says 16, codes run 0-36.
        text = ASOS_TEXT.replace("#START7777\n", "#START7777\n  #  3. WD     : 풍향 (36방위)\n")
        self.assertEqual(obs.wind_unit(text), 10.0)
        self.assertEqual(obs.parse_asos(text)[datetime(2026, 12, 18, 3, tzinfo=UTC), 159]["wd"], 80.0)

    def test_an_answer_without_help_has_the_same_36_point_codes(self):
        # The period query asks help=0; its unit row says 16 and must not be believed (12-21 to 12-26 it was).
        self.assertEqual(obs.wind_unit(ASOS_TEXT), 10.0)
        text = ASOS_TEXT.replace("108  4   2.0", "108  36  2.0").replace("159  8 ", "159  27 ")
        rows = obs.parse_asos(text)
        when = datetime(2026, 12, 18, 3, tzinfo=UTC)
        self.assertEqual((rows[when, 108]["wd"], rows[when, 159]["wd"]), (0.0, 270.0))

    def test_parse_converts_kst_units_missing_and_limits(self):
        rows = obs.parse_asos(ASOS_TEXT)
        when = datetime(2026, 12, 18, 3, tzinfo=UTC)
        self.assertEqual(rows[when, 108], {"ta": 3.5, "td": -5.0, "ps": 1020.5, "ws": 2.0, "wd": 40.0, "rn": 0.0,
                                          "sd3": None, "sdt": None, "rnd": 0.0})
        self.assertIsNone(rows[when, 159]["ta"])  # 80 C is outside the limits
        self.assertEqual(rows[when, 159]["wd"], 80.0)
        self.assertEqual(rows[when, 159]["rn"], 1.5)
        missing = rows[when, 184]
        self.assertIsNone(missing["ps"])
        self.assertIsNone(missing["rn"])  # -9 without a temperature is missing, not zero

    def test_day_fetch_masks_key_and_never_raises_with_url(self):
        class Response:
            status_code = 200
            content = ASOS_TEXT.encode()

        class Session:
            calls = []

            def get(self, url, params, timeout):
                self.calls.append(params.get("tm") or (params["tm1"], params["tm2"], params["stn"]))
                return Response()

        events = []
        record = obs.asos_day(Session(), "SECRET", "20261218", emit=events.append, sleep=lambda _: None)
        # One kma_sfctm3 period call for the UTC day (KST 09:00 to 08:00 next day, every station).
        self.assertEqual(Session.calls, [("202612180900", "202612190800", "")])
        self.assertEqual(record["source"], "kma_sfctm3")
        self.assertEqual(list(record["hours"]), ["03"])
        self.assertNotIn("SECRET", json.dumps(events))
        lookup = obs.asos_lookup([record])
        self.assertEqual(lookup[datetime(2026, 12, 18, 3, tzinfo=UTC), 108]["ta"], 3.5)


    def test_day_fetch_gives_up_after_consecutive_failures(self):
        import requests

        class Session:
            calls = 0

            def get(self, url, params, timeout):
                Session.calls += 1
                raise requests.ConnectTimeout("no route")

        events = []
        record = obs.asos_day(Session(), "SECRET", "20261218", emit=events.append, sleep=lambda _: None)
        # One period call (kma_sfctm3) first, then hour by hour until the give-up streak.
        self.assertEqual(Session.calls, obs.ATTEMPTS + obs.ASOS_GIVE_UP_AFTER * obs.ATTEMPTS)
        self.assertEqual(record["failed_hours"], list(range(24)))
        self.assertEqual(record["hours"], {})
        self.assertTrue(record["no_answer"])
        self.assertIn("verify_obs_gave_up", [event["event"] for event in events])
        self.assertNotIn("SECRET", json.dumps(events))


class PeriodAndStatsTest(unittest.TestCase):
    def test_period_answer_with_header_row_and_snow(self):
        text = """#START7777
# YYMMDDHHMI STN  WD   WS GST  GST  GST     PA     PS PT    PR    TA    TD    HM    PV     RN     RN     RN     RN     SD     SD     SD WC WP WW
202612180900 108 18  2.0   -9   -9.0  -9  1010.0 1020.5 -9 -9.0   3.5  -5.0  50.0   4.0  -9.0  -9.0  -9.0  -9.0   1.2  -9.0   3.0 -9 -9 -
202612181000 108 18  2.0   -9   -9.0  -9  1010.0 1020.5 -9 -9.0   4.5  -5.0  50.0   4.0  -9.0  -9.0  -9.0  -9.0  -9.0  -9.0  -9.0 -9 -9 -
#7777END
"""
        rows = obs.parse_asos(text)
        first = rows[datetime(2026, 12, 18, 0, tzinfo=UTC), 108]
        self.assertEqual((first["ta"], first["sd3"], first["sdt"]), (3.5, 1.2, 3.0))
        self.assertIsNone(rows[datetime(2026, 12, 18, 1, tzinfo=UTC), 108]["sd3"])  # 10 KST: not a 3-hourly report

    def test_rain_of_the_day_is_kept_as_reported(self):
        # Ulleungdo 12-26: RN only every 3 h, RN_DAY every hour; the 00 KST row still holds the day before.
        line = "{} 115 18  2.0   -9   -9.0  -9  1010.0 1020.5 -9 -9.0  {}  -5.0  50.0   4.0  {}  {}  -9.0  -9.0  -9.0  -9.0  -9.0 -9 -9 -"
        rows = obs.parse_asos("\n".join(line.format(*row) for row in (
            ("202612260000", "1.0", "7.9", "15.6"), ("202612260100", "1.0", "-9.0", "1.8"),
            ("202612280100", "1.0", "-9.0", "-9.0"), ("202612280200", "-99.9", "-9.0", "-9.0"))))
        self.assertEqual([(row["rn"], row["rnd"]) for row in rows.values()],
                         [(7.9, 15.6), (0.0, 1.8), (0.0, 0.0), (None, None)])

    def test_sts_ta_csv(self):
        text = """#  YMD               : 시각(년월일)
#    YMD STN_ID        LAT        LON   ALTD TA_DAVG TMX_DD TMX_OCUR_TMA TMN_DD TMN_OCUR_TMA MRNG_TMN MRNG_TMN_OCUR_TMA DYTM_TMX DYTM_TMX_OCUR_TMA NGHT_TMN NGHT_TMN_OCUR_TMA=
20261220,108,37.57142,126.96580,85.7,-1.8,3.7,1444,-6.1,0813,-6.1,0813,3.7,1444,-5.5,0458,=
20261220,128,36.71667,127.50000,58.0,-0.6,-99.9,0000,-99.9,0000,-99.9,0000,-99.9,0000,-7.6,0708,=
20261220,139,35.98330,129.41670,21.0,-99.9,-99.9,0000,-99.9,0000,-99.9,0000,2.0,1200,-99.9,0000,=
"""
        stats = obs.parse_ta_stats(text)
        self.assertEqual(stats["20261220"]["108"], [-6.1, "0813", 3.7, "1444"])
        self.assertNotIn("128", stats["20261220"])
        self.assertEqual(stats["20261220"]["139"], [None, None, 2.0, "1200"])


class SondeTest(unittest.TestCase):
    def test_raw_ascent_interpolates_standard_levels_and_stops_at_descent(self):
        ascents = obs.parse_sonde_raw(SONDE_TEXT)
        (stn, launch), levels = next(iter(ascents.items()))
        self.assertEqual((stn, launch), (138, datetime(2026, 12, 17, 23, 15, tzinfo=UTC)))
        values = obs.standard_levels(levels[:7])
        self.assertAlmostEqual(values["700"]["t"], -10.0)
        self.assertAlmostEqual(values["500"]["z"], 5600.0)
        self.assertTrue(0.0 > values["850"]["t"] > -4.0)  # between the 900 and 800 hPa values
        self.assertGreater(values["850"]["u"], 10.0)  # westerly
        self.assertGreater(values["300"]["lon"], 130.3)
        self.assertNotIn("200", values)

    def test_day_keeps_the_ascent_under_its_synoptic_hour(self):
        class Response:
            status_code = 200
            content = SONDE_TEXT.encode()

        class Session:
            def get(self, url, params, timeout):
                return Response()

        record = obs.sonde_day(Session(), "k", "20261218")
        self.assertEqual(list(record["hours"]), ["00"])
        self.assertIn("850", record["hours"]["00"]["138"])
        lookup = obs.sonde_lookup([record])
        self.assertIn((datetime(2026, 12, 18, 0, tzinfo=UTC), 138), lookup)

    def test_archive_files_keep_the_00_and_12_utc_ascents(self):
        # upp_raw_down layout (probe 12-18): one file per sounding, descent files too, wind in knots.
        def block(utc, rows):
            head = (f"Date: 2026-12-18 08:19:55 (UTC {utc})\tNumber of  probe: X1\n\nStation information\n"
                    "Station No : 47138\nLongitude  :  129.38\nLatitude   :  36.03\nAltitude(m):  44\n\nSounding Data\n\n"
                    "Time(min:sec)   P(hPa)   T(C)   U(%)   Wspd(knot)   Wdir(deg)   Lon(deg)   Lat(deg)   Alt(m)   "
                    "Geo(gpm)   Dew(deg)   Asc(m/m)\n")
            return head + "".join(f"000:{n:02d} {p} {t} 50.0 {ws} 270.0 {129.38 + n / 100:.4f} 36.03 {z} {z} {td} {asc}\n"
                                  for n, (p, t, td, z, ws, asc) in enumerate(rows))
        up = [(1000, 5.0, 1.0, 100, 10, 300), (900, 0.0, -2.0, 950, 20, 300), (800, -4.0, -10.0, 1900, 30, 300),
              (700, -10.0, -20.0, 3000, 40, 300), (500, -25.0, -40.0, 5600, 60, 300), (300, -45, -60, 9100, 80, 300),
              (200, -55, -70, 11800, 90, 300), (250, -40, -65, 10300, 100, -300)]
        down = [(10, -40, -80, 30000, 30, 0), (12, -40, -80, 29000, 30, -2000), (14, -40, -80, 28000, 30, -2000)]
        text = (block("2026-12-17 23:19:55", down) + block("2026-12-17 23:19:55", up)
                + block("2026-12-18 05:19:55", up))
        ascents = obs.parse_sonde_raw(text)
        self.assertEqual(len(ascents[138, datetime(2026, 12, 17, 23, 19, 55, tzinfo=UTC)]), 7)  # stops at the top

        class Response:
            status_code = 200
            content = text.encode()

        class Session:
            def get(self, url, params, timeout):
                return Response()

        record = obs.sonde_day(Session(), "secret-key", "20261218")
        self.assertEqual(list(record["hours"]), ["00"])  # the 06 UTC sounding is not verified
        level = record["hours"]["00"]["138"]["700"]
        self.assertAlmostEqual(level["z"], 3000.0)
        self.assertAlmostEqual(level["u"], 40 * obs.KNOT, places=1)  # knots -> m/s, westerly

    def test_upp_temp_fallback_reads_standard_levels(self):
        text = """# YYMMDDHHMI   STN      PA      GH      TA      TD      WD      WS FLAG
202612180000 47102  1027.0  -999.0     1.0    -6.0   350.0     7.2 101000001100
202612180000 47102   925.0   872.0    -7.3    -9.4   270.0    10.0 010000001000
202612180000 47102   887.0  -999.0  -999.0  -999.0   340.0    10.3 000100000100
202612180000 47102   850.0  1470.0    -8.4   -10.1  -999.0  -999.0 010000001000
"""
        levels = obs.parse_upp_temp(text)[102, datetime(2026, 12, 18, tzinfo=UTC)]
        self.assertEqual(sorted(levels), ["850"])
        self.assertEqual(levels["850"], {"t": -8.4, "td": -10.1, "z": 1470.0})


def pack(model, cycle, leads, t2m, terrain, precip=0.5, stn="47108"):
    n = len(leads)
    return {"leads": leads, "stations": {stn: {"grid": {"terrain_m": terrain}, "t2m": [t2m] * n, "td2m": [-6.0] * n,
                                              "u10": [0.0] * n, "v10": [3.0] * n, "mslp": [1021.5] * n,
                                              "precip": [precip] * n}}}


class ScoreTest(unittest.TestCase):
    def setUp(self):
        self.stations = {"47108": {"stn": 108, "lat": 37.57, "lon": 126.97, "elevation_m": 86.0}}
        start = datetime(2026, 12, 18, tzinfo=UTC)
        self.asos = {}
        for hour in range(0, 24 * 12):
            when = start + timedelta(hours=hour)
            self.asos[when, 108] = {"ta": 3.0, "td": -5.0, "ps": 1020.0, "ws": 2.0, "wd": 180.0, "rn": 0.1}

    def test_surface_sums_use_lapse_rate_correction_and_dz_limit(self):
        leads = list(range(0, 241, 3))
        packs = {("gfs", "2026121800"): pack("gfs", "2026121800", leads, 2.0, 186.0),
                 ("cmc", "2026121800"): pack("cmc", "2026121800", leads, 2.0, 700.0)}
        sums = scores.Sums()
        scores.surface_scores(sums, packs, self.stations, self.asos)
        gfs = sums.sums["00"]["gfs"]
        n, total, _, _ = gfs["t2m"]["6"]
        self.assertEqual(n, 1)
        self.assertAlmostEqual(total, 2.0 + 0.65 - 3.0)
        self.assertAlmostEqual(gfs["t2m_raw"]["6"][1], -1.0)
        self.assertAlmostEqual(gfs["mslp"]["6"][1], 1.5)
        np.testing.assert_allclose(gfs["wind10"]["6"], [1, 1.0, 1.0, 1.0])  # forecast from south 3 m/s, obs from south 2 m/s
        self.assertAlmostEqual(gfs["precip6"]["6"][1], 1.0 - 0.6)  # two 3 h intervals vs six hours of 0.1
        self.assertEqual(sums.table["00"]["gfs"]["precip6_0.1"]["6"], [1, 0, 0, 0])
        self.assertEqual(sums.table["00"]["gfs"]["precip6_1"]["6"], [0, 1, 0, 0])  # 1.0 mm forecast, 0.6 observed
        self.assertEqual(set(gfs), set(scores.SURFACE_VARS))
        self.assertNotIn("cmc", sums.sums["00"])  # |dz| = 614 m > 600 m

    def test_gross_temperature_check_uses_all_models(self):
        leads = list(range(0, 241, 6))
        packs = {(model, "2026121800"): pack(model, "2026121800", leads, 25.0, 86.0) for model in ("gfs", "aifs")}
        sums = scores.Sums()
        scores.surface_scores(sums, packs, self.stations, self.asos)
        self.assertNotIn("t2m", sums.sums["00"]["gfs"])
        self.assertIn("mslp", sums.sums["00"]["gfs"])

    def test_upper_sums_follow_the_drifting_sonde(self):
        lat, lon = np.arange(31.25, 40.76, 0.25), np.arange(122.25, 134.26, 0.25)
        up = upper.UpperPack("gfs", "2026121800", lat, lon, upper.leads("gfs"))
        grid_lon = np.broadcast_to(lon, (len(lat), len(lon)))
        fields = {name: np.zeros((len(lat), len(lon))) for name in upper.FIELD_NAMES}
        fields["t850"] = grid_lon - 130.0  # value grows eastward
        fields["z500"] = np.full_like(grid_lon, 5600.0)
        fields["u_top"] = np.full_like(grid_lon, 40.0)
        fields["td700"] = np.full_like(grid_lon, -10.0)
        up.set_lead(24, fields)
        decoded = upper.UpperPack.decode(up.encode())
        self.assertEqual(decoded.filled(), [24])
        sondes = {(datetime(2026, 12, 19, tzinfo=UTC), 138): {"850": {"t": 0.0, "lat": 36.0, "lon": 131.0},
                                                               "500": {"z": 5590.0}, "300": {"u": 50.0, "v": 0.0},
                                                               "700": {"td": -20.0}}}
        sums = scores.Sums()
        scores.upper_scores(sums, {("gfs", "2026121800"): decoded}, sondes, {138: (36.03, 129.38)})
        cell = sums.sums["00"]["gfs"]
        self.assertAlmostEqual(cell["t850"]["24"][1], 1.0, places=2)  # read at 131E, not at the launch site
        self.assertAlmostEqual(cell["z500"]["24"][1], 10.0)
        self.assertAlmostEqual(cell["wind_top"]["24"][1], -10.0, places=2)
        # Specific humidity: 2.55 g/kg at a dewpoint of -10 C, 1.12 at -20 C (700 hPa).
        self.assertAlmostEqual(cell["q700"]["24"][1], 2.55 - 1.12, places=1)
        self.assertAlmostEqual(float(upper.dewpoint_c(scores.humidity(-10.0, 700.0) / 1000, 70000.0)), -10.0, places=1)

    def test_models_are_compared_on_the_cases_they_all_have(self):
        stations = {**self.stations, "47105": {"stn": 105, "lat": 37.75, "lon": 128.89, "elevation_m": 27.0}}
        for when, stn in list(self.asos):
            self.asos[when, 105] = self.asos[when, stn]
        leads = list(range(0, 241, 6))
        gfs, cmc = pack("gfs", "2026121800", leads, 2.0, 86.0), pack("cmc", "2026121800", leads, 1.0, 86.0)
        gfs["stations"]["47105"] = pack("gfs", "2026121800", leads, 9.0, 27.0, stn="47105")["stations"]["47105"]
        # CMC leaves 47105 out (|dz| > 600 m) and is the only model with the 12 UTC cycle.
        cmc["stations"]["47105"] = pack("cmc", "2026121800", leads, 1.0, 700.0, stn="47105")["stations"]["47105"]
        packs = {("gfs", "2026121800"): gfs, ("cmc", "2026121800"): cmc,
                 ("cmc", "2026121812"): pack("cmc", "2026121812", leads, 1.0, 86.0)}
        sums = scores.Sums(models=("gfs", "cmc"))
        scores.surface_scores(sums, packs, stations, self.asos)
        self.assertEqual(sums.sums["00"]["gfs"]["t2m"]["24"][0], 2)
        self.assertEqual(sums.sums["12"]["cmc"]["t2m"]["24"][0], 1)
        record = scores.daily_record("20261218", sums, ["cmc", "gfs"], generated_at="x")
        curves = scores.lead_sums([record])
        self.assertEqual({model: curves["t2m"][model]["24"][:2] for model in ("gfs", "cmc")},
                         {"gfs": [1, -1.0], "cmc": [1, -2.0]})
        tables = scores.lead_sums([record], table=True)
        self.assertEqual(sum(tables["precip6_0.1"]["gfs"]["24"]), 1)

    def test_a_model_that_ends_earlier_does_not_end_the_comparison(self):
        self.assertEqual(set(scores.MODEL_MAX_LEAD), set(job.SURFACE_MODELS))
        self.assertEqual(scores.expected_models(168), set(job.SURFACE_MODELS))
        self.assertEqual(scores.expected_models(174), set(job.SURFACE_MODELS) - {"ukmo"})
        self.assertEqual(scores.expected_models(186), set(job.SURFACE_MODELS) - {"ukmo", "icon"})
        sums = scores.Sums()
        sums.case("00", "mslp", 186, {model: 1.0 for model in scores.expected_models(186)})
        sums.case("00", "mslp", 168, {model: 1.0 for model in scores.expected_models(186)})  # no ICON, UKMO
        self.assertEqual(set(sums.paired.sums["00"]["gfs"]["mslp"]), {"186"})

    def test_day_summary_ranks_only_when_every_model_completed(self):
        sums = scores.Sums(models=("gfs", "cmc"))
        for lead in scores.SURFACE_LEADS:
            # Leads past Day 7 never block the ranking.
            late = lead == 168 or lead > 216
            sums.case("00", "mslp", lead, {"gfs": 1.0} if late else {"gfs": 1.0, "cmc": 1.0})
        record = scores.daily_record("20261218", sums, ["gfs", "cmc"], generated_at="x")
        day = scores.summarize_day(record, {"surface": ["gfs", "cmc"], "upper": []})
        self.assertNotIn("mslp", day["ranked"])
        self.assertEqual(day["sums"]["mslp"]["gfs"][0], 27)  # Day 1-7 without 168 h, which CMC lacks
        self.assertNotIn("240", scores.lead_sums([record])["mslp"]["gfs"])
        self.assertEqual(record["sums"]["00"]["gfs"]["mslp"]["240"][0], 1)  # still in the daily file
        sums.case("00", "mslp", 168, {"gfs": 1.0, "cmc": 1.0})
        record = scores.daily_record("20261218", sums, ["gfs", "cmc"], generated_at="x")
        self.assertIn("mslp", scores.summarize_day(record, {"surface": ["gfs", "cmc"], "upper": []})["ranked"])


class StationSummaryTest(unittest.TestCase):
    """Scores of single stations for the page (12-26)."""
    LEADS = list(range(0, 241, 3))
    NOW = datetime(2026, 12, 30, tzinfo=UTC)

    def setUp(self):
        self.stations = {"47108": {"id": "47108", "stn": 108, "lat": 37.57, "lon": 126.97, "elevation_m": 86.0},
                         "47159": {"id": "47159", "stn": 159, "lat": 35.1, "lon": 129.03, "elevation_m": 86.0},
                         "47105": {"id": "47105", "stn": 105, "lat": 37.75, "lon": 128.89, "elevation_m": 86.0, "panel": False}}
        start = datetime(2026, 12, 18, tzinfo=UTC)
        self.asos = {(start + timedelta(hours=h), station["stn"]): {
            "ta": 3.0 + n, "td": -5.0, "ps": 1020.0, "ws": 2.0, "wd": 180.0, "rn": 0.5 * n}
            for h in range(24 * 12) for n, station in enumerate(self.stations.values())}
        self.packs = {}
        for k, model in enumerate(scores.MODEL_MAX_LEAD):
            made = [pack(model, "2026121800", self.LEADS, 2.0 + 0.1 * k, 86.0, stn=station) for station in self.stations]
            self.packs[model, "2026121800"] = {**made[0], "stations": {
                station: one["stations"][station] for station, one in zip(self.stations, made)}}
        self.models = list(scores.MODEL_MAX_LEAD)

    def parts(self, listed=("47108", "47159", "47105")):
        sums = scores.Sums(stations=listed)
        scores.surface_scores(sums, self.packs, self.stations, self.asos)
        record = scores.daily_record("20261218", sums, self.models, generated_at="x")
        return record, *scores.station_parts(record, sums.stations, self.models)

    def test_the_stations_add_up_to_the_total(self):
        record, ranks, leads = self.parts()
        total = scores.summarize_day(record, {"surface": self.models, "upper": []})
        for var in scores.SURFACE_VARS:
            self.assertIn(var, total["ranked"])
            for model in self.models:
                added = np.sum([ranks[station]["sums"][var][model] for station in ranks], axis=0)
                np.testing.assert_allclose(added, total["sums"][var][model], atol=0.01)
        whole = scores.lead_sums([record], table=True)["precip6_1"]["gfs"]["24"]
        single = scores.lead_sums(leads.values(), table=True)
        self.assertEqual((single["precip6_1"]["gfs"]["24"], set(single)), (whole, {"precip6_1"}))

    def test_a_missing_observation_does_not_cost_a_station_its_day(self):
        start = datetime(2026, 12, 18, tzinfo=UTC)
        for lead in (24, 30):
            self.asos[start + timedelta(hours=lead), 108]["ta"] = None
        for lead in range(12, 60, 6):
            self.asos[start + timedelta(hours=lead), 159]["ta"] = None
        ranks = self.parts()[1]
        self.assertEqual(ranks["47108"]["sums"]["t2m"]["gfs"][0], 26)
        self.assertIn("t2m", ranks["47108"]["ranked"])
        self.assertNotIn("t2m", ranks["47159"]["ranked"])  # 20 of 28
        self.assertIn("mslp", ranks["47159"]["ranked"])

    def test_the_job_writes_every_station_and_only_changed_files(self):
        with tempfile.TemporaryDirectory() as root:
            storage = collector.LocalStorage(root)
            collector.put_json(storage, collector.STATIONS_KEY, {"stations": list(self.stations.values())}, "x")
            hours = {}
            for (when, stn), row in self.asos.items():
                hours.setdefault(when.strftime("%Y%m%d"), {}).setdefault(when.strftime("%H"), {})[str(stn)] = list(row.values())
            index = {"format": 1, "obs": {"asos": {}}}
            for day, values in hours.items():
                job.put_gz(storage, job.day_key("asos", day), {"date": day, "columns": ["ta", "td", "ps", "ws", "wd", "rn"], "hours": values})
                index["obs"]["asos"][day] = {"key": job.day_key("asos", day)}
            models = {}
            for (model, cycle), value in self.packs.items():
                key = r2_keys.METEOGRAM_PACK(model, cycle, "0" * 12)
                collector.put_json(storage, key, value, "x")
                models[model] = {"cycles": {cycle: {"stations": key}}}
            collector.put_json(storage, collector.INDEX_KEY, {"models": models}, "x")
            collector.put_json(storage, job.INDEX_KEY, index, "x")
            def run(now):
                verifier = job.Verifier(storage, now=now, emit=lambda event: None)
                stored = verifier.run(steps=("score", "summary"))
                self.assertEqual(verifier.summary["errors"], [])
                return stored
            index = run(self.NOW - timedelta(days=1))
            self.assertEqual(set(index["station_files"]), {"47108", "47159", "47105"})  # also outside the side panel (12-30, user)
            page = json.loads(storage.get(job.station_key("47159")))
            self.assertEqual([(day["date"], day["missing"]) for day in page["days"]], [("20261218", [])])
            self.assertIn("t2m", page["days"][0]["ranked"])
            self.assertEqual(page["leads"]["sums"]["t2m"]["gfs"]["24"][0], 1)
            run(self.NOW)
            self.assertEqual(json.loads(storage.get(job.station_key("47159"))), page)  # nothing changed, not even its time
            # A day scored for the side panel's stations only gets the others, though its totals are the same.
            index = json.loads(storage.get(job.INDEX_KEY))
            index["daily"]["20261218"].update(final=False, stations=2)
            collector.put_json(storage, job.INDEX_KEY, index, "x")
            key = job.station_daily_key("rank", "20261218")
            job.put_gz(storage, key, {**job.get_gz(storage, key), "stations": {}})
            self.assertEqual(run(self.NOW)["daily"]["20261218"]["stations"], 3)
            self.assertEqual(set(job.get_gz(storage, key)["stations"]), set(self.stations))
            self.assertEqual(json.loads(storage.get(job.station_key("47159"))), page)
            later = run(self.NOW + timedelta(days=30))
            self.assertEqual(later["daily"]["20261218"]["station_days"], ["rank"])
            self.assertIsNone(storage.get(job.station_daily_key("lead", "20261218")))
            page = json.loads(storage.get(job.station_key("47159")))
            self.assertEqual((len(page["days"]), page["leads"]["sums"]), (1, {}))


class ArchiveTest(unittest.TestCase):
    STATIONS = {"47108": {"stn": 108, "lat": 37.57, "lon": 126.97, "elevation_m": 86.0},
                "47159": {"stn": 159, "lat": 35.1, "lon": 129.03, "elevation_m": 70.0}}

    def test_every_station_value_can_be_read_back(self):
        leads = list(range(0, 49, 3))
        source = pack("gfs", "2026121800", leads, -1.234, 186.0)
        source["stations"]["47108"]["td2m"][leads.index(12)] = None
        record = json.loads(json.dumps(archive.build("20261218", {("gfs", "2026121800"): source}, self.STATIONS)))
        self.assertEqual(record["cycles"]["00"]["gfs"]["terrain"], [186.0, None])
        t2m = archive.values(record, "00", "gfs", "t2m", 0)
        self.assertEqual(t2m, [-1.23] * 9)  # 0, 6 ... 48 h; nothing is stored past the model's last lead
        self.assertEqual(archive.values(record, "00", "gfs", "td2m", 0)[2:4], [None, -6.0])
        self.assertEqual(archive.values(record, "00", "gfs", "precip6", 0)[:2], [None, 1.0])  # two 3 h amounts
        self.assertEqual(archive.values(record, "00", "gfs", "t2m", 1), [])  # a station without a forecast

    def test_period_extremes_follow_the_guidance(self):
        # 12 UTC = 21 KST: the first KST day has neither period; the second has both.
        leads = list(range(0, 49, 3))
        t2m = [float(lead) for lead in leads]
        series = {"t2m": t2m, "tmin": [None] * len(leads), "tmax": [None] * len(leads)}
        # Morning 03-09 KST is +6..+12 h, daytime 09-18 KST is +12..+21 h; the first hour is outside.
        self.assertEqual(archive.period_extremes("2026121812", leads, [None] * len(leads), series)[:2],
                         [(None, None), (9.0, 21.0)])
        # The model's own window counts only when the whole of it lies in the period.
        starts = [None] * len(leads)
        for lead, start, low, high in ((9, 6, 4.0, 9.5), (12, 6, 1.0, 30.0), (15, 12, 11.0, 40.0), (24, 18, 0.0, 50.0)):
            k = leads.index(lead)
            starts[k], series["tmin"][k], series["tmax"][k] = start, low, high
        self.assertEqual(archive.period_extremes("2026121812", leads, starts, series)[1], (1.0, 40.0))
        # No value for a period the forecast does not reach the end of.
        self.assertEqual(archive.period_extremes("2026121812", leads[:7], starts, {"t2m": t2m[:7]})[1], (9.0, None))

    def test_the_job_keeps_the_forecasts_and_never_loses_a_cycle(self):
        with tempfile.TemporaryDirectory() as root:
            storage = collector.LocalStorage(root)
            leads = list(range(0, 241, 6))
            collector.put_json(storage, collector.STATIONS_KEY, {"stations": [{"id": "47108", **self.STATIONS["47108"]}]}, "x")
            cycles = {}
            for model in ("gfs", "cmc"):
                key = f"meteogram/station/{model}/2026121800.aaaaaaaaaaaa.json"
                collector.put_json(storage, key, pack(model, "2026121800", leads, 2.0, 86.0), "x")
                cycles[model] = {"cycles": {"2026121800": {"stations": key}}}
            collector.put_json(storage, collector.INDEX_KEY, {"models": cycles}, "x")
            def run():
                events = []
                index = job.Verifier(storage, now=datetime(2026, 12, 19, 12, tzinfo=UTC), emit=events.append).run(steps=("score",))
                return index["forecast"]["20261218"], [e for e in events if e["event"] == "verify_forecast"]
            entry, events = run()
            self.assertEqual((entry["cycles"], len(events)), (2, 1))
            self.assertEqual(run(), (entry, []))  # same packs: not written again
            storage.delete("meteogram/station/cmc/2026121800.aaaaaaaaaaaa.json")
            self.assertEqual(run(), (entry, []))  # an unreadable pack does not shrink the file
            stored = job.get_gz(storage, entry["key"])
            self.assertEqual(sorted(stored["cycles"]["00"]), ["cmc", "gfs"])


    def test_kim_dew_points_of_before_the_cutover_are_corrected(self):
        with tempfile.TemporaryDirectory() as root:
            storage, leads, cycles = collector.LocalStorage(root), [0, 6, 12], {}
            for model in ("kim", "gfs"):
                cycles[model] = {"cycles": {}}
                for cycle in ("2026122900", "2026122912"):
                    own = pack(model, cycle, leads, -10.0, 86.0)
                    own["stations"]["47108"]["td2m"] = [-10.0, None, -20.0]
                    key = f"meteogram/station/{model}/{cycle}.aaaaaaaaaaaa.json"
                    collector.put_json(storage, key, own, "x")
                    cycles[model]["cycles"][cycle] = {"stations": key}
            collector.put_json(storage, collector.INDEX_KEY, {"models": cycles}, "x")
            verifier = job.Verifier(storage, now=datetime(2026, 12, 31, tzinfo=UTC), emit=lambda event: None)
            found = {**verifier.station_packs("20261229")}
            dew = lambda model, cycle: found[model, cycle]["stations"]["47108"]["td2m"]
            corrected = dew("kim", "2026122900")
            # Saturated over ice at -10 degC: 90.7 % over water (WMO), a dewpoint of -11.25 degC.
            self.assertAlmostEqual(corrected[0], -11.25, delta=.05)
            self.assertIsNone(corrected[1])
            self.assertLess(corrected[2], -21)
            for other in (("kim", "2026122912"), ("gfs", "2026122900"), ("gfs", "2026122912")):
                self.assertEqual(dew(*other), [-10.0, None, -20.0])

    def test_kim_grids_from_the_cutover_on_hold_dew_points_over_water(self):
        fields = {"t2m": np.array([[-10.0, 5.0]]), "td2m": np.array([[-10.0, -3.0]])}
        self.assertIs(kim.over_water("2026122900", fields), fields)
        found = kim.over_water("2026122912", fields)["td2m"]
        self.assertAlmostEqual(found[0, 0], -11.25, delta=.05)
        self.assertAlmostEqual(found[0, 1], -3.0, 3)   # above 0 degC KIM's humidity is over water


class StationScoresTest(unittest.TestCase):
    """Two stations, every init date from 12-01: the observation is 0 degC and calm at every hour."""
    STATIONS = {"47108": {"id": "47108", "stn": 108, "elevation_m": 86.0},
                "47159": {"id": "47159", "stn": 159, "elevation_m": 70.0}}
    FIRST = datetime(2026, 12, 1, tzinfo=UTC)

    def records(self, count, error, missing=None):
        """``error(model, day number)`` is that model's temperature on every lead of the day."""
        leads = list(range(0, 241, 6))
        result = []
        for n in range(count):
            day = (self.FIRST + timedelta(days=n)).strftime("%Y%m%d")
            packs = {}
            for model in scores.MODEL_MAX_LEAD:
                if missing == (model, n):
                    continue
                reach = [lead for lead in leads if lead <= scores.MODEL_MAX_LEAD[model]]
                for hour in scores.CYCLES:
                    source = pack(model, day + hour, reach, error(model, n), 86.0, precip=2.0 if n % 2 else 0.0)
                    source["stations"]["47159"] = pack(model, day + hour, reach, 1.0, 70.0, stn="47159")["stations"]["47159"]
                    packs[model, day + hour] = source
            result.append(archive.build(day, packs, self.STATIONS))
        return result

    def observed(self, days):
        """Hourly values and daily statistics for ``days`` UTC days."""
        result = station_scores.Observations([108, 159])
        for n in range(days):
            day = (self.FIRST + timedelta(days=n)).strftime("%Y%m%d")
            row = {"108": [0.0, 0.0, 0.5], "159": [0.0, 0.0, 0.0]}
            result.add_hours({"date": day, "columns": ["ta", "ws", "rn"], "hours": {f"{h:02}": row for h in range(24)}})
            result.add_day({"date": day, "columns": list(obs.TA_STAT_COLUMNS),
                            "stations": {"108": [0.0, "0700", 0.0, "1400"], "159": [0.0, "0700", 0.0, "1400"]}})
        return result

    def build(self, count, days, error, **options):
        return station_scores.build(self.records(count, error, **options), self.observed(days),
                                    list(self.STATIONS.values()), generated_at="x")

    def test_no_order_before_enough_init_dates(self):
        result = self.build(5, 9, lambda model, n: 1.0)
        near = result["groups"]["d1_3"]
        # +72 h of 12-05 12 UTC is 12-08 12 UTC, inside the observed days; +168 h is not for most dates.
        self.assertEqual((near["days"], near["ready"], near["from"], near["to"]), (5, False, "20261201", "20261205"))
        self.assertEqual(near["ready_on"], "20261218")  # the 14th date, 12-14 12 UTC + 72 h, and the next run
        self.assertEqual(result["groups"]["d4_7"]["days"], 2)  # 12-01 and 12-02
        self.assertEqual(result["stations"], {})

    def test_models_that_cannot_be_told_apart_share_the_top(self):
        # GFS 0.5 degC, ECMWF 0.55 (inside the floor), CMC 3; ICON alternates 0.2 and 1.4: worse on average
        # but too variable to say so; the others are 2 degC off every day.
        def error(model, n):
            return {"gfs": 0.5, "ecmwf": -0.55, "cmc": -3.0}.get(model, (0.2 if n // 3 % 2 else 1.4) if model == "icon" else 2.0)
        result = self.build(15, 20, error)
        self.assertTrue(result["groups"]["d1_3"]["ready"])
        entry = result["stations"]["47108"]["d1_3"]["t2m"]
        self.assertEqual(entry["order"][:3], ["gfs", "ecmwf", "icon"])
        self.assertEqual(entry["order"][-1], "cmc")
        self.assertEqual(entry["near"][:3], [1, 1, 1])
        self.assertEqual(sum(entry["near"]), 3)
        self.assertEqual((entry["score"][1], entry["bias"][1]), (0.55, -0.55))
        # A model that is equal everywhere is never put above another.
        self.assertEqual(result["stations"]["47159"]["d1_3"]["t2m"]["near"], [1] * 8)
        self.assertEqual(result["stations"]["47108"]["d1_3"]["extremes"]["order"][0], "gfs")

    def test_a_date_counts_only_with_every_model_and_a_group_only_with_models_that_reach_it(self):
        result = self.build(5, 20, lambda model, n: 1.0, missing=("icon", 2))
        self.assertEqual(result["groups"]["d1_3"]["days"], 4)
        self.assertEqual(result["groups"]["d8_10"]["days"], 5)  # ICON (180 h) is not in Day 8-10
        self.assertEqual(set(result["groups"]["d8_10"]["models"]), set(scores.MODEL_MAX_LEAD) - {"icon", "ukmo"})

    def test_temperatures_are_also_scored_with_the_elevation_correction(self):
        # The grid is 200 m above 서울 (+1.3 degC) for GFS only, which is 1.3 degC too cold for it.
        records = self.records(15, lambda model, n: -1.3 if model == "gfs" else 0.5)
        for record in records:
            for models in record["cycles"].values():
                models["gfs"]["terrain"][0] = 286.0
                models["cmc"]["terrain"][0] = None  # unknown: drawn, and scored, without a shift
        observed, stations = self.observed(20), list(self.STATIONS.values())
        entry = station_scores.build(records, observed, stations, generated_at="x")["stations"]["47108"]["d1_3"]
        self.assertEqual((entry["t2m"]["order"][-1], entry["t2m"]["score"][-1]), ("gfs", 1.3))
        for name in ("t2m_corrected", "extremes_corrected"):
            self.assertEqual((entry[name]["order"][0], entry[name]["score"][0]), ("gfs", 0.0))
            self.assertEqual(entry[name]["score"][entry[name]["order"].index("cmc")], 0.5)
        self.assertNotIn("wind_corrected", entry)
        # The same when the archive holds more stations than the guidance.
        other = station_scores.build(records, station_scores.Observations([159]), stations[1:], generated_at="x")
        self.assertEqual(other["groups"]["d1_3"]["days"], 0)
        aligned = station_scores.align(records[0], stations[1:])
        self.assertEqual(aligned["cycles"]["00"]["gfs"]["terrain"], [70.0])

    def test_a_guest_is_ranked_in_a_file_of_its_own(self):
        """WeatherNext 3 is the best model, but has only the last 14 of 16 dates."""
        records, observed = self.records(16, lambda model, n: 1.0 if model == "gfs" else 2.0), self.observed(22)
        stations = list(self.STATIONS.values())
        joined = []
        for n, record in enumerate(records):
            packs = {hour: pack("weathernext", record["date"] + hour, list(range(1, 361)), 0.3, None) for hour in scores.CYCLES}
            for source in packs.values():
                source["stations"]["47159"] = source["stations"]["47108"]
            joined.append(station_scores.with_guest(record, "weathernext", packs if n >= 2 else {}))
        before = json.dumps(station_scores.build(records, observed, stations, generated_at="x"))
        result = station_scores.build(joined, observed, stations, generated_at="x", guest="weathernext")
        self.assertEqual(json.dumps(station_scores.build(joined, observed, stations, generated_at="x")), before)
        self.assertEqual((result["groups"]["d1_3"]["days"], result["groups"]["d1_3"]["from"]), (14, "20261203"))
        entry = result["stations"]["47108"]["d1_3"]
        for name in ("t2m", "t2m_corrected", "extremes"):
            self.assertEqual((entry[name]["order"][:2], entry[name]["near"][:2], entry[name]["score"][0]),
                             (["weathernext", "gfs"], [1, 0], 0.3), name)

    def test_rain_needs_rain(self):
        result = self.build(15, 20, lambda model, n: 1.0)
        rain = result["stations"]["47108"]["d1_3"]["rain"]  # 0.5 mm every hour: 3 mm in every 6 h
        self.assertEqual(rain["score"][0], round(7 / 15, 2))  # the forecasts have rain on every other date
        self.assertEqual(result["stations"]["47159"]["d1_3"]["rain"], {"periods": 0})

    def test_the_job_writes_the_file_for_the_guidance(self):
        with tempfile.TemporaryDirectory() as root:
            storage = collector.LocalStorage(root)
            collector.put_json(storage, collector.STATIONS_KEY, {"stations": [
                self.STATIONS["47108"], {**self.STATIONS["47159"], "panel": False}]}, "x")
            record = self.records(1, lambda model, n: 1.0)[0]
            job.put_gz(storage, job.forecast_key("20261201"), record)
            index = {"format": 1, "forecast": {"20261201": {"key": job.forecast_key("20261201")}}}
            collector.put_json(storage, job.INDEX_KEY, index, "x")
            job.Verifier(storage, now=datetime(2026, 12, 10, tzinfo=UTC), emit=lambda event: None).run(steps=("summary",))
            stored = json.loads(storage.get(job.STATIONS_KEY))
            self.assertEqual(stored["groups"]["d1_3"]["days"], 0)  # no observations stored yet
            self.assertEqual(stored["min_days"], station_scores.MIN_DAYS)


class FakeUpper:
    def lead(self, cycle, lead):
        if lead > 24:
            raise base.NotReady("later")
        lat, lon = np.arange(31.25, 40.76, 0.25), np.arange(122.25, 134.26, 0.25)
        return lat, lon, {name: np.ones((len(lat), len(lon))) for name in upper.FIELD_NAMES}


class DueTest(unittest.TestCase):
    """12-22: the 02:35 UTC full run never came, the Worker's hourly run did every hour."""
    LAST = "2026-12-21T22:13:14+00:00"

    def test_the_first_run_after_a_full_time_is_full_and_the_next_ones_are_not(self):
        def kind(hour, minute, last=self.LAST):
            return due.choose(False, datetime(2026, 12, 22, hour, minute, tzinfo=UTC), lambda: last)
        self.assertEqual([kind(1, 14), kind(2, 14), kind(3, 14), kind(6, 14)], ["obs", "obs", "run", "run"])
        done = "2026-12-22T03:15:10+00:00"
        self.assertEqual([kind(4, 14, done), kind(8, 14, done), kind(9, 14, done)], ["obs", "obs", "run"])
        # The night before midnight UTC belongs to the previous day's last full time.
        self.assertEqual([kind(0, 14), kind(0, 14, "2026-12-21T18:46:00+00:00")], ["obs", "run"])

    def test_a_late_scheduled_full_run_does_not_repeat_the_work(self):
        now = datetime(2026, 12, 22, 4, 50, tzinfo=UTC)
        self.assertEqual(due.choose(True, now, lambda: "2026-12-22T03:15:10+00:00"), "obs")
        self.assertEqual(due.choose(True, now, lambda: self.LAST), "run")

    def test_an_unreadable_summary_keeps_the_schedule(self):
        def broken():
            raise OSError("403")
        now = datetime(2026, 12, 22, 4, 50, tzinfo=UTC)
        self.assertEqual([due.choose(False, now, broken), due.choose(True, now, broken)], ["obs", "run"])

    def test_the_full_times_are_the_workflow_cron(self):
        text = (Path(__file__).resolve().parents[1] / ".github/workflows/verify.yml").read_text(encoding="utf-8")
        self.assertIn(f"- cron: '{due.MINUTE} {','.join(map(str, due.HOURS))} * * *'", text)


class SpentLimitTest(unittest.TestCase):
    """12-26, user: the surface observations go to the main key when the general account's limit is spent."""

    def session(self, asked, status):
        def get(url, params, timeout):
            asked.append((url.split("/")[2], url.rsplit("/", 1)[1], params["authKey"]))
            code = status(params["authKey"], url)
            return mock.Mock(status_code=code, content=ASOS_TEXT.encode() if code == 200 else b"limit of KEY-1")
        return mock.Mock(get=get)

    def setUp(self):
        patch = mock.patch.dict(apihub_aux._spent, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_last_key_answers_when_the_limits_of_the_others_are_spent(self):
        """12-27: the hub did not reset the counters at midnight; the backup key is the third one."""
        asked, events, keys = [], [], ["KEY-1", "KEY-2", "KEY-3"]
        session = self.session(asked, lambda key, url: 200 if key == "KEY-3" else 403)
        for _ in range(3):
            self.assertIn("108", obs.fetch_text(session, obs.ASOS_URL, {}, keys, emit=events.append))
        self.assertEqual([key for _, _, key in asked], ["KEY-1", "KEY-2", "KEY-3", "KEY-3", "KEY-3"])
        self.assertEqual([event["event"] for event in events].count("apihub_quota_spent"), 2)
        self.assertNotIn("KEY-", json.dumps(events))
        asked.clear()                                   # all spent: the last key still gives the answer
        with self.assertRaisesRegex(obs.ObsError, "HTTP 403 limit of"):
            obs.fetch_text(self.session(asked, lambda key, url: 403), obs.ASOS_URL, {}, keys, emit=events.append)
        self.assertEqual([key for _, _, key in asked], ["KEY-3"])

    def test_each_observation_request_goes_to_the_main_key_when_the_limit_is_spent(self):
        asked, events = [], []
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {
                "KMA_APIHUB_AUTH_KEY_2": "KEY-1", "KMA_APIHUB_HOST_2": ""}), mock.patch.object(job, "OBS_RECENT_DAYS", 0):
            job.Verifier(collector.LocalStorage(root), auth_key=["KEY-1", "KEY-2"], emit=events.append,
                         session=self.session(asked, lambda key, url: 403 if key == "KEY-1" else 200),
                         now=datetime(2026, 12, 18, 17, 15, tzinfo=UTC)).run(steps=("obs",))
        self.assertEqual(asked[:2], [("apihub.kma.go.kr", "kma_sfctm3.php", "KEY-1"),
                                     ("apihub-pub.kma.go.kr", "kma_sfctm3.php", "KEY-2")])
        self.assertGreater(len(asked), 2)               # soundings and daily extremes follow
        self.assertIn({"event": "apihub_quota_spent", "message": "limit of ***"}, events)
        self.assertEqual([key for _, _, key in asked], ["KEY-1"] + ["KEY-2"] * (len(asked) - 1))
        self.assertNotIn("KEY-", json.dumps(events))

    def test_both_refused_or_one_key_alone_fails_as_before(self):
        for keys in ("KEY-1", ["KEY-1", "KEY-2"]):
            with self.assertRaisesRegex(obs.ObsError, "^asos HTTP 403 limit of [*]{3}$"):
                obs.fetch_text(self.session([], lambda key, url: 403), obs.ASOS_URL, {}, keys, emit=lambda event: None,
                               label="asos")
        for keys in ("", []):
            with self.assertRaisesRegex(obs.ObsError, "not set"):
                obs.fetch_text(self.session([], lambda key, url: 200), obs.ASOS_URL, {}, keys)

    def test_key_check_tells_what_each_key_may_read(self):
        events, asked = [], []

        def status(key, url):
            if key == "KEY-2" and "nwp_nc_vars" in url:
                raise base.requests.ConnectTimeout("no answer for KEY-2")
            return 403 if key == "KEY-1" and "sts_ta" in url else 200

        with mock.patch("time.sleep"):
            good = probe.check_small_keys(self.session(asked, status), ["KEY-1", "KEY-2"], events.append,
                                          datetime(2026, 12, 20, 1, tzinfo=UTC))
        checks = [event for event in events if event["event"] == "apihub_small_key_check"]
        self.assertFalse(good)
        self.assertEqual([(check["surface"], check["surface_hour"], check["extremes"], check["kim"]) for check in checks],
                         [(True, True, False, False), (True, True, False, None)])   # the fake text is no KIM file
        self.assertNotIn("KEY-", json.dumps(events))


class ObsOutageTest(unittest.TestCase):
    """12-22 night: KMA APIHUB connections timed out from some runners."""

    def run_obs(self, storage, hours, failed):
        def day(session, key, date, **_):
            found = {f"{hour:02}": {"108": [value]} for hour, value in hours.items()} if date == "20261222" else {}
            return {"format": 1, "date": date, "columns": ["ta"], "hours": found, "failed_hours": list(failed)}
        verifier = job.Verifier(storage, session=object(), auth_key="k", now=datetime(2026, 12, 22, 17, 15, tzinfo=UTC),
                                emit=lambda event: None)
        with mock.patch.object(job, "OBS_RECENT_DAYS", 0), mock.patch.object(obs, "asos_day", day), \
                mock.patch.object(obs, "sonde_day", side_effect=obs.ObsError("down")), \
                mock.patch.object(obs, "ta_stats", return_value={}) as stats:
            index = verifier.run(steps=("obs",))
        return verifier, index["obs"]["asos"].get("20261222"), stats

    def test_an_hour_that_does_not_answer_keeps_its_stored_values(self):
        with tempfile.TemporaryDirectory() as root:
            storage = collector.LocalStorage(root)
            self.run_obs(storage, {0: 1.0, 1: 2.0}, [])
            _, record, _ = self.run_obs(storage, {1: 3.0, 2: 4.0}, [0, 5])
            stored = job.get_gz(storage, record["key"])
            self.assertEqual({hour: rows["108"][0] for hour, rows in stored["hours"].items()}, {"00": 1.0, "01": 3.0, "02": 4.0})
            self.assertEqual(stored["failed_hours"], [0, 5])
            self.assertEqual((record["hours"], record["complete"]), (3, False))

    def test_a_day_stored_by_an_older_parser_is_fetched_again_as_a_whole(self):
        # 12-26: the directions stored since 12-21 were wrong, also on days that were complete.
        def index(storage):
            return json.loads(storage.get(job.INDEX_KEY))["obs"]["asos"]["20261218"]
        with tempfile.TemporaryDirectory() as root:
            storage = collector.LocalStorage(root)
            old = {"key": job.day_key("asos", "20261218"), "hours": 24, "complete": True}
            job.put_gz(storage, old["key"], {"hours": {"00": {"108": [1.0]}}})
            collector.put_json(storage, job.INDEX_KEY, {"format": 1, "obs": {"asos": {"20261218": old}}}, "no-cache")
            answers, asked = [([5], 23), ([], 20), ([], 24)], []

            def day(session, key, date, **_):
                asked.append(date)
                failed, count = answers.pop(0) if date == "20261218" else ([], 24)
                return {"format": 1, "date": date, "columns": ["ta"], "failed_hours": failed,
                        "hours": {f"{hour:02}": {"108": [2.0]} for hour in range(count)}}

            def run():
                asked.clear()
                with mock.patch.object(obs, "asos_day", day), mock.patch.object(obs, "sonde_day", side_effect=obs.ObsError("down")), \
                        mock.patch.object(obs, "ta_stats", return_value={}):
                    job.Verifier(storage, session=object(), auth_key="k", now=datetime(2026, 12, 26, 5, tzinfo=UTC),
                                 emit=lambda event: None).run(steps=("obs",))
                return list(asked)
            for _ in range(2):  # an incomplete answer replaces nothing
                self.assertIn("20261218", run())
                self.assertEqual(index(storage), old)
            self.assertIn("20261218", run())
            self.assertEqual((index(storage)["rev"], index(storage)["complete"]), (obs.ASOS_REV, True))
            self.assertEqual(job.get_gz(storage, old["key"])["hours"]["00"], {"108": [2.0]})
            self.assertNotIn("20261218", run())

    def test_many_outdated_days_come_a_week_at_a_time(self):
        days = [f"202612{n:02}" for n in range(1, 18)]
        with tempfile.TemporaryDirectory() as root:
            storage = collector.LocalStorage(root)
            old = {day: {"key": job.day_key("asos", day), "hours": 24, "complete": True, "rev": obs.ASOS_REV - 1} for day in days}
            collector.put_json(storage, job.INDEX_KEY, {"format": 1, "obs": {"asos": old}}, "no-cache")
            record = lambda day: {"format": 1, "date": day, "columns": ["ta"], "failed_hours": [],
                                  "hours": {f"{hour:02}": {"108": [2.0]} for hour in range(24)}}
            weeks, single = [], []

            def week(session, key, first, last, **_):
                weeks.append((first, last))
                if first == "20261215" and len(weeks) == 3:
                    raise obs.ObsError("HTTP 504")
                return {day: record(day) for day in days if first <= day <= last}

            def run():
                weeks_before = len(weeks)
                single.clear()
                with mock.patch.object(obs, "asos_days", week), \
                        mock.patch.object(obs, "asos_day", lambda session, key, day, **_: single.append(day) or record(day)), \
                        mock.patch.object(obs, "sonde_day", side_effect=obs.ObsError("down")), \
                        mock.patch.object(obs, "ta_stats", return_value={}):
                    job.Verifier(storage, session=object(), auth_key="k", now=datetime(2026, 12, 26, 5, tzinfo=UTC),
                                 emit=lambda event: None).run(steps=("obs",))
                stored = json.loads(storage.get(job.INDEX_KEY))["obs"]["asos"]
                return weeks[weeks_before:], [day for day in days if stored[day]["rev"] == obs.ASOS_REV]
            self.assertEqual(run(), ([("20261201", "20261207"), ("20261208", "20261214"), ("20261215", "20261217")], days[:14]))
            self.assertEqual(single, ["20261224", "20261225", "20261226"])
            self.assertEqual(run(), ([("20261215", "20261217")], days))

    def test_an_unreachable_host_is_no_error_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            storage = collector.LocalStorage(root)
            _, before, _ = self.run_obs(storage, {0: 1.0}, [])
            verifier, after, stats = self.run_obs(storage, {}, range(24))
            self.assertTrue(verifier.unreachable)
            self.assertFalse(verifier.no_answer)
            self.assertEqual((after, verifier.summary["errors"]), (before, []))
            stats.assert_not_called()


class RetryTest(unittest.TestCase):
    """12-23, user: a run that KMA did not answer is followed by a new runner within minutes."""

    def answers(self, *statuses):
        """An APIHUB that gives these answers in turn, the last one for ever (None: a connect timeout)."""
        import requests
        queue = list(statuses)

        def get(url, params, timeout):
            status = queue.pop(0) if len(queue) > 1 else queue[0]
            if status is None:
                raise requests.ConnectTimeout("no route")
            return mock.Mock(status_code=status, content=b"")
        return mock.Mock(get=get)

    def test_only_a_host_that_never_answers_asks_for_a_new_runner(self):
        for statuses, no_answer in (((None,), True), ((403,), False), ((503,), False),
                                    ((None,) * 6 + (403,), False)):
            with self.subTest(statuses), tempfile.TemporaryDirectory() as root, mock.patch.object(obs.time, "sleep"):
                record = obs.asos_day(self.answers(*statuses), "k", "20261222", sleep=lambda _: None)
                self.assertEqual((record["hours"], record.get("no_answer", False)), ({}, no_answer))

    def test_the_command_tells_the_workflow(self):
        import public_charts_verify as command
        for no_answer, arguments, expected in ((True, [], "no_answer=true\n"), (False, [], ""), (True, ["--dry-run"], "")):
            with self.subTest(no_answer=no_answer, arguments=arguments), tempfile.TemporaryDirectory() as root:
                output = Path(root) / "output"
                output.touch()
                verifier = mock.Mock(unreachable=True, no_answer=no_answer,
                                     summary={"errors": [], "upper_leads": 0, "obs_days": [], "scored": []})
                with mock.patch.dict("os.environ", {"GITHUB_OUTPUT": str(output), "PUBLIC_CHARTS_R2_ACCESS_KEY_ID": ""}), \
                        mock.patch.object(command.job, "Verifier", return_value=verifier), \
                        mock.patch.object(command.r2, "client_from_env", return_value=None), mock.patch("builtins.print"):
                    self.assertEqual(command.main(["run", "--steps", "obs", "--out", root, *arguments]), 0)
                self.assertEqual(output.read_text(encoding="utf-8"), expected)


class JobTest(unittest.TestCase):
    def test_run_cuts_upper_scores_and_summarizes_without_obs_key(self):
        with tempfile.TemporaryDirectory() as root:
            storage = collector.LocalStorage(root)
            now = datetime(2026, 12, 19, 12, tzinfo=UTC)
            leads = list(range(0, 241, 6))
            collector.put_json(storage, collector.STATIONS_KEY,
                               {"stations": [{"id": "47108", "stn": 108, "lat": 37.57, "lon": 126.97, "elevation_m": 86.0}]},
                               "no-cache")
            keys = {model: f"meteogram/station/{model}/2026121800.aaaaaaaaaaaa.json" for model in job.SURFACE_MODELS}
            for model, key in keys.items():
                collector.put_json(storage, key, pack(model, "2026121800", leads, 2.0, 86.0), "x")
            collector.put_json(storage, collector.INDEX_KEY, {"models": {
                model: {"cycles": {"2026121800": {"stations": key}}} for model, key in keys.items()}}, "x")
            obs_day = {"format": 1, "date": "20261218", "columns": list(obs.ASOS_FIELDS),
                       "hours": {"06": {"108": [3.0, -5.0, 1020.0, 2.0, 180.0, 0.0]}}}
            job.put_gz(storage, job.day_key("asos", "20261218"), obs_day)
            events = []
            verifier = job.Verifier(storage, now=now, emit=events.append, upper_factory=lambda model: FakeUpper())
            with mock.patch.object(job, "METEOGRAM_UPPER", ("ecmwf",)):  # gfs cut here, not by the meteogram
                index = mg_index = verifier.run(upper_models=("gfs",))
            self.assertIn("2026121900", index["upper"]["gfs"])
            self.assertEqual(index["upper"]["gfs"]["2026121900"]["filled"], 2)
            self.assertFalse(index["upper"]["gfs"]["2026121900"]["complete"])
            # The obs file was not registered by this run (no key), so register it and score again.
            index["obs"]["asos"] = {"20261218": {"key": job.day_key("asos", "20261218"), "complete": True}}
            collector.put_json(storage, job.INDEX_KEY, index, "no-cache")
            job.Verifier(storage, now=now, emit=events.append, upper_factory=lambda model: FakeUpper()).run(
                steps=("score", "summary"))
            daily = job.get_gz(storage, job.daily_key("20261218"))
            self.assertEqual(daily["sums"]["00"]["gfs"]["t2m"]["6"][0], 1)
            summary = json.loads(storage.get(job.SUMMARY_KEY))
            self.assertEqual(summary["days"][0]["date"], "20261218")
            self.assertIn("t2m", summary["leads"]["sums"])
            self.assertTrue(any(event["event"] == "verify_obs_skipped" for event in events))

    def test_a_refused_write_that_ends_the_run_still_reaches_the_stored_index(self):
        from public_charts import r2, r2_refusals
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as runner, \
                mock.patch.dict("os.environ", {"RUNNER_TEMP": runner}):
            storage = collector.LocalStorage(root)
            collector.put_json(storage, job.INDEX_KEY, {"format": 1, "updated_at": "before"}, "no-cache")
            verifier = job.Verifier(storage, now=datetime(2026, 12, 21, 13, 14, tzinfo=UTC), emit=lambda event: None)
            def refuse(index):
                error = r2.R2Error("Unexpected R2 object key", operation="put")
                r2_refusals.note("verify/obs/tastat/20261220.json.gz", error)
                raise error
            verifier.fetch_obs = refuse
            with self.assertRaises(r2.R2Error):
                verifier.run(steps=("obs",))
            stored = json.loads(storage.get(job.INDEX_KEY))
            self.assertEqual(stored["updated_at"], "before")
            self.assertEqual(stored["refused"][0]["family"], "verify/obs")

    def test_read_through_storage_never_writes_remote(self):
        key = job.SUMMARY_KEY
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            remote = collector.LocalStorage(b)
            remote.put(key, b"remote", cache_control="", content_type="")
            storage = job.ReadThroughStorage(collector.LocalStorage(a), remote)
            self.assertEqual(storage.get(key), b"remote")
            storage.put(key, b"local", cache_control="", content_type="")
            self.assertEqual(storage.get(key), b"local")
            storage.delete(key)
            self.assertIsNone(storage.get(key))
            self.assertEqual(remote.get(key), b"remote")

    def test_a_dry_run_refuses_the_names_r2_refuses(self):
        with tempfile.TemporaryDirectory() as root, self.assertRaises(r2.R2Error):
            collector.LocalStorage(root).put("verify/new.json", b"{}", cache_control="", content_type="")


class UpperSourceTest(unittest.TestCase):
    def test_every_upper_model_has_a_source_and_physical_units(self):
        with tempfile.TemporaryDirectory() as root:
            for model in upper.MODELS:
                upper.UpperSource(model, base.HttpCache(root))
        with self.assertRaises(ValueError):
            upper.UpperSource("xyz", None)
        values = upper.physical({"temperature_850": np.array([273.15]), "temperature_700": np.array([263.15]),
                                 "specific_humidity_700": np.array([0.002]), "geopotential_500": np.array([5600 * upper.G]),
                                 "wind_u_850": np.array([1.0]), "wind_v_850": np.array([2.0]),
                                 "wind_u_300": np.array([3.0]), "wind_v_300": np.array([4.0])}, "2026121800")
        self.assertEqual((values["u_top"][0], values["v_top"][0]), (3.0, 4.0))
        self.assertEqual([upper.top_keys(cycle)[0] for cycle in ("2026043012", "2026050100", "2026103112", "2026110100")],
                         ["wind_u_300", "wind_u_200", "wind_u_200", "wind_u_300"])
        self.assertAlmostEqual(values["t850"][0], 0.0)
        self.assertAlmostEqual(values["z500"][0], 5600.0)
        self.assertTrue(-20 < values["td700"][0] < -10)
        self.assertEqual(upper.leads("ukmo")[-1], 168)


def kma_upper_file(path, lead):
    """GRIB1 like the APIHUB e010 file: surface fields plus t/r/gh/u/v on pressure levels, 20-45N 115-140E."""
    import eccodes as ec
    geometry = (("Ni", 51), ("Nj", 51), ("latitudeOfFirstGridPointInDegrees", 45.0),
                ("latitudeOfLastGridPointInDegrees", 20.0), ("longitudeOfFirstGridPointInDegrees", 115.0),
                ("longitudeOfLastGridPointInDegrees", 140.0), ("iDirectionIncrementInDegrees", 0.5),
                ("jDirectionIncrementInDegrees", 0.5), ("jScansPositively", 0))
    with open(path, "wb") as stream:
        messages = [("regular_ll_sfc_grib1", param, None, value) for param, value in
                    ((167, 280.0), (168, 270.0), (165, 2.0), (166, -1.0), (151, 101000.0), (228, 0.001 * lead))]
        for level in (850, 700, 500, 300, 250):
            messages += [("regular_ll_pl_grib1", 130, level, 273.15 - level / 100.0), ("regular_ll_pl_grib1", 157, level, 50.0),
                         ("regular_ll_pl_grib1", 156, level, 5600.0 + level), ("regular_ll_pl_grib1", 131, level, 20.0),
                         ("regular_ll_pl_grib1", 132, level, 0.0)]
        for sample, param, level, value in messages:
            handle = ec.codes_grib_new_from_samples(sample)
            for key, setting in geometry + (("paramId", param), ("stepRange", str(lead))):
                ec.codes_set(handle, key, setting)
            if level is not None:
                ec.codes_set(handle, "level", level)
            ec.codes_set_values(handle, np.full(51 * 51, value))
            ec.codes_write(handle, stream)
            ec.codes_release(handle)


class TopWindTest(unittest.TestCase):
    LAT, LON = np.arange(35.0, 38.1, 1.0), np.arange(125.0, 129.1, 1.0)

    def made(self, cycle="2026121800"):
        pack = upper.UpperPack("gfs", cycle, self.LAT, self.LON, [12, 24])
        for lead in pack.leads:
            pack.set_lead(lead, {name: np.full((4, 5), 30.0 if name == "u_top" else 4.0) for name in upper.FIELD_NAMES})
        return pack

    def test_a_pack_with_250_hpa_wind_is_read_without_it(self):
        with mock.patch.object(upper, "FIELDS", (*upper.FIELDS[:-2], ("u250", 0.01), ("v250", 0.01))):
            blob = self.made().encode()
        old = upper.UpperPack.decode(blob)
        self.assertAlmostEqual(old.at("t850", 12, 36.5, 127.0), 4.0)
        self.assertIsNone(old.at("u_top", 12, 36.5, 127.0))
        self.assertEqual(old.filled(), [])          # an unfinished cycle's leads are read again, with the new level
        self.assertEqual(upper.UpperPack.decode(self.made().encode()).filled(), [12, 24])

    def test_the_level_follows_the_season_and_the_sums_hold_vector_and_speed(self):
        for cycle, level in (("2026121800", 300), ("2026071800", 200)):
            valid = scores.parse_cycle(cycle) + timedelta(hours=12)
            sondes = {(valid, 138): {str(p): {"u": 27.0 if p == level else 99.0, "v": 0.0} for p in (300, 200)}}
            sums = scores.Sums()
            scores.upper_scores(sums, {("gfs", cycle): self.made(cycle)}, sondes, {138: (36.03, 127.0)})
            n, signed, square, size = sums.sums["00"]["gfs"]["wind_top"]["12"]
            self.assertAlmostEqual(signed, np.hypot(30, 4) - 27)
            self.assertAlmostEqual(square, 25.0)
            self.assertAlmostEqual(size, 5.0)

    def test_months_add_up_their_init_dates(self):
        def day(date, value):
            return {"date": date, "paired_sums": {"00": {"gfs": {"z500": {lead: [1, value, value ** 2, value] for lead in ("24", "72", "120")},
                                                                 "t850": {"72": [1, 1, 1, 1]}}}}}
        months = scores.month_sums([day("20261130", 1.0), day("20261201", 2.0), day("20261202", 3.0)])
        self.assertEqual(months, {"202611": {"gfs": {"72": [1, 1.0, 1.0, 1.0], "120": [1, 1.0, 1.0, 1.0]}},
                                  "202612": {"gfs": {"72": [2, 5.0, 13.0, 5.0], "120": [2, 5.0, 13.0, 5.0]}}})


class HumidityReferenceTest(unittest.TestCase):
    """RH over ice (ECMWF from KMA, KIM) becomes the dewpoint over water that a radiosonde reports (12-29)."""

    def pack(self, model, celsius, dewpoint, meta=None):
        pack = upper.UpperPack(model, "2026122800", [35.0, 36.0], [127.0, 128.0], [24], meta=meta)
        pack.set_lead(24, {name: np.full((2, 2), {"t700": celsius, "td700": dewpoint}.get(name, 1.0)) for name in upper.FIELD_NAMES})
        return pack

    def unmarked(self, pack):
        raw = gzip.decompress(pack.encode())
        length = int.from_bytes(raw[8:12], "little")
        header = json.dumps({key: value for key, value in json.loads(raw[12:12 + length]).items() if key != "humidity"}).encode()
        return gzip.compress(raw[:8] + len(header).to_bytes(4, "little") + header + raw[12 + length:])

    def test_kim_humidity_is_over_ice_below_zero(self):
        for celsius, humidity in ((-25.0, 60.0), (-15.0, 60.0), (5.0, 60.0)):
            found = float(upper.dewpoint_from_rh("kim", np.array(celsius), np.array(humidity)))
            water = float(upper.dewpoint_from_rh("ukmo", np.array(celsius), np.array(humidity))) if celsius > 0 else None
            vapour = lambda t: 6.112 * np.exp(17.67 * t / (t + 243.5))
            share = vapour(found) / vapour(celsius) / (humidity / 100)
            self.assertAlmostEqual(share, {-25.0: 0.785, -15.0: 0.864, 5.0: 1.0}[celsius], 2)   # WMO: ice over water
            self.assertTrue(water is None or abs(found - water) < 0.01)

    def test_a_pack_from_before_is_corrected_once_when_read(self):
        kma = {"source": "0.1 deg (KMA APIHUB e010 Asia)"}
        for model, meta in (("ecmwf", kma), ("kim", None)):
            before = self.unmarked(self.pack(model, -20.0, -20.0, meta))   # RH 100 %
            found = upper.UpperPack.decode(before)
            self.assertAlmostEqual(found.at("td700", 24, 35.5, 127.5), float(upper.dewpoint_from_rh(model, np.array(-20.0), np.array(100.0))), 2)
            self.assertLess(found.at("td700", 24, 35.5, 127.5), -21)
            again = upper.UpperPack.decode(found.encode())
            self.assertAlmostEqual(again.at("td700", 24, 35.5, 127.5), found.at("td700", 24, 35.5, 127.5), 2)

    def test_the_others_are_read_as_they_are(self):
        for model, meta in (("ecmwf", {"source": "open data 0.1 deg"}), ("ecmwf", None), ("icon", None), ("ukmo", None), ("aigfs", None)):
            found = upper.UpperPack.decode(self.unmarked(self.pack(model, -20.0, -20.0, meta)))
            self.assertAlmostEqual(found.at("td700", 24, 35.5, 127.5), -20.0, 2)


class EcmwfFromMeteogramTest(unittest.TestCase):
    def test_apihub_gb1_upper_fields_become_a_pack_beside_the_meteogram_cycle(self):
        from public_charts.meteogram import ecmwf_kma, grid

        class Files:
            def __init__(self, work):
                self.work = work

            def get(self, cycle, lead):
                if lead > 24:
                    raise base.NotReady("later")
                path = f"{self.work}/{lead}.gb1"
                kma_upper_file(path, lead)
                return path

        class Static:
            def static(self, cycle):
                lat, lon = np.arange(20.0, 45.01, 0.5), np.arange(115.0, 140.01, 0.5)
                rows, columns = grid.box_slices(lat, lon)
                terrain = np.zeros((rows.stop - rows.start, columns.stop - columns.start))
                return lat[rows], lon[columns], terrain, np.ones_like(terrain), "ecmwf lsm"

        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as root:
            def factory(model, variant=None):
                source = ecmwf_kma.KmaEcmwfSource(Files(work), Static())
                source.upper_leads = set(upper.leads("ecmwf"))
                return source

            storage = collector.LocalStorage(root)
            now = datetime(2026, 12, 18, 12, tzinfo=UTC)
            job_ = collector.Collector(storage, source_factory=factory, now=now, emit=lambda event: None)
            job_.stations = []
            index = {"format": 1, "models": {}}
            job_.cycle(index, "ecmwf", "2026121800")
            entry = index["models"]["ecmwf"]["cycles"]["2026121800"]
            self.assertTrue(entry["upper"].startswith("verify/upper/ecmwf/2026121800."))
            self.assertRegex(entry["upper"], r2.KEY_PATTERN)
            pack = upper.UpperPack.decode(storage.get(entry["upper"]))
            self.assertEqual(pack.filled(), [12, 24])
            self.assertAlmostEqual(pack.at("t850", 24, 36.0, 127.0), -8.5, places=2)
            self.assertAlmostEqual(pack.at("z500", 12, 36.0, 127.0), 6100.0)
            self.assertAlmostEqual(pack.at("td700", 12, 36.0, 127.0), -16.1, delta=.1)  # 50 % RH of the IFS (partly over ice) at -7 C
            # Verification reads it and does not cut ECMWF itself.
            collector.put_json(storage, collector.INDEX_KEY, index, "no-cache")
            verifier = job.Verifier(storage, now=now, emit=lambda event: None,
                                    upper_factory=lambda model: self.fail("ECMWF must not be cut"))
            self.assertEqual(verifier.upper_packs({"upper": {}}, "20261218")[("ecmwf", "2026121800")].filled(), [12, 24])
            verifier.upper_cycles = lambda model: ["2026121800"]
            verifier.cut_upper({"upper": {}}, ("ecmwf",))
            # A cycle the meteogram missed is cut from open data once it is FALLBACK_HOURS old.
            cut = []
            late = job.Verifier(storage, now=now, emit=lambda event: None, upper_factory=lambda model: cut.append(model) or FakeUpper())
            late.upper_cycles = lambda model: ["2026121712", "2026121800"]
            late.cut_upper({"upper": {}}, ("ecmwf",))
            self.assertEqual(cut, ["ecmwf"])
            # Retention drops the pack with its cycle (deleted once the index is saved).
            job_.discard(entry)
            job_.save(index)
            self.assertIsNone(storage.get(entry["upper"]))


class KimUpperTest(unittest.TestCase):
    def test_names_are_found_once_and_levels_read_from_the_pressure_axis(self):
        import io
        import h5py

        def netcdf(name, scale, level):
            # lvl_lst answers one level; this one carries no pressure axis.
            buffer = io.BytesIO()
            with h5py.File(buffer, "w") as data:
                data["lat"] = np.arange(40.75, 31.24, -0.25)
                data["lon"] = np.arange(122.25, 134.26, 0.25)
                data[name] = np.full((1, len(data["lat"]), len(data["lon"])), level * scale)
            return buffer.getvalue()

        from public_charts.meteogram.kim_api import KimUnknownVariable

        class Api:
            calls = []

            def get(self, cycle, lead, name, *, data, area, reader, extra):
                self.calls.append(name)
                known = {"T": 0.4, "rh": 0.08, "gh": 11.0, "u": 0.02, "V": 0.0}
                if name not in known:
                    raise KimUnknownVariable(name)
                return reader(netcdf(name, known[name], int(extra["lvl_lst"])), name)

        source = upper.UpperSource("kim", None)
        source._kim, source._kim_names = Api(), {}
        lat, lon, fields = source.kim("2026121800", 12)
        self.assertEqual((lat[0], lon[-1]), (31.5, 134.0))
        self.assertAlmostEqual(float(fields["t850"].mean()), 340.0 - 273.15)
        self.assertAlmostEqual(float(fields["z500"].mean()), 5500.0)
        # Documented names first, then fallbacks; one call per level.
        self.assertEqual(Api.calls, ["T", "T", "rh", "hgt", "gh", "u", "u", "v", "V", "V"])
        Api.calls.clear()
        source.kim("2026121800", 24)
        self.assertEqual(Api.calls, ["T", "T", "rh", "gh", "u", "u", "V", "V"])  # names remembered


class FakeOpenMeteo:
    """meta.json and /v1/ensemble as the live API answers (12-22): one object for one station, else a list."""

    def __init__(self, start, available=None, **change):
        self.start, self.available = start, available or start + timedelta(hours=9, minutes=23)
        self.change, self.calls = change, []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        if self.change.get("status"):
            return mock.Mock(status_code=self.change["status"], content=b"busy")
        if url.endswith("meta.json"):
            start = self.start
            if self.change.get("next_run") and len(self.calls) > 1:
                start += timedelta(hours=6)
            body = {"last_run_initialisation_time": int(start.timestamp()), "last_run_availability_time": int(self.available.timestamp())}
        else:
            hours = range(0, 361)
            values = {"temperature_2m": [2.0] * 361, "dew_point_2m": [-4.0] * 361, "pressure_msl": [1021.0] * 361,
                      "precipitation": [0.2] * 361, "wind_speed_10m": [3.0] * 361, "wind_direction_10m": [180.0] * 361}
            if self.change.get("gap"):
                values["temperature_2m"][200] = None
            body = [{"latitude": 37.55, "longitude": 126.95, "hourly_units": {"time": "unixtime", **openmeteo.UNITS, **self.change.get("units", {})},
                     "hourly": {"time": [int((self.start + timedelta(hours=h)).timestamp()) for h in hours], **values}}
                    for _ in params["latitude"].split(",")]
            body = body[0] if len(body) == 1 else body
        return mock.Mock(status_code=200, content=json.dumps(body).encode())


class GuestTest(unittest.TestCase):
    START = datetime(2026, 12, 22, tzinfo=UTC)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.public = collector.LocalStorage(Path(folder.name) / "public")
        self.private = collector.LocalStorage(Path(folder.name) / "private")
        self.stations = [{"id": f"47{n}", "stn": n, "lat": 37.57, "lon": 126.97, "elevation_m": 86.0} for n in range(100, 197)]
        collector.put_json(self.public, collector.STATIONS_KEY, {"stations": self.stations}, "no-cache")
        self.events = []

    def verifier(self, session, now, private="own"):
        return job.Verifier(self.public, session=session, now=now, emit=self.events.append,
                            private=self.private if private == "own" else private)

    def test_a_run_is_fetched_once_and_kept_in_the_private_bucket_only(self):
        session = FakeOpenMeteo(self.START)
        index = {}
        self.verifier(session, self.START + timedelta(hours=9, minutes=25)).fetch_guests(index)
        self.assertEqual(index["guests"]["weathernext"], {})  # its servers may still disagree
        now = self.START + timedelta(hours=10, minutes=14)
        self.verifier(session, now).fetch_guests(index)
        self.assertEqual(list(index["guests"]["weathernext"]), ["2026122200"])
        key = job.guest_key("weathernext", "2026122200")
        self.assertIsNone(self.public.get(key))
        pack = job.get_gz(self.private, key)
        self.assertEqual((len(pack["stations"]), pack["leads"][0], pack["leads"][-1]), (97, 1, 360))
        self.assertEqual(pack["stations"]["47108"]["v10"][0], 3.0)  # 3 m/s from the south
        requests_made = [params for url, params in session.calls if params]
        self.assertEqual([len(params["latitude"].split(",")) for params in requests_made], [50, 47])
        self.assertEqual((requests_made[0]["start_hour"], requests_made[0]["end_hour"]), ("2026-12-22T00:00", "2027-01-06T00:00"))
        count = len(session.calls)
        self.verifier(session, now + timedelta(hours=1)).fetch_guests(index)
        self.assertEqual(len(session.calls), count + 1)  # only the run time is asked again
        # Nothing public carries a value: the index names the cycle and the event counts.
        self.assertEqual(set(index["guests"]["weathernext"]["2026122200"]), {"stations", "fetched_at"})
        self.assertEqual({key for event in self.events for key in event}, {"event", "model", "cycle", "stations", "leads", "stored"})

    def test_a_run_from_googles_bucket_replaces_open_meteo(self):
        now = self.START + timedelta(hours=10)
        index = {}
        self.verifier(FakeOpenMeteo(self.START), now).fetch_guests(index)
        self.assertNotIn("source", index["guests"]["weathernext"]["2026122200"])
        for cycle in ("2026122200", "2026121912"):  # the second one Open-Meteo no longer has
            job.put_gz(self.private, job.guest_key("weathernext", cycle), {"source": "gcs", "stations": {"47108": {}}, "leads": [6]})
        session = FakeOpenMeteo(self.START)
        self.verifier(session, now + timedelta(hours=1)).fetch_guests(index)
        self.assertEqual({cycle: entry["source"] for cycle, entry in index["guests"]["weathernext"].items()},
                         {"2026122200": "gcs", "2026121912": "gcs"})
        self.assertEqual(len(session.calls), 1)  # the run is known, so Open-Meteo is not asked for it

    def test_06_and_18_utc_runs_are_left_alone(self):
        index = {}
        start = self.START + timedelta(hours=6)
        self.verifier(FakeOpenMeteo(start), start + timedelta(hours=11)).fetch_guests(index)
        self.assertEqual(index["guests"]["weathernext"], {})

    def test_a_doubtful_answer_is_not_stored(self):
        now = self.START + timedelta(hours=10)
        for change, text in (({"next_run": True}, "new run"), ({"gap": True}, "every lead"), ({"status": 429}, "429"),
                             ({"units": {"wind_speed_10m": "km/h"}}, "wind_speed_10m")):
            index = {}
            with self.subTest(text), self.assertRaisesRegex(openmeteo.OpenMeteoError, text):
                self.verifier(FakeOpenMeteo(self.START, **change), now).fetch_guests(index)
            self.assertFalse(index.get("guests", {}).get("weathernext"))

    def test_a_guest_that_fails_costs_the_others_nothing(self):
        verifier = self.verifier(FakeOpenMeteo(self.START, status=500), self.START + timedelta(hours=10))
        index = verifier.run(steps=("guests", "score", "summary"))
        self.assertEqual([error["step"] for error in verifier.summary["errors"]], ["guests"])
        self.assertIn("updated_at", index)

    def test_a_dry_run_reads_the_run_and_writes_it_nowhere(self):
        index = {}
        self.verifier(FakeOpenMeteo(self.START), self.START + timedelta(hours=10), job.ReadOnlyStorage(self.private)).fetch_guests(index)
        self.assertIsNone(self.private.get(job.guest_key("weathernext", "2026122200")))
        self.assertEqual((self.events[-1]["stations"], self.events[-1]["stored"]), (97, False))

    def test_a_stored_run_missing_from_the_index_is_not_fetched_again(self):
        session, now = FakeOpenMeteo(self.START), self.START + timedelta(hours=10)
        self.verifier(session, now).fetch_guests({})
        count, index = len(session.calls), {}
        self.verifier(session, now).fetch_guests(index)
        self.assertEqual(len(session.calls), count + 1)
        self.assertEqual(index["guests"]["weathernext"]["2026122200"]["stations"], 97)

    def score(self, guest, now=None, days=12):
        asos = {(self.START + timedelta(hours=h), 108): {"ta": 3.0, "td": -5.0, "ps": 1020.0, "ws": 2.0, "wd": 180.0, "rn": 0.1}
                for h in range(24 * days)}
        stations = {"47108": self.stations[8]}
        leads = list(range(0, 241, 3))
        packs = {(model, "2026122200"): pack(model, "2026122200", leads, 2.0, 186.0) for model in scores.MODEL_MAX_LEAD}
        if guest:
            packs["weathernext", "2026122200"] = openmeteo.fetch(FakeOpenMeteo(self.START), stations, self.START)
        sums = scores.Sums()
        scores.surface_scores(sums, packs, stations, asos, now=now)
        return scores.daily_record("20261222", sums, sorted(scores.MODEL_MAX_LEAD), generated_at="x")

    def test_the_others_score_the_same_with_and_without_a_guest(self):
        alone, together = self.score(False), self.score(True)
        self.assertNotIn("guests", alone)
        for name in ("paired_sums", "paired_contingency", "models"):
            self.assertEqual(alone[name], together[name])
        guest = together["guests"]["weathernext"]
        self.assertEqual(set(guest["paired_sums"]["00"]), {*scores.MODEL_MAX_LEAD, "weathernext"})
        own = guest["paired_sums"]["00"]["weathernext"]
        # No grid elevation: the corrected and the uncorrected error are the same one.
        self.assertEqual((own["t2m"]["6"][1], own["t2m_raw"]["6"][1]), (-1.0, -1.0))
        self.assertAlmostEqual(own["precip6"]["6"][1], 1.2 - 0.6)
        groups = {"surface": [*scores.MODEL_MAX_LEAD, "weathernext"], "upper": []}
        day = scores.summarize_day(guest, groups)
        self.assertEqual(set(day["ranked"]), set(scores.SURFACE_VARS))
        self.assertEqual(day["sums"]["t2m"]["weathernext"][0], 28)

    def test_a_guest_value_counts_an_hour_after_its_time(self):
        def last(now):
            record = self.score(True, now)
            return max(map(int, record["guests"]["weathernext"]["paired_sums"]["00"]["weathernext"]["mslp"]))
        self.assertEqual(last(self.START + timedelta(hours=24, minutes=59)), 18)
        self.assertEqual(last(self.START + timedelta(hours=25)), 24)

    def test_a_guests_upper_air_is_compared_where_it_exists(self):
        lat, lon = [35.0, 38.0], [125.0, 130.0]
        def upper_pack(model, t850):
            made = upper.UpperPack(model, "2026122200", lat, lon, [12, 24])
            for lead in made.leads:
                made.set_lead(lead, {name: np.full((2, 2), t850 if name == "t850" else 5.0) for name in upper.FIELD_NAMES})
            return made
        packs = {(model, "2026122200"): upper_pack(model, 1.0) for model in scores.MODEL_MAX_LEAD}
        sondes = {(self.START + timedelta(hours=lead), 138): {"850": {"t": 0.0, "lat": 36.0, "lon": 127.0}} for lead in (12, 24)}
        def scored(extra, now):
            sums = scores.Sums()
            scores.upper_scores(sums, {**packs, **extra}, sondes, {}, now=now)
            return scores.daily_record("20261222", sums, sorted(scores.MODEL_MAX_LEAD), generated_at="x")
        self.verifier(None, self.START)
        self.private.put(job.guest_upper_key("weathernext", "2026122200"), upper_pack("weathernext", 0.5).encode(),
                         cache_control="private, no-store", content_type="application/gzip")
        guests = self.verifier(None, self.START).guest_uppers("20261222")
        self.assertEqual(list(guests), [("weathernext", "2026122200")])
        alone, together = scored({}, self.START), scored(guests, self.START + timedelta(hours=24, minutes=30))
        self.assertEqual(alone["paired_sums"], together["paired_sums"])
        cells = together["guests"]["weathernext"]["paired_sums"]["00"]
        self.assertEqual({lead: cell[:2] for lead, cell in cells["weathernext"]["t850"].items()}, {"12": [1, 0.5]})    # +24 h is too fresh
        self.assertEqual(cells["gfs"]["t850"]["12"][:2], [1, 1.0])

    def test_the_summary_keeps_the_guest_apart(self):
        day, now = "20261222", self.START + timedelta(days=12)
        models = {}
        for model in scores.MODEL_MAX_LEAD:
            entries = {}
            for hour in scores.CYCLES:
                key = r2_keys.METEOGRAM_PACK(model, day + hour, "0" * 12)
                collector.put_json(self.public, key, pack(model, day + hour, list(range(0, 241, 3)), 2.0, 186.0), "no-cache")
                entries[day + hour] = {"stations": key}
            models[model] = {"cycles": entries}
        collector.put_json(self.public, collector.INDEX_KEY, {"models": models}, "no-cache")
        obs_index = {}
        for back in range(13):
            date = (self.START + timedelta(days=back)).strftime("%Y%m%d")
            row = {"ta": 3.0, "td": -5.0, "ps": 1020.0, "ws": 2.0, "wd": 180.0, "rn": 0.1}
            record = {"date": date, "columns": list(row), "hours": {f"{h:02}": {"108": list(row.values())} for h in range(24)}}
            job.put_gz(self.public, job.day_key("asos", date), record)
            obs_index[date] = {"complete": True}
        stations = {station["id"]: station for station in self.stations}
        guests = {}
        for hour in scores.CYCLES:
            start = self.START + timedelta(hours=int(hour))
            job.put_gz(self.private, job.guest_key("weathernext", day + hour), openmeteo.fetch(FakeOpenMeteo(start), stations, start))
            guests[day + hour] = {"stations": 97}
        collector.put_json(self.public, job.INDEX_KEY, {"format": 1, "obs": {"asos": obs_index}, "guests": {"weathernext": guests}}, "no-cache")
        verifier = self.verifier(None, now)
        verifier.run(steps=("score", "summary"))
        self.assertEqual(verifier.summary["errors"], [])
        summary = collector.load_json(self.public, job.SUMMARY_KEY)
        found = summary["days"][0]
        self.assertNotIn("weathernext", summary["models"])
        self.assertNotIn("weathernext", found["sums"]["t2m"])
        self.assertNotIn("weathernext", found["missing"] + found["models"])
        self.assertIn("weathernext", found["guests"]["weathernext"]["sums"]["t2m"])
        self.assertIn("t2m", found["guests"]["weathernext"]["ranked"])
        self.assertEqual(summary["guests"]["weathernext"]["from"], day)
        self.assertEqual(summary["guests"]["weathernext"]["leads"]["sums"]["t2m"]["weathernext"]["240"][0], 2)
        # The permanent public forecast file and the guidance's station file never hold it.
        self.assertNotIn("weathernext", job.get_gz(self.public, job.forecast_key(day))["cycles"]["00"])
        self.assertNotIn("weathernext", station_scores.MODELS)
        plain = collector.load_json(self.public, job.STATIONS_KEY)
        joined = collector.load_json(self.public, job.stations_with_key("weathernext"))
        self.assertNotIn("weathernext", plain["groups"]["d1_3"]["models"])
        self.assertEqual(joined["groups"]["d1_3"]["models"][-1], "weathernext")


class LayoutTest(unittest.TestCase):
    def test_r2_accepts_verify_keys(self):
        for key in ("verify/index.json", "verify/summary.json", "verify/obs/asos/20261218.json.gz",
                    "verify/obs/sonde/20261218.json.gz", "verify/daily/20261218.json.gz",
                    "verify/upper/gfs/2026121800.0123456789ab.bin.gz", job.day_key("tastat", "20261220")):
            self.assertIsNotNone(r2.KEY_PATTERN.fullmatch(key), key)
        self.assertIsNone(r2.KEY_PATTERN.fullmatch("verify/other.json"))

    def test_stations_add_every_asos_hidden_from_the_panel(self):
        info = {108: {"lat": 37.57, "lon": 126.97, "elevation_m": 86.0, "source": "SFC"},
                211: {"lat": 38.06, "lon": 128.17, "elevation_m": 200.0, "source": "SFC", "kma_name": "인제", "group": stations.centre("11D10401")},
                999: {"lat": 37.0, "lon": 127.0, "elevation_m": 10.0, "source": "AWS"}}
        built = stations.build_stations(info, "t")
        ids = {station["id"]: station for station in built["stations"]}
        self.assertTrue(ids["47108"]["panel"])
        self.assertEqual((ids["47211"]["panel"], ids["47211"]["name"], ids["47211"]["group"]), (False, "인제", "47104"))
        # 21F20102 is Yeonggwang on the west coast; an unknown zone has no centre.
        self.assertEqual([stations.centre(zone) for zone in ("21F20102", "21F10602", "11H20304", "11B20101", "", None)],
                         ["47156", "47146", "47159", "47108", None, None])
        self.assertNotIn("47999", ids)


if __name__ == "__main__":
    unittest.main()
