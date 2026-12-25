import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

import numpy as np

from public_charts import grib_stage, sources as base
from public_charts.meteogram import collector
from public_charts.meteogram import sources as mg

GFS = "https://noaa-gfs-bdp-pds.s3.amazonaws.com/gfs.20261221/00/atmos/gfs.t00z.pgrb2.0p25.f006"
NOMADS = "https://nomads.ncep.noaa.gov/pub/data/nccf/com/gfs/prod/gfs.20261221/00/atmos/gfs.t00z.pgrb2.0p25.f006"


def field(value=280.0):
    lat, lon = np.arange(20.0, 50.01, 0.25), np.arange(110.0, 150.01, 0.25)
    values = np.full((len(lat), len(lon)), value, dtype=np.float32) + lat[:, None].astype(np.float32)
    return base.Decoded(values, lat, lon, {"endStep": 6, "startStep": 0, "units": "K"})


class StageTest(unittest.TestCase):
    def test_r2_accepts_stage_keys(self):
        from public_charts import r2
        self.assertTrue(r2.KEY_PATTERN.fullmatch(grib_stage.object_key("gfs", "2026122112", 6)))
        self.assertFalse(r2.KEY_PATTERN.fullmatch("stage/grib/gfs/2026122112/x.npz"))

    def tearDown(self):
        grib_stage.READER = grib_stage.RECORDER = None
        base.DECODE_BOX = None

    def test_names_do_not_depend_on_the_mirror(self):
        self.assertEqual(grib_stage.relative(GFS), grib_stage.relative(NOMADS))
        self.assertEqual(grib_stage.model_of(grib_stage.relative(GFS)), "gfs")
        self.assertEqual(grib_stage.model_of("/20261221/00/WXO-DD/model_gdps/15km/00/006/20261221T00Z_MSC_GDPS_AirTemp_IsbL-0850_LatLon0.15_PT006H.grib2"), "cmc")
        self.assertEqual(grib_stage.model_of("/20261221/00z/aifs-single/0p25/oper/x.grib2"), "aifs")
        self.assertIsNone(grib_stage.relative("https://example.com/a"))
        self.assertTrue(grib_stage.wanted("temperature_850"))
        self.assertTrue(grib_stage.wanted("pressure_msl"))
        self.assertFalse(grib_stage.wanted("temperature_300"))
        self.assertTrue(grib_stage.wanted("wind_u_300") and grib_stage.wanted("wind_v_200"))   # the verified top wind
        self.assertFalse(grib_stage.wanted("wind_u_250"))
        self.assertTrue(grib_stage.icon_wanted("U", 300))
        self.assertFalse(grib_stage.icon_wanted("T", 300))
        self.assertFalse(grib_stage.wanted("precipitation_type"))

    def test_record_upload_merge_and_lookup(self):
        with tempfile.TemporaryDirectory() as root:
            storage = collector.LocalStorage(root)
            events = []
            recorder = grib_stage.Recorder(storage, emit=events.append)
            recorder.add(GFS, (10, 99), "2026122100", 6, "temperature_850", field())
            recorder.add(GFS, (100, 199), "2026122100", 6, "temperature_300", field())  # not wanted
            recorder.flush()
            recorder.wait()
            recorder.add(NOMADS, (200, 299), "2026122100", 6, "pressure_msl", field(101000.0))
            recorder.flush()
            recorder.wait()
            staged = grib_stage.decode(storage.get(grib_stage.object_key("gfs", "2026122100", 6)))
            self.assertEqual(len(staged), 2)  # merged with the first upload
            reader = grib_stage.Reader(storage.get)
            hit = reader.lookup(NOMADS, (10, 99), "2026122100", 6, "temperature_850")
            south, north, west, east = grib_stage.BOX
            self.assertEqual((hit.latitude[0], hit.latitude[-1], hit.longitude[0], hit.longitude[-1]), (south, north, west, east))
            np.testing.assert_allclose(hit.values[:, 0], 280.0 + hit.latitude)
            self.assertEqual(hit.metadata["endStep"], 6)
            self.assertIsNone(reader.lookup(GFS, (10, 98), "2026122100", 6, "temperature_850"))
            self.assertIsNone(reader.lookup(GFS, (10, 99), "2026122100", 9, "temperature_850"))
            self.assertEqual((reader.hits, reader.misses), (1, 2))
            self.assertEqual([event["event"] for event in events], ["grib_stage_put", "grib_stage_put"])

    def test_a_scrap_waits_for_the_lead_of_its_hour(self):
        class Counting(collector.LocalStorage):
            puts = 0

            def put(self, *args, **kwargs):
                Counting.puts += 1
                return super().put(*args, **kwargs)

        with tempfile.TemporaryDirectory() as root:
            storage = Counting(root)
            key = grib_stage.object_key("gfs", "2026122100", 6)
            other = grib_stage.Recorder(storage, emit=lambda event: None, hold_seconds=0.4)
            own = grib_stage.Recorder(storage, emit=lambda event: None)
            other.add(GFS, (1, 9), "2026122100", 6, "precipitation", field())
            other.flush()
            time.sleep(0.1)
            self.assertIsNone(storage.get(key), "a scrap is not uploaded at once")
            for n, name in enumerate(("precipitation", "temperature_2m", "pressure_msl")):
                own.add(GFS, (10 * n + 1, 10 * n + 9), "2026122100", 6, name, field())
            own.flush()
            deadline = time.monotonic() + 5
            while other.queue.unfinished_tasks or own.queue.unfinished_tasks or other.held:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            self.assertEqual((Counting.puts, len(grib_stage.decode(storage.get(key)))), (1, 3))
            # Nobody draws +12 h here: its scrap goes up on its own once the wait is over.
            other.add(GFS, (1, 9), "2026122100", 12, "precipitation", field())
            other.flush()
            while storage.get(grib_stage.object_key("gfs", "2026122100", 12)) is None:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)

    def test_icon_and_ukmo_regions_round_trip(self):
        from public_charts import icon, ukmo
        with tempfile.TemporaryDirectory() as root:
            storage = collector.LocalStorage(root)
            grib_stage.RECORDER = grib_stage.Recorder(storage, emit=lambda event: None)
            # ICON: the chart's remap on the chart lattice, read back on the meteogram's own box.
            lat, lon = np.arange(-5.0, 85.01, 0.125), np.arange(20.0, 220.01, 0.125)
            remapped = base.Decoded((np.add.outer(lat, lon) % 50).astype(np.float32), lat, lon,
                                    {"units": "K", "endStep": 6, "stepType": "instant"})
            url = icon.source_url("2026122100", 6, "T", 850)
            grib_stage.icon_record(url, "2026122100", 6, "T", 850, remapped)
            grib_stage.icon_record(icon.source_url("2026122100", 6, "T", 300), "2026122100", 6, "T", 300, remapped)
            # UKMO: a region read with two pressure levels.
            ulat, ulon = np.arange(29.0, 45.0, 0.09), np.arange(115.0, 138.0, 0.14)
            arrays = {"latitude": ulat, "longitude": ulon,
                      "value_850": np.add.outer(ulat, ulon), "flag_850": np.ones((len(ulat), len(ulon)), np.int8),
                      "value_700": np.add.outer(ulat, ulon) - 10, "flag_700": np.zeros((len(ulat), len(ulon)), np.int8)}
            uurl = ukmo.source_url("2026122100", 6, "temperature_on_pressure_levels")
            grib_stage.ukmo_record(uurl, "2026122100", 6, arrays,
                                   {"url": uurl, "variable": "air_temperature", "attrs": {"units": "K"}, "bounds_seconds": None})
            grib_stage.RECORDER.flush()
            grib_stage.RECORDER.wait()
            grib_stage.RECORDER = None
            grib_stage.READER = grib_stage.Reader(storage.get)
            bounds = mg.ICON_BOUNDS
            hit = grib_stage.icon_lookup(url, "2026122100", 6, "T", 850, bounds)
            own = np.arange(bounds[0], bounds[1] + 0.0625, 0.125), np.arange(bounds[2], bounds[3] + 0.0625, 0.125)
            np.testing.assert_array_equal(hit.latitude, own[0])
            np.testing.assert_array_equal(hit.longitude, own[1])
            np.testing.assert_array_equal(hit.values, (np.add.outer(*own) % 50).astype(np.float32))
            self.assertIsNone(grib_stage.icon_lookup(url, "2026122100", 6, "T", 300, bounds))  # not staged
            self.assertIsNone(grib_stage.icon_lookup(url, "2026122100", 6, "T", 850, icon.BOUNDS))  # beyond BOX
            reader = ukmo.NativeReader(root + "/native", "2026122100", bounds=grib_stage.BOX)
            with mock.patch.object(ukmo.NativeReader, "download", side_effect=AssertionError("downloaded")):
                got, meta = reader.field(6, "temperature_on_pressure_levels", (850, 700), unit="K")
            self.assertTrue(meta["staged"])
            self.assertEqual((got["latitude"][0] >= 31.0, got["latitude"][-1] <= 41.0), (True, True))
            np.testing.assert_allclose(got["value_700"], np.add.outer(got["latitude"], got["longitude"]) - 10, atol=1e-4)
            self.assertEqual(got["flag_850"].dtype, np.int8)
            # A level the charts did not read is downloaded; a reader on another box never reads the stage.
            self.assertIsNone(grib_stage.ukmo_lookup(uurl, "2026122100", 6, "x", (500,), grib_stage.BOX))
            self.assertIsNone(grib_stage.ukmo_lookup(uurl, "2026122100", 6, "x", (850,), ukmo.BOUNDS))

    def test_decode_message_uses_the_stage_and_records(self):
        staged = grib_stage.crop(field(270.0))

        class Reader:
            def lookup(self, url, byte_range, cycle, hour, key):
                return staged if key == "temperature_850" else None

        class Client:
            calls = []

            def get(self, url, byte_range=None):
                self.calls.append(byte_range)
                return b"GRIB"

        grib_stage.READER = Reader()
        client = Client()
        hit = base.decode_message(client, GFS, (1, 2), "2026122100", 6, "temperature_850")
        self.assertEqual(client.calls, [])  # no download
        np.testing.assert_allclose(hit.values, staged.values)
        hit.values[:] = 0  # a copy: the staged field is not changed by the caller
        self.assertGreater(float(staged.values.min()), 0)
        grib_stage.READER = None
        recorded = []
        grib_stage.RECORDER = mock.Mock(add=lambda *args: recorded.append(args))
        with mock.patch.object(base, "decode", return_value=field()) as decoded:
            base.decode_message(client, GFS, (3, 4), "2026122100", 6, "temperature_850")
        decoded.assert_called_once()
        self.assertEqual(client.calls, [(3, 4)])
        self.assertEqual(recorded[0][:5], (GFS, (3, 4), "2026122100", 6, "temperature_850"))

    def test_meteogram_waits_only_while_the_charts_keep_up(self):
        clock = [0.0]
        staged = {6: True}

        class Reader:
            def staged(self, model, cycle, hour):
                return staged.get(hour, False)

        grib_stage.READER = Reader()
        mg._stage_waits.clear()
        mg._stage_gave_up.clear()
        now = datetime(2026, 12, 21, 5, tzinfo=timezone.utc)
        wait = lambda lead, model="gfs", cycle="2026122100": mg.wait_for_charts(model, cycle, lead, clock=lambda: clock[0], now=now)
        wait(6)  # staged: go on
        wait(7)  # not a chart lead: download
        wait(12)  # previous chart lead (+9 h) not staged: the charts are behind, download
        with self.assertRaises(base.NotReady):
            wait(9)  # +6 h staged, +9 h not yet: wait
        wait(9, model="kim")  # KIM is not staged
        wait(9, cycle="2026122012")  # too old a cycle
        clock[0] = mg.STAGE_WAIT_SECONDS + 1
        wait(9)  # waited long enough: download, and stop waiting for this cycle
        staged[9] = True
        wait(15)
        self.assertIn(("gfs", "2026122100"), mg._stage_gave_up)


if __name__ == "__main__":
    unittest.main()
