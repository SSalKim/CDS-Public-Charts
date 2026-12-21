import tempfile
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
        wait(9, model="icon")  # ICON is not staged
        wait(9, cycle="2026122012")  # too old a cycle
        clock[0] = mg.STAGE_WAIT_SECONDS + 1
        wait(9)  # waited long enough: download, and stop waiting for this cycle
        staged[9] = True
        wait(15)
        self.assertIn(("gfs", "2026122100"), mg._stage_gave_up)


if __name__ == "__main__":
    unittest.main()
