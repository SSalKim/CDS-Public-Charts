"""The GRIB fields the compute helper decodes reach the weekly guidance with the lead's images (12-30)."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

import public_charts_helper
from public_charts import grib_stage, parallel, remote, sources
from public_charts.meteogram import collector

CYCLE, SHA, SESSION = "2026123000", "c"*40, "123-1"
LEAD = {"model": "aifs", "cycle": CYCLE, "hour": 252}
LEASE = {"id": "a"*32, "target": LEAD}
ROOT = "https://data.ecmwf.int/forecasts/20261230/00z/aifs-single/0p25/oper/20261230000000-{}h-oper-fc.grib2"


def field(value):
    lat, lon = np.arange(20., 50.01, .25), np.arange(110., 150.01, .25)
    return sources.Decoded(np.full((len(lat), len(lon)), value, np.float32)+lat[:, None].astype(np.float32),
                           lat, lon, {"units": "K", "endStep": 252})


def read(hour, key, start=0):
    """A message as the charts read it; its value tells the fields apart."""
    with patch.object(sources, "decode", return_value=field(hour+start)):
        return sources.decode_message(Mock(), ROOT.format(hour), (start, start+9), CYCLE, hour, key)


class HelperStageTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.storage = collector.LocalStorage(str(self.root/"r2"))
        self.addCleanup(lambda: (setattr(grib_stage, "SPOOL", None), setattr(grib_stage, "RECORDER", None)))

    def draw(self, target=LEAD, fail=False):
        """The helper's lead: one field read while it was prepared, two while it is drawn."""
        grib_stage.spool_from_env({grib_stage.SPOOL_ENV: str(self.root/"spool")})
        read(target["hour"], "temperature_850", 10)
        def renderer(model, cycle, hour, raw, existing, emit, **kwargs):
            read(hour, "pressure_msl", 20)
            read(hour, "temperature_300", 30)            # nobody reads it
            read(hour-12, "precipitation", 40)           # the lead before it hands this one over
            if fail:
                raise sources.NotReady("late")
            return {"complete": True}
        return parallel.stage_lead(target, self.root/"helper", set(), renderer=renderer)

    def receive(self, bundle, files):
        events = []
        recorder = grib_stage.Recorder(self.storage, emit=lambda event: None)
        broker = remote.RemoteCoordinator(None, SESSION, SHA, Mock(known=lambda target: set()), self.root/"main",
                                          lambda *a: None, stage=recorder, emit=events.append)
        broker.leases[LEASE["id"]] = {**LEASE, "expires_at": 1e12, "hard_expires_at": 1e12}
        broker._handle({"schema": remote.SCHEMA, "session": SESSION, "code_sha": SHA, **bundle}, files, broker.started)
        recorder.wait()
        received = next(event for event in events if event["event"] == "helper_bundle_received")
        self.assertEqual(broker.staging, bool(received["fields"]))
        return [event["event"] for event in events], received["fields"]

    def staged(self, hour=252):
        blob = self.storage.get(grib_stage.object_key("aifs", CYCLE, hour))
        return grib_stage.decode(blob) if blob else {}

    def pack(self, result):
        bundle, paths = remote.pack_bundle(LEASE["id"], LEAD, result)
        return bundle, {name: Path(path).read_bytes() for name, path in paths.items()}

    def test_the_stage_gets_what_the_main_runner_would_have_put_there(self):
        events, count = self.receive(*self.pack(self.draw()))
        self.assertEqual(count, 2)
        self.assertNotIn("helper_fields_refused", events)
        ours = self.staged()
        self.assertEqual({name.rpartition("|")[2] for name in ours}, {"temperature_850", "pressure_msl"})
        self.assertFalse(self.staged(240))
        grib_stage.SPOOL = None
        grib_stage.RECORDER = grib_stage.Recorder(collector.LocalStorage(str(self.root/"own")), emit=lambda event: None)
        read(252, "temperature_850", 10), read(252, "pressure_msl", 20)
        grib_stage.RECORDER.flush()
        grib_stage.RECORDER.wait()
        own = grib_stage.decode(grib_stage.RECORDER.storage.get(grib_stage.object_key("aifs", CYCLE, 252)))
        self.assertEqual(set(own), set(ours))
        for name, entry in own.items():
            np.testing.assert_array_equal(entry.values, ours[name].values)
            np.testing.assert_array_equal(entry.latitude, ours[name].latitude)
            self.assertEqual(entry.metadata, ours[name].metadata)
        reader = grib_stage.Reader(self.storage.get)
        self.assertTrue(reader.staged("aifs", CYCLE, 252))
        self.assertIsNotNone(reader.lookup(ROOT.format(252), (10, 19), CYCLE, 252, "temperature_850"))

    def test_a_field_another_lead_read_first_is_handed_over_by_its_own_lead(self):
        self.draw({**LEAD, "hour": 264})                 # reads the precipitation of 252
        self.receive(*self.pack(self.draw()))
        self.assertEqual({name.rpartition("|")[2] for name in self.staged()},
                         {"temperature_850", "pressure_msl", "precipitation"})

    def test_a_lead_that_waits_sends_what_it_has_and_later_all_of_it(self):
        first = self.draw(fail=True)
        self.assertTrue(first["error"]["pending"])
        again = self.draw()
        self.assertEqual((first["fields"]["count"], again["fields"]["count"]), (2, 2))
        self.assertTrue(Path(first["fields"]["path"]).is_file())

    def test_the_hours_a_lead_hands_over(self):
        self.assertEqual(list(grib_stage.bundle_hours("aifs", CYCLE, 0)), [0])
        self.assertEqual(list(grib_stage.bundle_hours("aifs", CYCLE, 84)), [82, 83, 84])
        self.assertEqual(list(grib_stage.bundle_hours("aifs", CYCLE, 252)), list(range(241, 253)))

    def test_a_wrong_field_is_refused_and_the_lead_is_kept(self):
        result = self.draw()
        good = grib_stage.decode(Path(result["fields"]["path"]).read_bytes())
        name, entry = next(iter(good.items()))
        def moved(**changes):
            return sources.Decoded(changes.get("values", entry.values), changes.get("latitude", entry.latitude),
                                   entry.longitude, {})
        wrong = [{name.replace("252|", "240|", 1): entry}, {name.replace("aifs-single", "ifs"): entry},
                 {name.rpartition("|")[0]+"|temperature_300": entry}, {"252|x": entry},
                 {name: moved(values=entry.values[1:])}, {name: moved(latitude=entry.latitude+20)},
                 {name: moved(latitude=entry.latitude[::-1])}]
        for entries in wrong:
            with self.assertRaises(ValueError, msg=str(list(entries))):
                grib_stage.read_bundle(grib_stage.encode(entries), "aifs", CYCLE, 252)
        self.assertEqual(set(grib_stage.read_bundle(grib_stage.encode(good), "aifs", CYCLE, 252)), {252})
        for blob in (grib_stage.encode({**good, **wrong[1]}), b"not a file"):
            path = self.root/"bad.npz"
            path.write_bytes(blob)
            events, count = self.receive(*self.pack({**result, "fields": {"path": str(path)}}))
            self.assertEqual((events[:2], count), (["helper_fields_refused", "helper_bundle_received"], 0))
            self.assertFalse(self.staged())
        bundle, files = self.pack(result)
        with self.assertRaisesRegex(ValueError, "integrity"):
            remote.import_bundle(bundle, {key: data+b"x" for key, data in files.items()}, LEASE, self.root/"main")

    def test_the_images_come_before_the_fields_when_a_transfer_is_full(self):
        result = self.draw()
        with patch.object(remote, "MAX_FILES", 0):
            bundle, files = self.pack(result)
        self.assertNotIn("fields", bundle)
        self.assertEqual(files, {})

    def test_a_full_disk_never_stops_a_lead(self):
        with patch.object(Path, "write_bytes", side_effect=OSError("no space")), patch("builtins.print"):
            result = self.draw()
        self.assertIsNone(result["error"])
        self.assertNotIn("fields", result)

    def test_only_the_helper_keeps_fields(self):
        self.assertIsNone(grib_stage.spool_from_env({}))
        self.assertIsNone(grib_stage.spool_from_env({grib_stage.SPOOL_ENV: "x", "GRIB_STAGE": "off"}))
        grib_stage.RECORDER, grib_stage.SPOOL = object(), object()
        self.assertIs(grib_stage.sink(), grib_stage.RECORDER)
        with (tempfile.TemporaryDirectory() as work, patch.dict(os.environ), patch("sys.argv", ["x", "--session", SESSION,
              "--code-sha", SHA, "--workdir", work]), patch.object(public_charts_helper, "GitHubArtifacts"),
              patch.object(public_charts_helper, "ComputeHelper") as helper):
            for name in [name for name in os.environ if name.startswith(("PUBLIC_CHARTS_DRIVE", "PUBLIC_CHARTS_R2"))]:
                del os.environ[name]
            public_charts_helper.main()
            helper.assert_called_once()
            parallel.initialize_renderer()
            self.assertEqual(grib_stage.SPOOL.root, Path(work).resolve()/"grib-spool")

    def test_a_result_that_waits_to_be_sent_keeps_its_fields(self):
        helper = public_charts_helper.ComputeHelper(Mock(), SESSION, SHA, self.root/"helper", 1)
        helper.flush = Mock()
        final = {"artifacts": [], "partial": False, "fields": {"path": "f"}, "hand_over": {"hour": 9, "path": "h"}}
        helper.consume(LEAD, final)
        helper.consume(LEAD, {"artifacts": [{}], "partial": True})
        _, waiting, _ = helper.waiting[remote.identity(LEAD)]
        self.assertEqual((waiting["fields"], waiting["hand_over"], len(waiting["artifacts"])),
                         (final["fields"], final["hand_over"], 1))


if __name__ == "__main__":
    unittest.main()
