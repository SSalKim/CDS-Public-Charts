"""The weekly guidance shows the 3-hourly AIFS and AIGFS values the charts computed (grib_stage hand-over)."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from public_charts import ai3h, grib_stage, parallel, policy, remote, sources
from public_charts.meteogram import collector, grid, sources as mg
from test_public_charts_ai3h import START, Network, Source, known

SURFACE = {"temperature_2m", "dewpoint_2m", "wind_u_10m", "wind_v_10m", "pressure_msl"}


def south_up(field):
    """Axes ascend in every field that ``sources.decode`` returns."""
    return type(field)(field.values[::-1], field.latitude[::-1], field.longitude, field.metadata)


class Guidance(Source):
    """The same model read by the guidance: every field cut to the staged box, none after ``last``."""
    last, damaged = 999, False

    def published(self, cycle, hour, wanted):
        if hour > self.last:
            raise sources.NotReady("not published yet")
        if sources.reading_whole():
            if self.damaged and not wanted <= SURFACE:
                raise ValueError("no such level")
            return super().published(cycle, hour, wanted)
        return {key: south_up(grib_stage.crop(field)) for key, field in super().published(cycle, hour, wanted).items()}


class HandOver(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.network = folder.name, Network()
        self.storage = collector.LocalStorage(self.root+"/r2")
        for patcher in (patch.object(policy, "AI_3H_CUTOVER", START), patch.object(policy, "AI_3H_LONG_CUTOVER", "9999010100"),
                        patch.dict(ai3h._failing, clear=True), patch.object(ai3h, "constants", known),
                        patch.object(ai3h, "network", lambda: self.network), patch.dict(ai3h._loaded, clear=True),
                        patch.object(grib_stage, "READER", None), patch.object(grib_stage, "RECORDER", None),
                        patch.object(mg, "wait_for_charts", lambda *a: None)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def charts(self, hours=range(0, 85, 3), model="aifs"):
        """Draws the leads as a chart run does; returns what it read."""
        grib_stage.RECORDER = grib_stage.Recorder(self.storage, emit=lambda event: None)
        provider = Source(model, self.root+"/charts")
        read = {hour: provider.fetch(START, hour, SURFACE | {"precipitation", "temperature_925", "geopotential_500"})
                if hour else provider.published(START, 0, SURFACE) for hour in hours}
        grib_stage.RECORDER.flush()
        grib_stage.RECORDER.wait()
        grib_stage.RECORDER = None
        ai3h._loaded.clear()
        return read

    def reader(self):
        grib_stage.READER = grib_stage.Reader(self.storage.get, retry_seconds=0)

    def source(self, last=999, damaged=False):
        source = mg.MeteogramSource("aifs", SimpleNamespace(root=self.root, context={}))
        source.provider = Guidance("aifs", self.root+"/guidance", interpolate=False)
        source.provider.last, source.provider.damaged = last, damaged
        def static(cycle):
            lat, lon, boxed = mg._box(source.provider.published(cycle, 0, {"pressure_msl"}))
            return lat, lon, np.zeros_like(boxed["pressure_msl"]), np.ones_like(boxed["pressure_msl"]), "test"
        source.static = static
        source.with_upper = lambda cycle, lead, latitude, longitude, result: result
        return source

    def collect(self, hours_after, last=999, damaged=False):
        now = datetime.strptime(START, "%Y%m%d%H").replace(tzinfo=timezone.utc)+timedelta(hours=hours_after)
        events = []
        job = collector.Collector(self.storage, source_factory=lambda model: self.source(last, damaged), now=now, emit=events.append)
        job.stations = []
        index = {"format": 1, "models": {}}
        for _ in range(2):
            job.cycle(index, "aifs", START)
        entry = index["models"]["aifs"]["cycles"].get(START)
        return entry and grid.GridSeries.decode(self.storage.get(entry["grid"])), entry, events

    def test_the_guidance_reads_the_values_of_the_charts_and_runs_no_network(self):
        charts = self.charts()
        runs = self.network.runs
        self.reader()
        provider = Guidance("aifs", self.root+"/guidance")
        for hour in (3, 6, 45, 81, 84):
            ours = provider.fetch(START, hour, SURFACE | {"precipitation", "temperature_925", "geopotential_500"})
            for key, field in ours.items():
                np.testing.assert_allclose(field.values, south_up(grib_stage.crop(charts[hour][key])).values, rtol=1e-6, err_msg=f"{key} {hour}")
        self.assertEqual(self.network.runs, runs)

    def test_the_helper_sends_its_interpolation_and_the_coordinator_stages_it(self):
        lead = {"model": "aigfs", "cycle": START, "hour": 9}
        lease = {"id": "a"*32, "target": lead}
        def renderer(model, cycle, hour, raw, existing, emit, **kwargs):
            Source(model, raw/"grib-cache").fetch(cycle, hour, SURFACE | {"precipitation"})
            return {"complete": True}
        staged = parallel.stage_lead(lead, Path(self.root)/"helper", set(), renderer=renderer)
        self.assertIsNone(staged["error"])
        self.assertEqual(staged["hand_over"]["hour"], 9)
        bundle, paths = remote.pack_bundle(lease["id"], lead, staged)
        files = {name: Path(path).read_bytes() for name, path in paths.items()}
        recorder = grib_stage.Recorder(self.storage, emit=lambda event: None)
        broker = remote.RemoteCoordinator(None, "123-1", "c"*40, Mock(known=lambda target: set()), Path(self.root)/"main",
                                          lambda *a: None, stage=recorder, emit=lambda event: None)
        broker.leases[lease["id"]] = {**lease, "expires_at": 1e12, "hard_expires_at": 1e12}
        broker._handle({"schema": remote.SCHEMA, "session": "123-1", "code_sha": "c"*40, **bundle}, files, broker.started)
        recorder.wait()
        self.reader()
        ours = Guidance("aigfs", self.root+"/guidance").fetch(START, 9, SURFACE)
        self.assertEqual(self.network.runs, 1)
        ai3h._loaded.pop("result", None)
        reader, grib_stage.READER = grib_stage.READER, None
        charts = Source("aigfs", self.root+"/charts").fetch(START, 9, SURFACE)
        for key, field in ours.items():
            np.testing.assert_allclose(field.values, south_up(grib_stage.crop(charts[key])).values, rtol=1e-6)

        damaged = grib_stage.decode(next(iter(files.values())))
        for change in (lambda e: e.pop(ai3h.stage_id("share")), lambda e: e.update(other=e[ai3h.stage_id("share")]),
                       lambda e: e[ai3h.stage_id("share")].values.fill(np.nan)):
            entries = dict(damaged)
            change(entries)
            with self.assertRaises(ValueError):
                ai3h.read_hand_over(grib_stage.encode(entries), "aigfs", START, 9, 9)
        with self.assertRaises(ValueError):
            ai3h.read_hand_over(next(iter(files.values())), "aigfs", START, 9, 15)
        with self.assertRaisesRegex(ValueError, "integrity"):
            remote.import_bundle(bundle, {name: data+b"x" for name, data in files.items()}, lease, Path(self.root)/"main")

    def test_a_field_that_was_not_handed_over_is_refused(self):
        self.charts([3])
        self.reader()
        blob = self.storage.get(grib_stage.object_key("aifs", START, 3))
        entries = {k: v for k, v in grib_stage.decode(blob).items() if not k.endswith("/2t")}
        self.storage.put(grib_stage.object_key("aifs", START, 3), grib_stage.encode(entries), cache_control="", content_type="")
        with self.assertRaisesRegex(ValueError, "does not cover"):
            Guidance("aifs", self.root+"/guidance").fetch(START, 3, {"temperature_2m"})

    def test_leads_are_3_hourly_only_with_the_hand_over_and_from_the_cutover(self):
        self.assertEqual(mg.leads("aifs", START)[:3], [0, 6, 12])
        self.reader()
        for model in ai3h.MODELS:
            plan = mg.leads(model, START)
            self.assertEqual((plan[:3], plan[27:31], plan[-1]), ([0, 3, 6], [81, 84, 90, 96], 360))
            self.assertEqual(mg.leads(model, "2026123118")[:3], [0, 6, 12])

    def test_a_cycle_is_filled_3_hourly_and_its_rain_adds_up(self):
        self.charts()
        self.reader()
        series, _, _ = self.collect(6)
        self.assertEqual(series.leads, mg.leads("aifs", START))
        self.assertEqual(series.filled(), series.leads)
        rain = series.data[grid.FIELD_NAMES.index("precip"), :, 5, 5]
        plain = self.source()
        plain.follow(range(0, 361, 6))
        for end in (6, 48, 84):
            k = series.leads.index(end)
            whole = plain.lead(START, end)["precip"][5, 5]
            self.assertAlmostEqual(rain[k]+rain[k-1], whole, delta=.02)

    def test_a_late_source_waits_and_a_lost_interpolation_goes_back_to_6_hourly(self):
        self.charts(range(0, 25, 3))     # the charts stopped after +24 h
        self.reader()
        series, _, _ = self.collect(6)
        self.assertEqual((len(series.leads), max(series.filled())), (75, 24), "waiting")
        series, _, _ = self.collect(12, last=24)
        self.assertEqual((len(series.leads), max(series.filled())), (75, 24), "the source itself is late")
        series, _, events = self.collect(12)
        self.assertEqual(series.leads, list(range(0, 361, 6)))
        self.assertEqual(series.filled(), series.leads)
        self.assertIn("meteogram_six_hourly", {event["event"] for event in events})
        plain = self.source()
        plain.follow(range(0, 361, 6))
        for lead in (6, 24, 30, 90):
            np.testing.assert_allclose(series.data[grid.FIELD_NAMES.index("precip"), series.leads.index(lead)],
                                       plain.lead(START, lead)["precip"], atol=.02)

    def test_after_84_h_the_guidance_runs_the_network_itself_to_240_h(self):
        self.charts()
        self.reader()
        before = self.network.runs
        with patch.object(policy, "AI_3H_LONG_CUTOVER", START):
            plan = mg.leads("aifs", START)
            self.assertEqual(plan, [*range(0, 240, 3), *range(240, 361, 6)])
            self.assertEqual(mg.leads("aigfs", START), plan)
            waiting, _, _ = self.collect(12, last=132)
            series, _, _ = self.collect(6)
        self.assertEqual(series.leads, plan)
        self.assertEqual(series.filled(), plan)
        self.assertEqual(self.network.runs-before, 26, "one run a window; those of the charts are taken over")
        self.assertEqual(max(waiting.filled()), 126, "a window waits for the hour after it")
        rain, t2m = (series.data[grid.FIELD_NAMES.index(name), :, 5, 5] for name in ("precip", "t2m"))
        plain = self.source()
        plain.follow(range(0, 361, 6))
        for end in (84, 90, 168, 240):
            k = plan.index(end)
            self.assertAlmostEqual(rain[k]+rain[k-1], plain.lead(START, end)["precip"][5, 5], delta=.02)
            self.assertAlmostEqual(t2m[k-1], (t2m[k-2]+t2m[k])/2+.5, delta=.02)
        k = plan.index(246)
        self.assertAlmostEqual(rain[k], plain.lead(START, 246)["precip"][5, 5], delta=.02)
        self.assertAlmostEqual(t2m[k]-t2m[k-1], 6, delta=.02)
        self.assertFalse(sources.reading_whole())

    def test_a_window_whose_last_hour_is_late_reads_nothing_else(self):
        self.reader()
        with patch.object(policy, "AI_3H_LONG_CUTOVER", START):
            source = self.source(last=90)
            source.follow(mg.leads("aifs", START))
            with self.assertRaises(sources.NotReady):
                source.lead(START, 87)
        self.assertEqual((source.provider.asked, self.network.runs), ([], 0))

    def test_its_own_failure_costs_only_the_hours_after_84(self):
        self.charts()
        self.reader()
        with patch.object(policy, "AI_3H_LONG_CUTOVER", START):
            series, _, _ = self.collect(12, damaged=True)
            self.assertEqual((len(series.leads), max(series.filled())), (101, 84), "tries for a while")
            with patch.object(ai3h, "GIVE_UP_SECONDS", 0):
                series, _, _ = self.collect(6, damaged=True)
                self.assertEqual(max(series.filled()), 84, "not before the usual wait is over")
                series, _, events = self.collect(12, damaged=True)
        self.assertEqual(series.leads, [*range(0, 84, 3), *range(84, 361, 6)])
        self.assertEqual(series.filled(), series.leads)
        self.assertEqual([event["after"] for event in events if event["event"] == "meteogram_six_hourly"], [84])


class WholeFields(unittest.TestCase):
    def test_the_guidance_reads_whole_fields_only_for_its_own_window(self):
        whole = sources.Decoded(np.zeros((721, 1440), np.float32), np.arange(721)*.25-90, np.arange(1440)*.25, {})
        staged = grib_stage.crop(whole)
        reader = SimpleNamespace(lookup=lambda *a, **k: staged)
        client = SimpleNamespace(get=lambda url, span: b"")
        read = lambda: sources.decode_message(client, "u", (0, 1), START, 90, "temperature_2m").values.shape
        with patch.object(grib_stage, "READER", reader), patch.object(sources, "decode", lambda *a: whole):
            self.assertEqual(read(), staged.values.shape)
            with sources.whole_fields():
                self.assertEqual(read(), (721, 1440))
            self.assertEqual(read(), staged.values.shape)


if __name__ == "__main__":
    unittest.main()
