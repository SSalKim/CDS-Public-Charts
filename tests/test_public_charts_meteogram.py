import contextlib
import io
import json
import os
import struct
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

import numpy as np

from public_charts import apihub_aux, r2
from public_charts import sources as base
from public_charts.meteogram import analysis, collector, dem, ecmwf_kma, grid, kim, kim_api, kim_probe, kma_probe, stations
from public_charts.meteogram import sources as mg


def axes():
    # 0.25 deg box grid with the outer row/column around the meteogram box.
    return np.arange(32.75, 39.01, 0.25), np.arange(124.25, 132.26, 0.25)


class GridFileTest(unittest.TestCase):
    def make(self):
        lat, lon = axes()
        terrain = np.add.outer(lat * 10, lon)
        land = np.zeros_like(terrain)
        land[:, 10:] = 1
        series = grid.GridSeries("gfs", "2026121300", lat, lon, [0, 3, 6], terrain, land, meta={"attribution": "x"})
        values = {name: np.full(terrain.shape, float(k)) for k, name in enumerate(grid.REQUIRED_NAMES)}
        values["t2m"] = np.add.outer(lat, lon * 0.01)
        series.set_lead(0, values)
        series.set_lead(3, {**values, "precip": np.full(terrain.shape, 1.23), "tmax": np.full(terrain.shape, 7.5),
                            "tmin": np.full(terrain.shape, -2.25), "extreme_start": 0})
        return series

    def test_round_trip_keeps_values_missing_leads_and_meta(self):
        series = self.make()
        decoded = grid.GridSeries.decode(series.encode())
        self.assertEqual(decoded.filled(), [0, 3])
        np.testing.assert_allclose(decoded.data[:, :2], series.data[:, :2], atol=0.051)
        self.assertTrue(np.isnan(decoded.data[:, 2]).all())
        # tmax/tmin are optional: lead 0 has none and is still filled; lead 3 keeps its window.
        self.assertEqual(decoded.extreme_start, [None, 0, None])
        self.assertTrue(np.isnan(decoded.data[grid.FIELD_NAMES.index("tmax"), 0]).all())
        self.assertAlmostEqual(float(decoded.data[grid.FIELD_NAMES.index("tmin"), 1, 0, 0]), -2.25)
        self.assertEqual(decoded.meta["attribution"], "x")
        np.testing.assert_array_equal(decoded.land, (series.land >= .5).astype(float))

    def test_extremes_need_a_window_and_legacy_files_still_decode(self):
        series = self.make()
        values = {name: np.zeros(series.terrain.shape) for name in grid.REQUIRED_NAMES}
        with self.assertRaises(ValueError):
            series.set_lead(6, {**values, "tmax": values["t2m"], "tmin": values["t2m"]})
        with self.assertRaises(ValueError):
            series.set_lead(6, {**values, "tmax": values["t2m"], "tmin": values["t2m"], "extreme_start": 6})
        # A file written before tmax/tmin existed: six fields, no extreme_start.
        legacy = grid.GridSeries.decode(series.encode())
        header = legacy.header()
        header.update(fields=list(grid.FIELDS[:6]), point_bytes=6 * 3 * 2)
        header.pop("extreme_start")
        body = np.ascontiguousarray(np.stack([grid.quantize(legacy.data[f], grid.FIELDS[f]["scale"]) for f in range(6)])
                                    .transpose(2, 3, 0, 1)).astype("<i2").tobytes()
        text = json.dumps(header).encode()
        start = 12 + len(text)
        blob = grid.MAGIC + struct.pack("<I", len(text)) + text + b"\0" * ((start + 7) // 8 * 8 - start) + body
        old = grid.GridSeries.decode(blob)
        self.assertEqual(old.filled(), [0, 3])
        self.assertEqual(old.extreme_start, [None, None, None])
        self.assertTrue(np.isnan(old.data[grid.FIELD_NAMES.index("tmax")]).all())
        np.testing.assert_allclose(old.data[:6], legacy.data[:6], atol=0.051)
        self.assertEqual(old.meta["attribution"], "x")

    def test_one_point_record_is_contiguous_like_the_browser_reads_it(self):
        series = self.make()
        blob = series.encode()
        length = struct.unpack("<I", blob[8:12])[0]
        header = json.loads(blob[12:12 + length])
        offset = (12 + length + 7) // 8 * 8
        j, i = 5, 7
        start = offset + (j * len(header["lon"]) + i) * header["point_bytes"]
        # Only the required fields and the optional ones with data are stored (tmax/tmin here).
        self.assertEqual([field["name"] for field in header["fields"]], [*grid.REQUIRED_NAMES, "tmax", "tmin"])
        record = np.frombuffer(blob[start:start + header["point_bytes"]], "<i2").reshape(len(header["fields"]), 3)
        self.assertAlmostEqual(record[0, 0] * 0.01, series.data[0, 0, j, i], places=2)
        self.assertEqual(record[5, 1], 123)
        self.assertEqual(record[0, 2], grid.MISSING)
        self.assertEqual(len(blob), offset + len(header["lat"]) * len(header["lon"]) * header["point_bytes"])

    def test_pressure_level_fields_are_stored_by_name_only_when_present(self):
        series = self.make()
        shape = series.terrain.shape
        upper = {name: np.full(shape, 1.5) for name in grid.UPPER_FIELD_NAMES}
        upper["z500"] = np.full(shape, 5640.0)
        values = {name: np.zeros(shape) for name in grid.REQUIRED_NAMES}
        series.set_lead(6, {**values, **upper})
        blob = series.encode()
        names = [field["name"] for field in json.loads(blob[12:12 + struct.unpack("<I", blob[8:12])[0]])["fields"]]
        self.assertEqual(names, list(grid.FIELD_NAMES))
        decoded = grid.GridSeries.decode(blob)
        self.assertEqual(decoded.filled(), [0, 3, 6])
        self.assertAlmostEqual(float(decoded.data[grid.FIELD_NAMES.index("z500"), 2, 0, 0]), 5640.0)
        self.assertAlmostEqual(float(decoded.data[grid.FIELD_NAMES.index("t925"), 2, 0, 0]), 1.5)
        self.assertTrue(np.isnan(decoded.data[grid.FIELD_NAMES.index("t850"), :2]).all())
        # A file holding the upper fields but no tmax/tmin still maps every field by name.
        plain = grid.GridSeries("aifs", "2026121300", series.latitude, series.longitude, [6], series.terrain, series.land)
        plain.set_lead(6, {**values, **upper})
        again = grid.GridSeries.decode(plain.encode())
        self.assertAlmostEqual(float(again.data[grid.FIELD_NAMES.index("z500"), 0, 0, 0]), 5640.0)
        self.assertTrue(np.isnan(again.data[grid.FIELD_NAMES.index("tmax")]).all())
        pack = collector.station_pack(plain, [{"id": "1", "lat": 35.0, "lon": 127.0, "elevation_m": 100}], 50)
        self.assertEqual([field["name"] for field in pack["fields"]], [*grid.REQUIRED_NAMES, *grid.UPPER_FIELD_NAMES])
        self.assertEqual(pack["stations"]["1"]["z500"], [5640.0])
        self.assertNotIn("tmax", pack["stations"]["1"])

    def test_box_slices_keep_one_point_outside_each_edge(self):
        lat, lon = axes()
        ys, xs = grid.box_slices(lat, lon)
        self.assertLessEqual(lat[ys][0], grid.BOX["south"])
        self.assertGreaterEqual(lat[ys][-1], grid.BOX["north"])
        self.assertLessEqual(lon[xs][0], grid.BOX["west"])
        self.assertGreaterEqual(lon[xs][-1], grid.BOX["east"])
        self.assertGreater(lat[ys][1], grid.BOX["south"])
        with self.assertRaises(ValueError):
            grid.box_slices(np.arange(34, 39, .25), lon)


class AttributionTest(unittest.TestCase):
    def test_ukmo_charts_and_meteogram_name_the_licence(self):
        note = "Data sourced from UK Met Office (CC BY-SA 4.0)"
        self.assertEqual(base.MODELS["ukmo"]["attribution"], note)
        self.assertEqual(collector.ATTRIBUTION["ukmo"], note)


class SelectPointTest(unittest.TestCase):
    lat = np.array([37.0, 37.25])
    lon = np.array([127.0, 127.25])

    def pick(self, terrain, land, elevation, point=(37.05, 127.05), **kwargs):
        return grid.select_point(self.lat, self.lon, np.array(terrain, float), np.array(land, float),
                                 point[0], point[1], elevation, **kwargs)

    def test_smallest_elevation_difference_beyond_the_tolerance_wins_even_if_far(self):
        j, i, info = self.pick([[600, 300], [300, 100]], [[1, 1], [1, 1]], 100)
        self.assertEqual((j, i), (1, 1))
        self.assertEqual(info["rule"], "land_min_elevation_diff")

    def test_differences_within_tolerance_tie_and_nearest_wins(self):
        j, i, _ = self.pick([[140, 300], [300, 100]], [[1, 1], [1, 1]], 100)
        self.assertEqual((j, i), (0, 0))
        j, i, _ = self.pick([[140, 300], [300, 100]], [[1, 1], [1, 1]], 100, tie_m=10)
        self.assertEqual((j, i), (1, 1))

    def test_sea_points_are_not_candidates_while_land_exists(self):
        j, i, _ = self.pick([[100, 300], [300, 400]], [[0, 1], [0, 1]], 100)
        self.assertEqual((j, i), (0, 1))

    def test_all_sea_takes_the_nearest(self):
        j, i, info = self.pick([[0, 0], [0, 0]], [[0, 0], [0, 0]], 200, point=(37.2, 127.2))
        self.assertEqual((j, i), (1, 1))
        self.assertEqual(info["rule"], "all_sea_nearest")
        self.assertFalse(info["land"])

    def test_point_on_the_last_row_still_has_four_candidates(self):
        j, i, _ = self.pick([[0, 0], [5, 0]], [[1, 1], [1, 1]], 5, point=(37.25, 127.0))
        self.assertEqual((j, i), (1, 0))
        with self.assertRaises(ValueError):
            self.pick([[0, 0], [0, 0]], [[1, 1], [1, 1]], 0, point=(38.0, 127.0))


class PlanTest(unittest.TestCase):
    def test_lead_plans(self):
        self.assertEqual(mg.leads("ecmwf", "2026121300")[-3:], [348, 354, 360])
        self.assertEqual(mg.leads("ecmwf", "2026121306")[-1], 144)
        self.assertEqual(mg.leads("ecmwf", "2026121300")[88:94], [88, 89, 90, 93, 96, 99])
        self.assertEqual(mg.leads("ecmwf", "2026121300")[108:111], [144, 150, 156])
        self.assertEqual(len(mg.leads("gfs", "2026121300")), 201)
        self.assertEqual(mg.leads("aifs", "2026121300")[:3], [0, 6, 12])
        self.assertEqual(mg.leads("cmc", "2026121312")[-1], 240)
        self.assertEqual(mg.previous_lead("ecmwf", "2026121300", 150), 144)
        self.assertEqual((len(mg.leads("icon", "2026121300")), mg.leads("icon", "2026121306")[-1]), (113, 120))
        self.assertEqual((len(mg.leads("ukmo", "2026121312")), mg.leads("ukmo", "2026121318")[-1]), (89, 69))
        self.assertEqual(mg.leads("ukmo", "2026121300")[53:57], [53, 54, 57, 60])
        self.assertEqual(mg.leads("ukmo", "2026121300")[84:87], [144, 150, 156])
        self.assertEqual(mg.leads("aigfs", "2026121300")[-1], 360)
        self.assertIsNone(mg.previous_lead("gfs", "2026121300", 0))

    def test_candidate_cycles_respect_delay_lookback_and_cycle_hours(self):
        now = datetime(2026, 12, 13, 7, 0, tzinfo=timezone.utc)
        self.assertEqual(collector.candidate_cycles("gfs", now),
                         ["2026121300", "2026121218", "2026121212", "2026121206"])
        self.assertEqual(collector.candidate_cycles("cmc", now), ["2026121300", "2026121212"])
        self.assertEqual(collector.candidate_cycles("ecmwf", now)[0], "2026121300")

    def test_dewpoint_and_bilinear(self):
        self.assertAlmostEqual(float(mg.dewpoint_from_specific_humidity(0.01, 101325)) - 273.15, 14.2, delta=0.2)
        field = base.Decoded(np.add.outer(np.arange(3.0), np.arange(4.0) * 10), np.arange(3.0), np.arange(4.0), {})
        np.testing.assert_allclose(mg.bilinear(field, np.array([0.5, 1.5]), np.array([0.25, 2.5])),
                                   [[3.0, 25.5], [4.0, 26.5]])

    def test_ukmo_rain_windows_tile_the_previous_lead_interval(self):
        from public_charts.ukmo import native_interval
        for cycle in ("2026121300", "2026121306"):
            plan = mg.leads("ukmo", cycle)
            for previous, lead in zip(plan, plan[1:]):
                windows = [(hour - native_interval(hour), hour) for hour in mg.ukmo_rain_hours(lead, previous)]
                self.assertEqual(windows[0][0], previous, lead)
                self.assertEqual(windows[-1][1], lead)
                self.assertTrue(all(a[1] == b[0] for a, b in zip(windows, windows[1:])))

    def test_dewpoint_from_relative_humidity(self):
        self.assertAlmostEqual(float(mg.dewpoint_from_relative_humidity(293.15, 100)), 293.15, places=6)
        self.assertAlmostEqual(float(mg.dewpoint_from_relative_humidity(293.15, 50)) - 273.15, 9.3, delta=0.1)

    def test_variants_and_grid_notes(self):
        self.assertEqual((mg.base_variant("ecmwf", "2026121306"), mg.upgrade_variant("ecmwf", "2026121306")), ("0p1", None))
        self.assertEqual((mg.base_variant("ecmwf", "2026121312"), mg.upgrade_variant("ecmwf", "2026121312")), ("kma0p1", None))
        self.assertIsNone(mg.upgrade_variant("gfs", "2026121306"))
        self.assertIn("APIHUB", mg.grid_note("ecmwf", "kma0p1"))
        self.assertIsNone(mg.base_variant("gfs"))
        self.assertIn("0.1 deg", mg.grid_note("ecmwf", "0p1"))
        self.assertIn("0.25 deg", mg.grid_note("ecmwf", "0p25"))
        with self.assertRaises(ValueError):
            mg.MeteogramSource("gfs", None, "0p1")

    def test_ecmwf_cycles_left_to_the_open_data_have_its_leads(self):
        for cycle in mg.policy.ECMWF_OPEN_CYCLES:
            self.assertEqual(cycle[8:], "12")
            plan = mg.leads("ecmwf", cycle)
            self.assertEqual((mg.base_variant("ecmwf", cycle), len(plan), plan[48:51], plan[-1]), ("0p1", 85, [144, 150, 156], 360))
        self.assertEqual((mg.base_variant("ecmwf", "2026122700"), len(mg.leads("ecmwf", "2026122700"))), ("kma0p1", 145))
        self.assertEqual(mg.base_variant("ecmwf", "2026122812"), "kma0p1")

    def test_physical_units(self):
        boxed = {"temperature_2m": np.array([273.15]), "dewpoint_2m": np.array([263.15]),
                 "wind_u_10m": np.array([1.0]), "wind_v_10m": np.array([-2.0]),
                 "pressure_msl": np.array([101300.0]), "precipitation": np.array([-0.01])}
        result = mg.physical(boxed)
        self.assertEqual(list(result), list(grid.REQUIRED_NAMES))
        self.assertAlmostEqual(result["t2m"][0], 0.0)
        self.assertAlmostEqual(result["td2m"][0], -10.0)
        self.assertAlmostEqual(result["mslp"][0], 1013.0)
        self.assertEqual(result["precip"][0], 0.0)
        both = {**boxed, "temperature_max_2m": np.array([280.15]), "temperature_min_2m": np.array([270.15])}
        with self.assertRaises(ValueError):
            mg.physical(both)
        result = mg.physical(both, 21)
        self.assertEqual((result["tmax"][0], result["tmin"][0], result["extreme_start"]), (7.0, -3.0, 21))

    def test_upper_fields_onto_the_box_grid(self):
        lat, lon = np.arange(30.0, 41.0, 1.0), np.arange(120.0, 136.0, 1.0)
        plane = np.add.outer(lat, lon)
        fields = {key: base.Decoded(plane + 273.15 if key.startswith("temperature") else plane, lat, lon, {})
                  for key in mg.UPPER_KEYS}
        fields["geopotential_500"] = base.Decoded(np.full(plane.shape, 5600.0 * base.GRAVITY), lat, lon, {})
        target_lat, target_lon = np.array([33.5, 35.25]), np.array([125.5, 127.0])
        result = mg.upper_onto(fields, target_lat, target_lon)
        self.assertEqual(set(result), set(grid.UPPER_FIELD_NAMES))
        np.testing.assert_allclose(result["t850"], np.add.outer(target_lat, target_lon))
        np.testing.assert_allclose(result["u925"], np.add.outer(target_lat, target_lon))
        np.testing.assert_allclose(result["z500"], 5600.0)
        with self.assertRaises(ValueError):
            mg.upper_onto(fields, np.array([29.0, 31.0]), target_lon)
        with mock_env(METEOGRAM_UPPER_MODELS="gfs, cmc,kim"):
            self.assertEqual(mg.upper_models(), ("gfs", "cmc", "kim"))
        for empty in (None, ""):
            with mock_env(METEOGRAM_UPPER_MODELS=empty):
                self.assertEqual(mg.upper_models(), mg.DEFAULT_UPPER_MODELS)
        with mock_env(METEOGRAM_UPPER_MODELS="none"):
            self.assertEqual(mg.upper_models(), ())

    def test_missing_pressure_levels_never_block_the_surface(self):
        source = mg.MeteogramSource.__new__(mg.MeteogramSource)
        source.model = "gfs"
        lat, lon = np.array([34.0, 35.0]), np.array([126.0, 127.0])
        good = {key: base.Decoded(np.full((2, 2), 280.0), lat, lon, {}) for key in mg.UPPER_KEYS}
        for outcome, expected in ((good, True), (base.NotReady("later"), False), (ValueError("odd"), False)):
            def upper(cycle, lead, outcome=outcome):
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
            source.upper_fields = upper
            with contextlib.redirect_stdout(io.StringIO()):
                result = source.with_upper("2026121300", 6, lat, lon, {"t2m": np.zeros((2, 2))})
            self.assertEqual("t850" in result, expected)
        source.upper_fields = lambda cycle, lead: (_ for _ in ()).throw(base.SourceDeferred("busy"))
        with self.assertRaises(base.SourceDeferred):
            source.with_upper("2026121300", 6, lat, lon, {})
        # The collector reads ``source.upper`` as the verification dict: the method must not shadow it.
        self.assertFalse(hasattr(mg.MeteogramSource, "upper"))
        source.model = "ukmo"
        with mock_env(METEOGRAM_UPPER_MODELS="gfs"):  # not collected: never asked
            self.assertEqual(source.with_upper("2026121300", 6, lat, lon, {}), {})

    def test_upper_steps_and_verification_leads(self):
        self.assertTrue(mg.upper_wanted("gfs", 7))
        # Every lead of every model (12-21, user: finest interval to the last lead).
        for model, lead in (("kim", 9), ("kim", 10), ("icon", 1), ("cmc", 9), ("ukmo", 7)):
            self.assertTrue(mg.upper_wanted(model, lead), (model, lead))
        self.assertTrue(mg.verify_lead("kim", "2026122100", 24))
        self.assertFalse(mg.verify_lead("kim", "2026122106", 24))
        self.assertFalse(mg.verify_lead("kim", "2026122100", 252))
        self.assertFalse(mg.verify_lead("icon", "2026122112", 192))
        self.assertFalse(mg.verify_lead("gfs", "2026122100", 0))
        # Every verification lead is also a pressure-level lead of the meteogram.
        from public_charts.verify import upper as verify_upper
        for model in mg.DEFAULT_UPPER_MODELS:
            self.assertTrue(all(mg.upper_wanted(model, lead) for lead in verify_upper.leads(model)), model)

    def test_extreme_window_choice(self):
        # ECMWF at +66 h: 3 h (63-66) and 6 h (60-66); the window from the previous lead wins, else the shortest.
        found = {"max": [(60, "mx6"), (63, "mx3")], "min": [(60, "mn6"), (63, "mn3")]}
        self.assertEqual(mg.extreme_pair(found, 65), (63, "mx3", "mn3"))
        self.assertEqual(mg.extreme_pair(found, 60), (60, "mx6", "mn6"))
        # GFS buckets: only one window, longer than the interval.
        self.assertEqual(mg.extreme_pair({"max": [(18, "a")], "min": [(18, "b")]}, 19), (18, "a", "b"))
        # A max without the same-window min is skipped.
        self.assertEqual(mg.extreme_pair({"max": [(63, "a"), (60, "c")], "min": [(60, "d")]}, 65), (60, "c", "d"))
        self.assertIsNone(mg.extreme_pair({"max": [(63, "a")]}, 65))
        self.assertIsNone(mg.extreme_pair({}, 65))

    def test_ukmo_extremes_tile_the_interval(self):
        source = mg.MeteogramSource("ukmo", None)
        asked = []

        def field(cycle, hour, token, unit, *, duration=None):
            asked.append((hour, token))
            value = 280.0 + hour if token.startswith("temperature_at_screen_level_max") else 270.0 - hour
            return base.Decoded(np.full((2, 2), value), np.array([33.0, 34.0]), np.array([126.0, 127.0]), {})
        source.ukmo_field = field
        high, low = source.ukmo_extremes("2026121700", 57, 54)
        self.assertEqual(asked, [(57, "temperature_at_screen_level_max-PT03H"), (57, "temperature_at_screen_level_min-PT03H")])
        np.testing.assert_allclose((high.values[0, 0], low.values[0, 0]), (337.0, 213.0))
        asked.clear()
        high, low = source.ukmo_extremes("2026121700", 6, 5)
        self.assertEqual(asked[0], (6, "temperature_at_screen_level_max-PT01H"))

    def test_optional_extremes(self):
        def absent():
            raise base.NotReady("none")

        def transient():
            raise base.SourceDeferred("timeout")

        def odd():
            raise ValueError("2 m max/min window 0-6 h is not 3-6 h")
        self.assertIsNone(mg.optional(absent))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(mg.optional(odd, "cmc", "2026121300", 6))
        self.assertIn("meteogram_extremes_skipped", out.getvalue())
        with self.assertRaises(base.SourceDeferred):
            mg.optional(transient)
        decoded = [base.Decoded(np.zeros(1), np.zeros(1), np.zeros(1), {"startStep": 3, "endStep": 6})] * 2
        self.assertEqual(mg.window_of(decoded, 6), 3)
        with self.assertRaises(ValueError):
            mg.window_of(decoded, 9)


class FakeSource:
    def __init__(self, model, ready_until, fail=None, variant=None, absent=False):
        self.model, self.ready_until, self.fail = model, ready_until, fail or set()
        self.variant, self.absent = variant, absent
        self.cleaned = 0

    def static(self, cycle):
        if self.absent:
            raise base.NotReady("variant not published yet")
        lat, lon = axes()
        terrain = np.full((len(lat), len(lon)), 100.0)
        return lat, lon, terrain, np.ones_like(terrain), "fake"

    def lead(self, cycle, lead):
        if lead in self.fail:
            raise RuntimeError("decode failed")
        if lead > self.ready_until:
            raise base.NotReady("not yet")
        lat, lon = axes()
        value = float(lead) + (0.5 if self.variant == "0p1" else 0.0)
        fields = {name: np.full((len(lat), len(lon)), value) for name in grid.REQUIRED_NAMES}
        if lead and lead % 3 == 0:
            fields.update(tmax=fields["t2m"] + 1, tmin=fields["t2m"] - 1, extreme_start=lead - 3)
        return fields

    def cleanup(self):
        self.cleaned += 1


class CollectorTest(unittest.TestCase):
    now = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.storage = collector.LocalStorage(self.temp.name)
        collector.put_json(self.storage, collector.STATIONS_KEY, {"stations": [
            {"id": "47108", "lat": 37.57, "lon": 126.97, "elevation_m": 86.0},
            {"id": "99999", "lat": 40.0, "lon": 126.0, "elevation_m": 0.0}]}, collector.FRESH)
        self.events = []

    def tearDown(self):
        self.temp.cleanup()

    def run_once(self, ready_until, fail=None, now=None, **kwargs):
        sources = []

        def factory(model):
            sources.append(FakeSource(model, ready_until, fail))
            return sources[-1]
        job = collector.Collector(self.storage, source_factory=factory, now=now or self.now,
                                  emit=self.events.append, **kwargs)
        return job.run(["gfs"]), job, sources

    def test_a_missed_cycle_is_collected_alone_and_older_than_the_lookback(self):
        self.run_once(9)
        before = collector.load_json(self.storage, collector.INDEX_KEY)["models"]["gfs"]["cycles"]
        index, _, sources = self.run_once(360, only_cycle="2026121000")
        cycles = index["models"]["gfs"]["cycles"]
        self.assertEqual(set(cycles) - set(before), {"2026121000"})
        self.assertTrue(cycles["2026121000"]["complete"])
        self.assertEqual((len(sources), {name: cycles[name] for name in before}), (1, before))

    def test_only_a_run_that_exists_and_is_kept_can_be_named(self):
        import public_charts_meteogram as command
        command.check_missed_cycle("2026121200", ["gfs", "cmc"], 14, self.now)
        for cycle, models in (("2026121206", ["cmc"]), ("2026121203", ["gfs"]), ("2026121312", ["gfs"]), ("2026112900", ["gfs"]),
                              ("20261212", ["gfs"]), ("20261212 0", ["gfs"]), ("latest", ["gfs"])):
            with self.assertRaises(SystemExit, msg=cycle):
                command.check_missed_cycle(cycle, models, 14, self.now)

    def test_incremental_runs_replace_revisions_and_finish_the_cycle(self):
        index, job, sources = self.run_once(9)
        entry = index["models"]["gfs"]["cycles"]["2026121300"]
        self.assertEqual((entry["filled"], entry["last_lead"], entry["complete"]), (10, 9, False))
        self.assertTrue(all(source.cleaned for source in sources))
        first = entry["grid"]
        pack = collector.load_json(self.storage, entry["stations"])
        self.assertEqual(list(pack["stations"]), ["47108"])
        self.assertEqual(pack["stations"]["47108"]["t2m"][8:11], [8.0, 9.0, None])
        self.assertEqual(pack["stations"]["47108"]["tmax"][:4], [None, None, None, 4.0])
        self.assertEqual(pack["extreme_start"][:7], [None, None, None, 0, None, None, 3])
        self.assertEqual(pack["stations"]["47108"]["grid"]["rule"], "land_min_elevation_diff")

        index, _, _ = self.run_once(360)
        entry = index["models"]["gfs"]["cycles"]["2026121300"]
        self.assertTrue(entry["complete"])
        self.assertIsNone(self.storage.get(first))
        self.assertIsNotNone(self.storage.get(entry["grid"]))
        series = grid.GridSeries.decode(self.storage.get(entry["grid"]))
        self.assertEqual(series.filled(), mg.leads("gfs", "2026121300"))

        writes = self.storage.writes
        self.run_once(360)
        # Complete cycles are skipped; only the index (and the still-open older cycle, none here) is written.
        self.assertEqual(self.storage.writes, writes)  # nothing new: not even the index

    def test_leads_filled_before_their_upper_file_are_completed_later(self):
        # 12-21: GFS sflux came before pgrb2, so some leads kept no upper-air values for good.
        late = {3, 6}

        class UpperFake(FakeSource):
            upper_ready = False

            def upper_values(self, lead):
                lat, lon = axes()
                return {name: np.full((len(lat), len(lon)), float(lead)) for name in grid.UPPER_NAMES}

            def lead(self, cycle, lead):
                fields = super().lead(cycle, lead)
                if lead not in late:
                    fields.update(self.upper_values(lead))
                return fields

            def upper_only(self, cycle, lead, latitude, longitude):
                return self.upper_values(lead) if UpperFake.upper_ready else {}

        def run(now=None):
            job = collector.Collector(self.storage, source_factory=lambda model: UpperFake(model, 360),
                                      now=now or self.now, emit=self.events.append)
            return job.run(["gfs"])["models"]["gfs"]["cycles"]["2026121300"]

        with mock.patch.dict(os.environ, {"METEOGRAM_UPPER_MODELS": ""}):
            entry = run()
            self.assertEqual(entry["filled"], entry["leads"])
            self.assertFalse(entry["complete"])
            series = grid.GridSeries.decode(self.storage.get(entry["grid"]))
            self.assertTrue(series.upper_missing(3) and series.upper_missing(6))
            UpperFake.upper_ready = True
            self.assertFalse(run()["complete"])  # tried in this pass already: next try after the spacing
            entry = run(self.now + timedelta(minutes=collector.UPPER_REPAIR_SPACING_MINUTES))
            self.assertTrue(entry["complete"])
            series = grid.GridSeries.decode(self.storage.get(entry["grid"]))
            self.assertFalse(series.upper_missing(3) or series.upper_missing(6))
            self.assertEqual(float(series.data[grid.FIELD_NAMES.index("t850"), series.leads.index(6), 0, 0]), 6.0)
            # A level that never comes is asked at most UPPER_REPAIR_TRIES times.
            self.assertNotIn("upper_tries", series.meta)
            self.assertIn({"event": "meteogram_upper_repaired", "model": "gfs", "cycle": "2026121300", "leads": [3, 6]},
                          self.events)
            # A cycle too old to repair is finished as it is (self.now is 5 h after the cycle).
            late.add(9)
            UpperFake.upper_ready = False
            self.storage = collector.LocalStorage(tempfile.mkdtemp(dir=self.temp.name))
            collector.put_json(self.storage, collector.STATIONS_KEY, {"stations": []}, collector.FRESH)
            entry = run(self.now + timedelta(hours=collector.UPPER_REPAIR_HOURS - 6))
            self.assertFalse(entry["complete"])
            entry = run(self.now + timedelta(hours=collector.UPPER_REPAIR_HOURS - 4))
            self.assertTrue(entry["complete"])
            # A level that never comes is asked UPPER_REPAIR_TRIES times, then the cycle is complete.
            self.storage = collector.LocalStorage(tempfile.mkdtemp(dir=self.temp.name))
            collector.put_json(self.storage, collector.STATIONS_KEY, {"stations": []}, collector.FRESH)
            spacing = timedelta(minutes=collector.UPPER_REPAIR_SPACING_MINUTES)
            for attempt in range(collector.UPPER_REPAIR_TRIES - 1):
                self.assertFalse(run(self.now + attempt * spacing)["complete"], attempt)
            self.assertFalse(run(self.now + (collector.UPPER_REPAIR_TRIES - 1) * spacing - timedelta(minutes=1))["complete"])
            entry = run(self.now + (collector.UPPER_REPAIR_TRIES - 1) * spacing)  # the last try
            self.assertTrue(entry["complete"])
            self.assertEqual(entry["upper_tries"]["9"][0], collector.UPPER_REPAIR_TRIES)

    def test_upper_files_that_are_not_out_yet_do_not_use_up_the_tries(self):
        # 12-30: KIM 00Z +21..26 h spent its three tries while APIHUB could not be reached.
        asked, answer = [], [base.NotReady("not published")]

        class LateFake(FakeSource):
            def lead(self, cycle, lead):
                fields = super().lead(cycle, lead)
                return fields if lead in (3, 6) else {**fields, **self.values(lead)}

            def values(self, lead):
                lat, lon = axes()
                return {name: np.full((len(lat), len(lon)), float(lead)) for name in grid.UPPER_NAMES}

            def upper_only(self, cycle, lead, latitude, longitude):
                if cycle == "2026121300":
                    asked.append(lead)
                if answer[0]:
                    raise answer[0]
                return self.values(lead)

        def run(now, **options):
            asked.clear()
            job = collector.Collector(self.storage, source_factory=lambda model: LateFake(model, 360),
                                      now=now, emit=self.events.append, **options)
            return job.run(["gfs"])["models"]["gfs"]["cycles"]["2026121300"]

        spacing = timedelta(minutes=collector.UPPER_REPAIR_SPACING_MINUTES)
        with mock.patch.dict(os.environ, {"METEOGRAM_UPPER_MODELS": ""}):
            for attempt in range(collector.UPPER_REPAIR_TRIES + 2):
                entry = run(self.now + attempt * spacing)
                self.assertEqual((asked, entry["complete"]), ([3, 6], False))
            answer[0] = base.SourceDeferred("apihub_unreachable")
            for attempt in range(10, 10 + collector.UPPER_REPAIR_TRIES + 2):
                entry = run(self.now + attempt * spacing)
                self.assertEqual((asked, entry["complete"]), ([3], False))  # no answer: the rest waits
            entry = run(self.now + timedelta(hours=collector.UPPER_REPAIR_HOURS))
            self.assertEqual((asked, entry["complete"], sorted(entry["upper_tries"])), ([], True, ["3", "6"]))
            # Asked for by name, the finished cycle is opened again.
            answer[0] = None
            later = self.now + timedelta(hours=collector.UPPER_REPAIR_HOURS + 1)
            self.assertFalse(run(later)["complete"] is False or asked)
            entry = run(later, only_cycle="2026121300")
            self.assertEqual((asked, entry["complete"], entry.get("upper_tries")), ([3, 6], True, None))

    def test_a_model_that_cannot_publish_does_not_stop_the_others(self):
        # 12-21: KIM's grid passed the byte limit and the exception ended the whole run.
        storage = self.storage

        class Refusing(collector.LocalStorage):
            def put(self, key, body, **kwargs):
                if key.startswith("meteogram/grid/cmc/"):
                    raise r2.R2Error("R2 object exceeds its byte limit", operation="put")
                return storage.put(key, body, **kwargs)

            def get(self, key):
                return storage.get(key)

            def delete(self, key):
                return storage.delete(key)

        job = collector.Collector(Refusing(self.temp.name), source_factory=lambda model: FakeSource(model, 9),
                                  now=self.now, emit=self.events.append)
        index = job.run(["cmc", "gfs"])
        self.assertIn("2026121300", index["models"]["gfs"]["cycles"])
        self.assertTrue(any(event.get("event") == "meteogram_failed" and event.get("model") == "cmc"
                            for event in self.events))
        self.assertGreater(collector.MAX_GRID_BYTES, 34 * 1024 * 1024)

    def test_station_list_uploaded_later_repacks_complete_cycles(self):
        self.storage.delete(collector.STATIONS_KEY)
        index, _, _ = self.run_once(360)
        entry = index["models"]["gfs"]["cycles"]["2026121300"]
        self.assertTrue(entry["complete"])
        self.assertEqual(collector.load_json(self.storage, entry["stations"])["stations"], {})
        old_pack, old_grid = entry["stations"], entry["grid"]

        collector.put_json(self.storage, collector.STATIONS_KEY, {"stations": [
            {"id": "47108", "lat": 37.57, "lon": 126.97, "elevation_m": 86.0}]}, collector.FRESH)
        index, _, _ = self.run_once(360)
        entry = index["models"]["gfs"]["cycles"]["2026121300"]
        self.assertEqual(entry["grid"], old_grid)
        self.assertNotEqual(entry["stations"], old_pack)
        self.assertIsNone(self.storage.get(old_pack))
        self.assertEqual(list(collector.load_json(self.storage, entry["stations"])["stations"]), ["47108"])
        self.assertTrue(any(e.get("event") == "meteogram_repacked" for e in self.events))

        writes = self.storage.writes
        self.run_once(360)
        self.assertEqual(self.storage.writes, writes)  # nothing new: not even the index

    def test_a_slow_model_gets_time_slices_so_the_others_still_run(self):
        ticks = [0.0]

        class Slow(FakeSource):
            def lead(self, cycle, lead):
                ticks[0] += 10.0  # every lead costs 10 "seconds"
                return super().lead(cycle, lead)
        job = collector.Collector(self.storage, source_factory=lambda model: Slow(model, 360),
                                  now=self.now, emit=self.events.append, workers=1, clock=lambda: ticks[0],
                                  deadline=1000.0, slice_seconds=50)
        index = job.run(["gfs", "aifs"])
        gfs = index["models"]["gfs"]["cycles"]["2026121300"]["filled"]
        aifs = index["models"]["aifs"]["cycles"]["2026121300"]["filled"]
        self.assertGreater(aifs, 0)
        self.assertGreater(gfs, 5)  # the slow model came back for more after the others had a turn

    def test_a_model_that_grows_is_visited_between_the_slices_of_a_slow_one(self):
        # 12-30: KIM took three slices in a row; AIGFS, published just before, was not looked at again until KIM ended.
        clock = [0.0]

        class Slow(FakeSource):
            def lead(self, cycle, lead):
                clock[0] += 10.0
                return super().lead(cycle, lead)

        class Growing(FakeSource):
            def lead(self, cycle, lead):
                self.ready_until = int(clock[0] // 60)  # a lead a minute
                return super().lead(cycle, lead)

        published = []

        def emit(event):
            if event["event"] == "meteogram_published":
                published.append((event["model"], clock[0]))
        job = collector.Collector(self.storage, source_factory=lambda model: Slow(model, 119) if model == "gfs"
                                  else Growing(model, 0),     # 120 leads of 10 s: five slices
                                  now=self.now, emit=emit, workers=1, clock=lambda: clock[0], deadline=2000.0,
                                  poll_seconds=60, slice_seconds=240,
                                  sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
        job.order = lambda models: [[(model, "2026121300") for model in models]]
        job.run(["cmc", "gfs"])
        self.assertEqual([model for model, _ in published[:10]], ["cmc", "gfs"] * 5)
        cmc = [at for model, at in published if model == "cmc"]
        self.assertTrue(all(later - at >= collector.PUBLISH_GAP_SECONDS for at, later in zip(cmc, cmc[1:])))

    def test_a_failed_lead_keeps_the_leads_before_it(self):
        index, job, _ = self.run_once(30, fail={12})
        entry = index["models"]["gfs"]["cycles"]["2026121300"]
        series = grid.GridSeries.decode(self.storage.get(entry["grid"]))
        # The rest of the failed lead's batch is kept; the gap is retried by the next run.
        self.assertEqual(series.filled(), list(range(12)) + [13, 14, 15])
        self.assertEqual(job.summary["errors"][0]["lead"], 12)
        index, _, _ = self.run_once(30)
        self.assertEqual(index["models"]["gfs"]["cycles"]["2026121300"]["last_lead"], 30)

    def test_retention_drops_old_cycles_and_their_objects(self):
        index, _, _ = self.run_once(6)
        old = index["models"]["gfs"]["cycles"]["2026121300"]
        later = datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc)
        index, _, _ = self.run_once(-1, now=later)
        self.assertNotIn("2026121300", index["models"]["gfs"]["cycles"])
        self.assertIsNone(self.storage.get(old["grid"]))
        self.assertIsNone(self.storage.get(old["stations"]))

    def test_round_robin_puts_each_models_newest_cycle_first(self):
        job = collector.Collector(self.storage, source_factory=None, now=datetime(2026, 12, 13, 7, tzinfo=timezone.utc))
        tiers = job.order(["gfs", "cmc"])
        self.assertEqual(tiers[0], [("gfs", "2026121300"), ("cmc", "2026121300")])
        self.assertEqual(tiers[1][0], ("gfs", "2026121218"))

    def run_ecmwf(self, base_until, fine_until=None):
        """ECMWF with the 0.25 deg grid ready to ``base_until`` and the 0.1 deg grid to ``fine_until``
        (None: not published)."""
        sources = []

        def factory(model, variant=None):
            fine = variant == "0p1"
            sources.append(FakeSource(model, fine_until if fine else base_until, variant=variant,
                                      absent=fine and fine_until is None))
            return sources[-1]
        job = collector.Collector(self.storage, source_factory=factory, now=datetime(2026, 12, 13, 13, tzinfo=timezone.utc),
                                  emit=self.events.append)
        # The swap is no longer used by any model (user 12-18); exercise the mechanism with the old rule.
        from unittest import mock

        def old_base(model, cycle=None):
            return "kma0p1" if int(cycle[8:]) in (0, 12) else "0p25"
        with mock.patch.object(mg, "base_variant", old_base), \
                mock.patch.object(mg, "upgrade_variant", lambda model, cycle=None: "0p1" if old_base(model, cycle) == "0p25" else None):
            index = job.run(["ecmwf"])
        self.ecmwf_index = index["models"]["ecmwf"]["cycles"]
        return self.ecmwf_index["2026121306"], sources

    def test_ecmwf_publishes_0p25_then_swaps_in_0p1(self):
        entry, _ = self.run_ecmwf(360)
        self.assertEqual((entry["variant"], entry["complete"]), ("0p25", True))
        # 00/12 UTC start from APIHUB 0.1 deg and are never upgraded.
        main = self.ecmwf_index["2026121300"]
        self.assertEqual((main["variant"], main["complete"]), ("kma0p1", True))
        self.assertIn("APIHUB", main["grid_note"])
        self.assertIn("0.25", entry["grid_note"])
        first = dict(entry)

        # 0.1 deg is published but only partly collected: a pending grid, the 0.25 deg cycle stays.
        entry, sources = self.run_ecmwf(360, fine_until=30)
        self.assertEqual((entry["grid"], entry["variant"]), (first["grid"], "0p25"))
        pending = entry["upgrade"]
        self.assertEqual((pending["variant"], pending["filled"]), ("0p1", 11))
        self.assertIsNotNone(self.storage.get(pending["grid"]))
        self.assertTrue(all(source.cleaned for source in sources))

        entry, _ = self.run_ecmwf(360, fine_until=360)
        self.assertEqual((entry["variant"], entry["complete"]), ("0p1", True))
        self.assertIn("0.1", entry["grid_note"])
        self.assertNotIn("upgrade", entry)
        for key in (first["grid"], first["stations"], pending["grid"]):
            self.assertIsNone(self.storage.get(key), key)
        series = grid.GridSeries.decode(self.storage.get(entry["grid"]))
        self.assertEqual(series.meta["variant"], "0p1")
        pack = collector.load_json(self.storage, entry["stations"])
        self.assertEqual(pack["stations"]["47108"]["t2m"][1], 3.5)
        self.assertTrue(any(event.get("event") == "meteogram_upgraded" for event in self.events))

        # Once swapped, nothing more is fetched for the cycle.
        writes = self.storage.writes
        _, sources = self.run_ecmwf(360, fine_until=360)
        self.assertEqual(self.storage.writes, writes)  # nothing new: not even the index

    def test_retention_also_drops_a_pending_upgrade(self):
        self.run_ecmwf(360)
        entry, _ = self.run_ecmwf(360, fine_until=6)
        pending = entry["upgrade"]["grid"]
        job = collector.Collector(self.storage, source_factory=lambda model, variant=None: FakeSource(model, -1),
                                  now=datetime(2026, 12, 28, 7, tzinfo=timezone.utc), emit=self.events.append)
        index = job.run([])
        self.assertNotIn("2026121306", index["models"]["ecmwf"]["cycles"])
        self.assertIsNone(self.storage.get(pending))

    def test_estimated_fields_are_marked(self):
        def factory(model, variant=None):
            return FakeSource(model, 12)
        job = collector.Collector(self.storage, source_factory=factory, now=self.now, emit=self.events.append)
        index = job.run(["aigfs"])
        entry = index["models"]["aigfs"]["cycles"]["2026121300"]
        self.assertEqual(entry["estimated"], ["td2m"])
        self.assertEqual(grid.GridSeries.decode(self.storage.get(entry["grid"])).meta["estimated"], ["td2m"])

    def analyses(self, index):
        record = index["models"]["gfs"]
        return analysis.Analyses.decode(self.storage.get(record["analysis"]["key"]))

    def test_the_first_lead_of_every_cycle_is_gathered_in_one_file_per_model(self):
        index, _, _ = self.run_once(0)
        first = index["models"]["gfs"]["analysis"]
        known = self.analyses(index)
        self.assertEqual((sorted(known.cycles), first["cycles"], first["last"]),
                         (sorted(index["models"]["gfs"]["cycles"]), len(known.cycles), "2026121300"))
        # A point's record as the browser reads it: int16[fields][cycles]; amounts and window extremes are left out.
        blob = self.storage.get(first["key"])
        header, offset = analysis.split(blob)
        self.assertEqual([field["name"] for field in header["fields"]],
                         [name for name in grid.FIELD_NAMES if name not in ("precip", "tmax", "tmin")])
        self.assertLess(offset, 8192)
        self.assertEqual(len(blob), offset + len(header["lat"]) * len(header["lon"]) * header["point_bytes"])
        self.assertTrue((known.cycles["2026121300"]["t2m"] == 0).all())
        self.assertTrue((known.cycles["2026121300"]["t850"] == grid.MISSING).all())
        # More leads of the same cycles leave the file alone.
        index, _, _ = self.run_once(9)
        self.assertEqual(index["models"]["gfs"]["analysis"], first)
        # The next cycle replaces it; cycles past the retention leave it.
        index, _, _ = self.run_once(0, now=self.now + timedelta(days=13, hours=18))
        self.assertIsNone(self.storage.get(first["key"]))
        known = self.analyses(index)
        self.assertNotIn("2026121206", known.cycles)
        self.assertIn("2026121300", known.cycles)
        self.assertIn("2026122618", known.cycles)

    def test_stored_cycles_are_gathered_while_a_run_waits_and_a_new_grid_starts_a_new_file(self):
        index, _, _ = self.run_once(3)
        cycles = set(index["models"]["gfs"]["cycles"])
        self.storage.delete(index["models"]["gfs"].pop("analysis")["key"])
        collector.put_json(self.storage, collector.INDEX_KEY, index, collector.FRESH)
        clock, slept = [0.0], []

        def sleep(seconds):
            slept.append(seconds)
            clock[0] += seconds
        index, job, _ = self.run_once(3, clock=lambda: clock[0], deadline=200.0, poll_seconds=60, sleep=sleep)
        self.assertEqual(set(self.analyses(index).cycles), cycles)
        self.assertEqual(slept, [60, 60, 60])           # gathering does not make the sources be asked sooner
        self.assertFalse(job.backfill_analysis(index, ["gfs"]))
        # The values are those the cycle's own file holds.
        entry = index["models"]["gfs"]["cycles"]["2026121300"]
        own = grid.GridSeries.decode(self.storage.get(entry["grid"]))
        for name, values in analysis.of_grid(own).items():
            np.testing.assert_array_equal(values, analysis.of_blob(self.storage.get(entry["grid"]))[2][name])
        record, shape = index["models"]["gfs"], (3, 4)
        fields = {name: np.zeros(shape, dtype=np.int16) for name in analysis.NAMES}
        job.add_analysis(record, "gfs", {"2026121200": ([33, 34, 35], [125, 126, 127, 128], fields)})
        self.assertEqual(set(self.analyses(index).cycles), cycles)      # an old cycle on another grid is left out
        job.add_analysis(record, "gfs", {"2026121306": ([33, 34, 35], [125, 126, 127, 128], fields)})
        self.assertEqual(set(self.analyses(index).cycles), {"2026121306"})

    def test_a_failed_analysis_file_does_not_stop_the_guidance(self):
        put = self.storage.put

        def refuse(key, *args, **kwargs):
            if key.startswith("meteogram/analysis/"):
                raise OSError("refused")
            return put(key, *args, **kwargs)
        self.storage.put = refuse
        index, job, _ = self.run_once(9)
        self.assertNotIn("analysis", index["models"]["gfs"])
        self.assertEqual(index["models"]["gfs"]["cycles"]["2026121300"]["last_lead"], 9)
        self.assertEqual({error["lead"] for error in job.summary["errors"]}, {"analysis"})

    def test_poll_waits_for_new_leads_within_the_budget_and_saves_the_index_each_time(self):
        clock, ready = [0.0], [5]

        class Growing(FakeSource):
            def lead(self, cycle, lead):
                self.ready_until = ready[0]
                return super().lead(cycle, lead)

        def sleep(seconds):
            clock[0] += seconds
            ready[0] += 6  # files keep arriving while the run waits

        saved = []
        put = self.storage.put

        def spy(key, *args, **kwargs):
            if key == collector.INDEX_KEY:
                saved.append(json.loads(args[0])["models"]["gfs"]["cycles"]["2026121300"]["last_lead"])
            return put(key, *args, **kwargs)
        self.storage.put = spy

        def emit(event):
            self.events.append(event)
            if event["event"] == "meteogram_failed":
                clock[0] = 1e9  # only sleep moves this clock: a refused publish would refill the same leads forever
        job = collector.Collector(self.storage, source_factory=lambda model: Growing(model, 5), now=self.now,
                                  emit=emit, clock=lambda: clock[0], deadline=200.0,
                                  poll_seconds=60, sleep=sleep)
        index = job.run(["gfs"])
        self.assertEqual(index["models"]["gfs"]["cycles"]["2026121300"]["last_lead"], 23)
        # Saved after every cycle that published (older gfs cycles grow too), then once at the end.
        self.assertEqual([value for i, value in enumerate(saved) if i == 0 or saved[i - 1] != value], [5, 23])
        # A published cycle is left alone for PUBLISH_GAP_SECONDS: three sleeps of 60 s, then everything
        # that arrived meanwhile goes out at once; the next sleep would cross 200 s.
        self.assertEqual(job.summary["passes"], 6)

    def test_a_cut_short_cycle_and_a_single_pass_do_not_wait_for_the_publish_gap(self):
        clock = [0.0]
        job = collector.Collector(self.storage, source_factory=lambda model: FakeSource(model, 5), now=self.now,
                                  emit=self.events.append, clock=lambda: clock[0], poll_seconds=60)
        job.published_at[("gfs", "2026121300")] = 0.0
        clock[0] = collector.PUBLISH_GAP_SECONDS - 1.0
        self.assertTrue(job.held("gfs", "2026121300"))
        self.assertFalse(job.held("gfs", "2026121218"))
        job.backlog.add(("gfs", "2026121300"))
        self.assertFalse(job.held("gfs", "2026121300"))
        job.backlog.clear()
        clock[0] = float(collector.PUBLISH_GAP_SECONDS)
        self.assertFalse(job.held("gfs", "2026121300"))
        clock[0], job.poll_seconds = 0.0, None
        self.assertFalse(job.held("gfs", "2026121300"))

    def test_the_index_is_saved_when_a_pass_raises_and_old_grids_go_after_it(self):
        self.run_once(9)
        old = collector.load_json(self.storage, collector.INDEX_KEY)["models"]["gfs"]["cycles"]["2026121300"]["grid"]
        order = []
        put, delete = self.storage.put, self.storage.delete
        self.storage.put = lambda key, *a, **k: (order.append(("put", key)), put(key, *a, **k))[1]
        self.storage.delete = lambda key: (order.append(("delete", key)), delete(key))[1]
        job = collector.Collector(self.storage, source_factory=lambda model: FakeSource(model, 30), now=self.now,
                                  emit=self.events.append)
        # A failed publish is now recorded per model (12-21), so the pass fails after the uploads.
        def fail(index):
            raise AttributeError("bug after the upload")
        job.retention = fail
        with self.assertRaises(AttributeError):
            job.run(["gfs", "aifs"])
        index = collector.load_json(self.storage, collector.INDEX_KEY)
        self.assertEqual(index["models"]["gfs"]["cycles"]["2026121300"]["last_lead"], 30)
        self.assertIn("2026121300", index["models"]["aifs"]["cycles"])
        self.assertLess(order.index(("put", collector.INDEX_KEY)), order.index(("delete", old)))

    def test_a_run_that_adds_nothing_leaves_the_index_alone(self):
        self.run_once(9)
        put, keys = self.storage.put, []
        self.storage.put = lambda key, *a, **k: (keys.append(key), put(key, *a, **k))[1]
        self.run_once(9)
        self.assertEqual(keys, [])
        self.run_once(12)
        self.assertIn(collector.INDEX_KEY, keys)

    def test_deadline_stops_before_fetching(self):
        index, job, _ = self.run_once(360, deadline=0, clock=lambda: 1)
        self.assertEqual(index["models"], {})
        self.assertEqual(job.summary["added_leads"], 0)


class DemTest(unittest.TestCase):
    def test_build_keeps_point_samples_places_tiles_and_crops_the_box(self):
        def reader(lat, lon):
            if (lat, lon) != (37, 127):
                return None
            tile = np.zeros((dem.TILE, dem.TILE), dtype=np.float32)
            tile[0, 0] = 93.4  # north-west sample: 38.0 N, 127.0 E
            tile[-1, -1] = 30  # south-east sample: 37 + 1/3600 N, 128 - 1/3600 E
            tile[5, 5] = np.nan  # void
            return tile
        box = {"south": 36.5, "north": 38.0, "west": 126.5, "east": 128.0}
        blob, header = dem.build(reader, box)
        decoded, values = dem.decode(blob)
        self.assertEqual(values.shape, (5400, 5400))
        self.assertEqual(decoded["tiles"], ["37N127E"])
        self.assertAlmostEqual(decoded["step_deg"], 1 / 3600)
        self.assertEqual(dem.lookup(decoded, values, 38.0, 127.0), 93)
        self.assertEqual(dem.lookup(decoded, values, 37.0 + 1 / 3600, 128.0 - 1 / 3600), 30)
        self.assertEqual(dem.lookup(decoded, values, 37.9986, 127.0014), 0)
        self.assertEqual(dem.lookup(decoded, values, 36.7, 126.7), 0)
        with self.assertRaises(ValueError):
            dem.lookup(decoded, values, 38.1, 127.0)

    def test_tile_url(self):
        self.assertTrue(dem.tile_url(33, 124).endswith("Copernicus_DSM_COG_10_N33_00_E124_00_DEM.tif"))


class StationsTest(unittest.TestCase):
    SAMPLE = """#START7777
# STN_ID  LON  LAT  STN_SP  HT  HT_PA  HT_TA  HT_WD  HT_RN  STN_AD  STN_KO  STN_EN
   108  126.96580000  37.57140000  SFC  85.80  86.6  1.5  10.0  0.5  11  서울  Seoul
   108  126.96580000  37.57140000  SFC  86.00  86.6  1.5  10.0  0.5  11  서울  Seoul
   100  128.71830000  37.67710000  SFC  772.57  773.0  1.5  10.0  0.5  11  대관령  Daegwallyeong
   999  140.00000000  10.00000000  SFC  1.00  1  1  1  1  1  밖  Outside
#7777END
"""

    def test_parse_uses_the_header_columns_and_last_row(self):
        parsed = stations.parse_stn_inf(self.SAMPLE)
        self.assertEqual(sorted(parsed), [100, 108])
        self.assertEqual(parsed[108]["elevation_m"], 86.0)
        self.assertEqual(parsed[100]["kma_name"], "대관령")

    def test_build_reports_missing_side_panel_stations(self):
        built = stations.build_stations(stations.parse_stn_inf(self.SAMPLE), "now")
        self.assertEqual([item["id"] for item in built["stations"]], ["47108", "47100"])
        self.assertEqual(len(built["missing"]), len(stations.SIDE_PANEL) - 2)
        side = stations.side_panel_stations()
        self.assertEqual(len(side), 78)
        self.assertEqual(side[1], {"id": "47098", "stn": 98, "name": "동두천", "group": "47108"})

    def test_fetch_never_puts_the_key_in_events(self):
        class Response:
            status_code, content = 200, SAMPLE_BYTES

        class Session:
            def get(self, url, params, timeout):
                return Response()
        events = []
        merged = stations.fetch_stn_inf(Session(), "SECRET-KEY", emit=events.append)
        self.assertIn(108, merged)
        self.assertNotIn("SECRET-KEY", "".join(events))


SAMPLE_BYTES = StationsTest.SAMPLE.encode("euc-kr")


class StnTotalTest(unittest.TestCase):
    def test_comma_layout_keeps_rows_current_now(self):
        text = ("#START7777\n# STN_ID : 지점번호\n#STN_ID,TM_ED,TM_ST,STN_KO,STN_EN,STN_SP,LAT,LON,HT,HT_PA,HT_TA,=\n"
                "100,200611061200,199001010000,대관령,Daegwallyeong,1,37.68691,128.75876,842.52,843,1.5,=\n"
                "100,,200611071200,대관령,Daegwallyeong,1,37.67713,128.71834,772.43,773.4,1.5,=\n"
                "211,0,202701010000,인제,Inje,1,38.06,128.17,200.0,201,1.5,=\n#7777END\n")
        info = stations.parse_stn_total(text, now_kst="202612181900")
        self.assertEqual(info, {100: {"lat": 37.67713, "lon": 128.71834, "elevation_m": 772.43, "kma_name": "대관령", "group": None}})

    def test_parses_columns_from_the_header_and_never_logs_the_key(self):
        text = ("#START7777\n# STN_ID LON LAT STN_SP HT HT_PA STN_KO STN_EN\n"
                " 90 128.56473 38.25085 1 17.53 18.06 속초 Sokcho\n"
                " 100 128.71834 37.67713 1 772.43 773.4 대관령 Daegwallyeong\n#7777END\n").encode()

        class Response:
            status_code, content = 200, text

        class Session:
            def get(self, url, params=None, timeout=None):
                return Response()
        events = []
        info = stations.fetch_stn_total(Session(), "SECRET-KEY", emit=events.append)
        self.assertEqual(info[100], {"lat": 37.67713, "lon": 128.71834, "elevation_m": 772.43,
                                     "kma_name": "대관령", "source": "SFC"})
        self.assertNotIn("SECRET-KEY", "".join(events))
        built = stations.build_stations(info, "t")
        self.assertIn("47113", built["missing"])  # 인천공항 is not an SFC station: left out


class KmaProbeTest(unittest.TestCase):
    def test_probe_reports_files_but_never_the_key(self):
        class Response:
            def __init__(self, content):
                self.status_code, self.content = 200, content
                self.headers = {"Content-Length": str(len(content)), "Last-Modified": "Thu, 17 Dec 2026 18:00:00 GMT"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, size):
                yield self.content

        class Session:
            def __init__(self):
                self.files = []

            def get(self, url, params, headers, timeout, stream=False):
                self.files.append(params["file"])
                return Response(b"GRIB...." if "h252" in params["file"] else b"error SECRET-KEY")
        lines, session = [], Session()
        kma_probe.probe(session, "SECRET-KEY", now=datetime(2026, 12, 17, 21, tzinfo=timezone.utc), emit=lines.append,
                        sleep=lambda seconds: None)
        text = "\n".join(lines)
        self.assertNotIn("SECRET-KEY", text)
        self.assertIn("error ***", text)
        self.assertIn("/ARCV/GRIB/MODL/ECMW/T127/202612/1712/e010_v025_hfp_asia_h252.202612171200.gb1", session.files)
        self.assertIn('"event": "kma_ecmwf_full"', text)
        self.assertEqual(kma_probe.recent_cycles(datetime(2026, 12, 18, 5, tzinfo=timezone.utc)), ["2026121800", "2026121712"])


class KmaWatchTest(unittest.TestCase):
    def test_watch_times_arrivals_and_downloads_chart_leads_without_the_key(self):
        clock = [0.]
        published = lambda path: int(path.rsplit("_h", 1)[1][:3]) <= clock[0] * 60

        class Response:
            def __init__(self, ok):
                self.status_code = 200 if ok else 404

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, size):
                yield b"GRIB0000"

        class Session:
            def get(self, url, params, headers, timeout, stream=False):
                return Response(published(params["file"]))
        lines = []
        kma_probe.watch(Session, "SECRET-KEY", "2026121800", until=100., interval=1., workers=1, emit=lines.append,
                        clock=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
        text = "\n".join(lines)
        self.assertNotIn("SECRET-KEY", text)
        self.assertEqual(text.count('"event": "kma_ecmwf_lead_ready"'), 19)
        self.assertIn('"missing": {}', text)


class KimProbeTest(unittest.TestCase):
    def test_probe_never_prints_the_key_and_stops_when_nothing_is_published(self):
        calls = []

        class Response:
            status_code, headers = 200, {"Content-Disposition": "file SECRET-KEY"}

            def iter_content(self, size):
                yield b"error SECRET-KEY not found"

            def close(self):
                pass

        class Session:
            def get(self, url, params, timeout, stream):
                calls.append(params)
                return Response()
        lines = []
        kim_probe.probe(Session(), "SECRET-KEY", now=datetime(2026, 12, 17, 19, tzinfo=timezone.utc),
                        emit=lines.append, sleep=lambda seconds: None, mode="files")
        self.assertNotIn("SECRET-KEY", "\n".join(lines))
        self.assertEqual([call["tmfc"] for call in calls][:2], ["2026121718", "2026121712"])
        self.assertTrue(all(call["nwp"] == "kimgr" for call in calls))


def kim_file(lead, acc_total, window=(None, None)):
    """A small KIM-like etc file: 1/12 deg axes around the box, int16 with scale/offset."""
    import io as _io
    import h5py
    lat = np.arange(32.5, 39.2, 1 / 12)
    lon = np.arange(124.0, 132.5, 1 / 12)
    buffer = _io.BytesIO()
    with h5py.File(buffer, "w") as data:
        data["lats"], data["lons"] = lat.astype(np.float32), lon.astype(np.float32)
        data["time"] = np.array([float(lead)], dtype=np.float32)
        start = window[0] if window[0] is not None else max(lead - 3, 0)
        data["time_bnds"] = np.array([start, lead], dtype=np.float32)
        shape = (len(lat), len(lon))

        def put(name, value, scale, offset, extra=()):
            raw = np.full(extra + (1,) + shape, round((value - offset) / scale), dtype=np.int16)
            data[name] = raw
            data[name].attrs["scale_factor"] = np.array([scale], dtype=np.float32)
            data[name].attrs["add_offset"] = np.array([offset], dtype=np.float32)
        put("topo", 120.0, 0.1, 2995.1)
        put("slmsk", 1.0, 1.0, 0.0)
        put("t2m", 270.15 + lead, 0.01, 265.51, (1,))
        put("td2m", 263.15, 0.01, 250.55, (1,))
        put("u10m", 2.0, 0.01, 0.38, (1,))
        put("v10m", -1.0, 0.01, 0.64, (1,))
        put("psl", 102000.0, 1.0, 100658.0)
        put("precl", 0.75, 0.01, 21.16)
        put("precc", 0.25, 0.01, 5.58)
        put("prec_acc", acc_total, 0.1, 50.9)
    return buffer.getvalue()


class KimTest(unittest.TestCase):
    class Response:
        def __init__(self, status, body):
            self.status_code, self.content = status, body

        def close(self):
            pass

    def session(self, files):
        test = self

        class Session:
            calls = []

            def get(self, url, params, timeout):
                self.calls.append(params)
                key = (params["tmfc"], int(params["ef"]))
                if key not in files:
                    return test.Response(200, b"# file not exist (g576_v091_easia_etc.2byte.ft999.x.nc) KEY-1")
                return test.Response(200, files[key])
        return Session()

    def test_leads(self):
        self.assertEqual((len(kim.leads("2026121712")), kim.leads("2026121712")[-1]), (81, 240))
        self.assertEqual(kim.leads("2026121706")[-1], 87)
        self.assertEqual(mg.leads("kim", "2026121700")[134:138], [134, 135, 138, 141])
        self.assertEqual((mg.leads("kim", "2026121700")[-1], mg.leads("kim", "2026121706")[-1]), (288, 87))

    def test_static_and_lead_fields(self):
        files = {("2026121712", 0): kim_file(0, 0.0), ("2026121712", 3): kim_file(3, 1.0),
                 ("2026121712", 6): kim_file(6, 3.0, window=(0, 6))}
        source = kim.KimSource(kim.KimFiles(self.session(files), "KEY-1"))
        lat, lon, terrain, land, note = source.static("2026121712")
        self.assertEqual(note, "kim slmsk")
        self.assertAlmostEqual(float(terrain.mean()), 120.0, places=1)
        self.assertTrue(np.all(land == 1))
        self.assertLessEqual(lat[0], 33.0)
        self.assertGreaterEqual(lon[-1], 132.0)
        first = source.lead("2026121712", 3)
        self.assertEqual(list(first), list(grid.REQUIRED_NAMES))
        self.assertAlmostEqual(float(first["t2m"].mean()), 0.0, places=1)
        self.assertAlmostEqual(float(first["td2m"].mean()), -10.0, places=1)
        self.assertAlmostEqual(float(first["mslp"].mean()), 1020.0, places=1)
        # precl + precc over the 3 h window
        self.assertAlmostEqual(float(first["precip"].mean()), 1.0, places=2)
        # A 0-6 h window is not the lead interval: run totals are differenced instead.
        second = source.lead("2026121712", 6)
        self.assertAlmostEqual(float(second["precip"].mean()), 2.0, places=2)

    def test_missing_file_is_not_ready_and_the_key_stays_out_of_errors(self):
        source = kim.KimSource(kim.KimFiles(self.session({}), "KEY-1"))
        with self.assertRaises(base.NotReady) as caught:
            source.lead("2026121712", 3)
        self.assertNotIn("KEY-1", str(caught.exception))

        class Broken:
            def get(self, url, params, timeout):
                raise kim.requests.ConnectionError(f"failed {url}?authKey={params['authKey']}")
        with self.assertRaises(base.SourceDeferred) as caught:
            kim.KimFiles(Broken(), "KEY-1", sleep=lambda seconds: None).get("2026121712", 0)
        self.assertNotIn("KEY-1", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        with self.assertRaises(kim.KimError):
            kim.KimFiles(Broken(), "").get("2026121712", 0)


class KimFilesFallbackTest(unittest.TestCase):
    """12-27, user: the box API refuses every key, the backup key may read KIM's whole files."""

    now = datetime(2026, 12, 27, 23, 0, tzinfo=timezone.utc)

    def collect(self, storage, asked, *, last=6, switch="on", box=403):
        refused = json.dumps({"result": {"status": 403, "message": "일일 최대 호출 용량 제한으로 사용할 수 없습니다."}},
                             ensure_ascii=False).encode()

        def get(url, params, timeout):
            name, key = url.rsplit("/", 1)[1], params["authKey"]
            asked.append((name, key, params["tmfc"], params.get("ef")))
            status, body = 403, refused
            if name == "nwp_nc_vars_down.php" and box != 403:
                status, body = box, b""
            if name == "nwp_file_down.php" and key == "KEY-3":
                lead = int(params["ef"])
                status, body = 200, kim_file(lead, lead) if lead <= last else b"# file not exist (x.nc)"
            return mock.Mock(status_code=status, content=body)

        events = []
        with mock_env(KMA_APIHUB_AUTH_KEY_2="KEY-1", KMA_APIHUB_AUTH_KEY="KEY-2", KMA_APIHUB_AUTH_KEY_BACKUP="KEY-3",
                      KMA_APIHUB_SMALL_BACKUP="on", KMA_KIM_FILES=switch), \
                mock.patch.dict(apihub_aux._spent, clear=True), mock.patch("time.sleep"), \
                mock.patch("requests.Session", return_value=mock.Mock(get=get)):
            collector.Collector(storage, source_factory=collector.http_source_factory("unused", storage),
                                now=self.now, emit=events.append).run(["kim"])
        self.assertNotIn("KEY-", json.dumps(events))
        index = collector.load_json(storage, collector.INDEX_KEY) or {"models": {}}
        return (index["models"].get("kim") or {"cycles": {}})["cycles"], events

    def test_a_refused_main_cycle_comes_from_the_three_hourly_files(self):
        with tempfile.TemporaryDirectory() as root:
            storage, asked = collector.LocalStorage(root), []
            cycles, events = self.collect(storage, asked)
            self.assertEqual(set(cycles), {"2026122700", "2026122712"})     # 00/12 UTC, not the cycles before (user)
            self.assertEqual({item[2] for item in asked if item[0] == "nwp_file_down.php"}, {"2026122700", "2026122712"})
            entry = cycles["2026122700"]
            self.assertEqual((entry["variant"], entry["leads"], entry["filled"], entry["complete"]), ("file3h", 81, 3, False))
            self.assertIn("3-hourly", entry["grid_note"])
            files = [item for item in asked if item[0] == "nwp_file_down.php"]
            self.assertEqual([item[1] for item in files].count("KEY-2"), 0)     # refused a moment ago: left alone
            self.assertNotIn("KEY-1", [item[1] for item in files])              # the general account has no files
            loaded = grid.GridSeries.decode(storage.get(entry["grid"]))
            self.assertEqual(loaded.filled(), [0, 3, 6])
            asked.clear()                                                       # the next run asks for new leads only
            cycles, _ = self.collect(storage, asked, last=9)
            self.assertEqual(cycles["2026122700"]["filled"], 4)
            self.assertNotIn("6", [item[3] for item in asked if item[2] == "2026122700" and item[0] == "nwp_file_down.php"])
            asked.clear()                                                       # turned off: a begun cycle stops too
            self.collect(storage, asked, last=12, switch="")
            self.assertEqual([item for item in asked if item[0] == "nwp_file_down.php"], [])

    def test_the_files_start_with_the_named_cycle_and_never_serve_06_18(self):
        with mock_env(KMA_KIM_FILES="on"):
            self.assertEqual([mg.fallback_variant("kim", cycle) for cycle in
                              ("2026122612", "2026122700", "2026122706", "2026122712", "2026122800")],
                             [None, "file3h", None, "file3h", "file3h"])

    def test_only_a_refusal_with_the_switch_on_uses_the_files(self):
        for options in ({"switch": ""}, {"box": 401}, {"box": 504}):
            with tempfile.TemporaryDirectory() as root:
                asked = []
                cycles, _ = self.collect(collector.LocalStorage(root), asked, **options)
                self.assertEqual((cycles, {item[0] for item in asked}), ({}, {"nwp_nc_vars_down.php"}), options)

    def test_the_files_wait_while_the_ecmwf_ingest_downloads(self):
        from public_charts import ecmwf_stage
        now = datetime.now(timezone.utc)
        cycle = next(name for name in collector.candidate_cycles("ecmwf", now) if name[8:] in ("00", "12"))
        with tempfile.TemporaryDirectory() as root:
            storage = collector.LocalStorage(root)
            for age, busy in ((10, True), (ecmwf_stage.FRESH_SECONDS + 60, False)):
                collector.put_json(storage, ecmwf_stage.done_key(cycle), {
                    "updated": (now - timedelta(seconds=age)).isoformat(), "leads": [], "failed": []}, collector.FRESH)
                waits = collector.ingest_busy(storage)
                self.assertEqual(waits(), busy)
                session = mock.Mock()
                session.get.return_value = mock.Mock(status_code=200, content=kim_file(3, 1.0))
                files = kim.KimFiles(session, "KEY-3", busy=waits)
                if busy:
                    with self.assertRaises(base.NotReady):
                        files.get("2026122612", 3)
                    session.get.assert_not_called()
                else:
                    files.get("2026122612", 3)
        self.assertIsNone(collector.ingest_busy(None))


class R2KeyTest(unittest.TestCase):
    def test_meteogram_keys_are_allowed_and_others_are_not(self):
        for key in ("meteogram/index.json", "meteogram/stations.json", "meteogram/dem.0123456789ab.bin",
                    "meteogram/grid/gfs/2026121300.0123456789ab.bin",
                    "meteogram/station/ecmwf/2026121312.0123456789ab.json",
                    collector.pack_key("ecmwf", "2026121312", f"0123456789ab-{collector.stations_rev([])}")):
            self.assertTrue(r2.KEY_PATTERN.fullmatch(key), key)
        for key in ("meteogram/other.json", "meteogram/grid/gfs/2026121300.bin", "meteogram/../state/x"):
            self.assertFalse(r2.KEY_PATTERN.fullmatch(key), key)


if __name__ == "__main__":
    unittest.main()


@contextlib.contextmanager
def mock_env(**values):
    saved = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def kma_ecmwf_file(path, lead):
    """A small GRIB1 file shaped like the APIHUB e010 Asia file (north first, tp run total in m)."""
    import eccodes as ec
    messages = [(param, value, str(lead)) for param, value in
                ((167, 280.0), (168, 270.0), (165, 2.0), (166, -1.0), (151, 101000.0), (228, 0.001 * lead))]
    # 2 m max/min like the real file: 3 h windows at leads divisible by 3 (to 144 h), 6 h every 6 h.
    if lead and lead % 3 == 0 and lead <= 144:
        messages += [(228026, 284.0, f"{lead - 3}-{lead}"), (228027, 276.0, f"{lead - 3}-{lead}")]
    if lead and lead % 6 == 0:
        messages += [(121, 286.0, f"{lead - 6}-{lead}"), (122, 274.0, f"{lead - 6}-{lead}")]
    with open(path, "wb") as stream:
        for param, value, step in messages:
            handle = ec.codes_grib_new_from_samples("regular_ll_sfc_grib1")
            if "-" in step:
                ec.codes_set(handle, "paramId", param)
                ec.codes_set(handle, "stepType", "max" if param in (228026, 121) else "min")
            for key, setting in (("Ni", 31), ("Nj", 21), ("latitudeOfFirstGridPointInDegrees", 40.0),
                                 ("latitudeOfLastGridPointInDegrees", 30.0), ("longitudeOfFirstGridPointInDegrees", 120.0),
                                 ("longitudeOfLastGridPointInDegrees", 135.0), ("iDirectionIncrementInDegrees", 0.5),
                                 ("jDirectionIncrementInDegrees", 0.5), ("jScansPositively", 0), ("paramId", param),
                                 ("stepRange", step)):
                ec.codes_set(handle, key, setting)
            values = np.full((21, 31), value)
            if param != 228:  # (tp keeps full packing precision)
                values[0] += 50.0  # northernmost row (40N): must end up outside the box after the flip
            ec.codes_set_values(handle, values.ravel())
            ec.codes_write(handle, stream)
            ec.codes_release(handle)
        # Pressure levels (the real file has 25) only at +6 h here: t 925/850/700, u/v 925/850, gh 500 (gpm).
        if lead == 6:
            for param, level, value in ((130, 925, 285.0), (130, 850, 280.0), (130, 700, 270.0), (131, 925, 3.0),
                                        (132, 925, -2.0), (131, 850, 8.0), (132, 850, 1.0), (156, 500, 5600.0)):
                handle = ec.codes_grib_new_from_samples("regular_ll_pl_grib1")
                for key, setting in (("Ni", 31), ("Nj", 21), ("latitudeOfFirstGridPointInDegrees", 40.0),
                                     ("latitudeOfLastGridPointInDegrees", 30.0), ("longitudeOfFirstGridPointInDegrees", 120.0),
                                     ("longitudeOfLastGridPointInDegrees", 135.0), ("iDirectionIncrementInDegrees", 0.5),
                                     ("jDirectionIncrementInDegrees", 0.5), ("jScansPositively", 0), ("paramId", param),
                                     ("level", level), ("stepRange", str(lead))):
                    ec.codes_set(handle, key, setting)
                ec.codes_set_values(handle, np.full(21 * 31, value))
                ec.codes_write(handle, stream)
                ec.codes_release(handle)


class KmaEcmwfTest(unittest.TestCase):
    class Files:
        def __init__(self, work, ready_until):
            self.work, self.ready_until, self.calls = work, ready_until, []

        def get(self, cycle, lead):
            self.calls.append(lead)
            if lead > self.ready_until:
                raise base.NotReady("not yet")
            path = f"{self.work}/{lead}.gb1"
            kma_ecmwf_file(path, lead)
            return path

    class Static:
        def __init__(self, ready):
            self.ready, self.asked = ready, []

        def static(self, cycle):
            self.asked.append(cycle)
            if cycle not in self.ready:
                raise base.NotReady("no open data yet")
            lat, lon = np.arange(30.0, 40.01, 0.5), np.arange(120.0, 135.01, 0.5)
            rows, columns = grid.box_slices(lat, lon)
            lat, lon = lat[rows], lon[columns]
            terrain = np.zeros((len(lat), len(lon)))
            return lat, lon, terrain, np.ones_like(terrain), "ecmwf lsm"

    def test_leads_decode_flip_box_and_difference_the_run_total(self):
        with tempfile.TemporaryDirectory() as work:
            files = self.Files(work, 96)
            source = ecmwf_kma.KmaEcmwfSource(files, self.Static({"2026121306"}))
            lat, _, _, _, note = source.static("2026121312")
            self.assertEqual(note, "ecmwf lsm (open data 0.1 deg)")
            self.assertEqual(source.static_source.asked, ["2026121312", "2026121306"])
            fields = source.lead("2026121312", 93)
            self.assertEqual(fields["t2m"].shape, (len(lat), len(source._axes[1])))
            np.testing.assert_allclose(fields["t2m"], 280.0 - 273.15)
            np.testing.assert_allclose(fields["mslp"], 1010.0)
            # tp is 1 mm per hour since 0 h: 90 -> 93 h is 3 mm.
            np.testing.assert_allclose(fields["precip"], 3.0, atol=1e-3)
            self.assertEqual(files.calls, [93, 90])
            source.lead("2026121312", 96)
            self.assertEqual(files.calls, [93, 90, 96])  # 93 h was memoised
            np.testing.assert_allclose(source.lead("2026121312", 0)["precip"], 0.0)
            # 2 m max/min: 3 h window at +93 h (previous lead 90), none at +89 h, 6 h past 144 h.
            np.testing.assert_allclose(fields["tmax"], 284.0 - 273.15, atol=0.01)
            np.testing.assert_allclose(fields["tmin"], 276.0 - 273.15, atol=0.01)
            self.assertEqual(fields["extreme_start"], 90)
            self.assertNotIn("tmax", source.lead("2026121312", 89))
            # +96 h has both 3 h (93-96) and 6 h (90-96): the window from the previous lead (93) wins.
            self.assertEqual(source.lead("2026121312", 96)["extreme_start"], 93)
            with self.assertRaises(base.NotReady):
                source.lead("2026121312", 99)
            files.ready_until = 156
            self.assertEqual(source.lead("2026121312", 156)["extreme_start"], 150)
            # Pressure levels come from the same file: +6 h has them, +93 h (none in the file) only the surface.
            upper = source.lead("2026121312", 6)
            np.testing.assert_allclose(upper["t925"], 285.0 - 273.15, atol=0.01)
            np.testing.assert_allclose(upper["v850"], 1.0, atol=0.01)
            np.testing.assert_allclose(upper["z500"], 5600.0, atol=0.5)
            self.assertEqual(upper["t2m"].shape, upper["z500"].shape)
            self.assertNotIn("t850", fields)
            # A source that never built the grid (grid loaded from R2) still boxes on the static axes.
            fresh = ecmwf_kma.KmaEcmwfSource(self.Files(work, 96), self.Static({"2026121312"}))
            self.assertEqual(fresh.lead("2026121312", 3)["t2m"].shape, fields["t2m"].shape)

    def test_files_scrub_the_key_and_map_missing_files(self):
        class Response:
            def __init__(self, body, status=200):
                self.body, self.status_code = body, status

            def iter_content(self, _):
                yield self.body

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        class Session:
            def __init__(self, body, status=200):
                self.body, self.status = body, status

            def get(self, url, params=None, **_):
                return Response(self.body, self.status)

        with tempfile.TemporaryDirectory() as work:
            missing = ecmwf_kma.KmaEcmwfFiles(Session("file is not exist".encode("euc-kr")), "SECRET", work)
            with self.assertRaises(base.NotReady):
                missing.get("2026121712", 3)
            odd = ecmwf_kma.KmaEcmwfFiles(Session(b"bad key SECRET"), "SECRET", work)
            with self.assertRaises(ecmwf_kma.KmaEcmwfError) as caught:
                odd.get("2026121712", 3)
            self.assertNotIn("SECRET", str(caught.exception))
            with self.assertRaises(base.SourceDeferred):
                ecmwf_kma.KmaEcmwfFiles(Session(b"", 503), "SECRET", work).get("2026121712", 3)
            with self.assertRaises(ecmwf_kma.KmaEcmwfError):
                ecmwf_kma.KmaEcmwfFiles(Session(b""), "", work).get("2026121712", 3)
            import os
            self.assertEqual(os.listdir(work), [])
        self.assertEqual(ecmwf_kma.file_path("2026121712", 93),
                         "/ARCV/GRIB/MODL/ECMW/T127/202612/1712/e010_v025_hfp_asia_h093.202612171200.gb1")


def kim_api_file(name, value):
    import io
    import h5py
    lat = np.arange(32.9583, 38.80, 1 / 12)
    lon = np.arange(124.4167, 132.10, 1 / 12)
    stream = io.BytesIO()
    with h5py.File(stream, "w") as data:
        data["lat"], data["lon"] = lat.astype(np.float32), lon.astype(np.float32)
        data[name] = np.full((len(lat), len(lon)), value, dtype=np.float32)
    return stream.getvalue()


class KimApiTest(unittest.TestCase):
    class Response:
        def __init__(self, status, body):
            self.status_code, self.content = status, body

        def close(self):
            pass

    def session(self, values, ready_until, flaky=()):
        test = self

        class Session:
            calls = []

            def get(self, url, params, timeout):
                key = (params["vars"], int(params["hf"]))
                self.calls.append(key)
                if key in flaky and self.calls.count(key) == 1:
                    return test.Response(504, b"<html>504 Gateway Time-out</html>")
                if int(params["hf"]) > ready_until:
                    return test.Response(200, "# ERROR: 파일 없음 (x.nc) KEY-1".encode("euc-kr"))
                if params["vars"] not in values:
                    return test.Response(200, "# ERROR: 변수 없음 KEY-1".encode("euc-kr"))
                return test.Response(200, kim_api_file(params["vars"], values[params["vars"]](int(params["hf"]))))
        return Session()

    def test_static_lead_rain_and_errors(self):
        values = {"t2m": lambda h: 280.0, "td2m": lambda h: 270.0, "u10m": lambda h: 1.0, "v10m": lambda h: 2.0,
                  "psl": lambda h: 101300.0, "prec_acc": lambda h: 0.5 * h, "topo": lambda h: 120.0,
                  "slmsk": lambda h: 1.0}
        session = self.session(values, 136, flaky={("t2m", 138)})
        api = kim_api.KimApi(session, "KEY-1", sleep=lambda _: None)
        source = kim_api.KimApiSource(api)
        lat, lon, terrain, land, note = source.static("2026121712")
        self.assertEqual(note, "kim slmsk")
        self.assertTrue(lat[0] <= 33.0 < lat[1] and lat[-2] < 38.7 <= lat[-1])
        self.assertTrue(np.all(land == 1) and np.all(terrain == 120.0))
        fields = source.lead("2026121712", 135)
        np.testing.assert_allclose(fields["precip"], 0.5)
        self.assertNotIn("tmax", fields)  # the fake API does not know tmax: the lead still completes
        values.update(tmax=lambda h: 285.15, tmin=lambda h: 275.15)
        fields = source.lead("2026121712", 134)
        np.testing.assert_allclose(fields["tmax"], 12.0, atol=1e-4)
        np.testing.assert_allclose(fields["tmin"], 2.0, atol=1e-4)
        self.assertEqual(fields["extreme_start"], 133)
        np.testing.assert_allclose(fields["t2m"], 280.0 - 273.15, atol=1e-4)
        session.ready = 138
        with self.assertRaises(base.NotReady):
            source.lead("2026121712", 138)
        bad = kim_api.KimApi(self.session({}, 10), "KEY-1", sleep=lambda _: None)
        with self.assertRaises(kim_api.KimApiError) as caught:
            bad.get("2026121712", 1, "t2m")
        self.assertNotIn("KEY-1", str(caught.exception))
        with self.assertRaises(kim_api.KimApiError):
            kim_api.KimApi(session, "").get("2026121712", 1, "t2m")

    def test_a_spent_general_account_hands_the_request_to_the_main_key(self):
        asked, test = [], self

        class Session:
            def __init__(self, *general):
                self.general = list(general)            # its answers, then 200

            def get(self, url, params, timeout):
                asked.append((url.split("/")[2], params["authKey"]))
                if params["authKey"] == "KEY-1" and self.general:
                    return test.Response(*self.general.pop(0))
                return test.Response(200, kim_api_file("t2m", 280.0))

        def refused(message):
            return 403, json.dumps({"result": {"status": 403, "message": message}}, ensure_ascii=False).encode()

        general, main = ("apihub.kma.go.kr", "KEY-1"), ("apihub-pub.kma.go.kr", "KEY-0")
        with mock.patch.dict(os.environ, {"KMA_APIHUB_AUTH_KEY": "KEY-0", "KMA_APIHUB_AUTH_KEY_2": "KEY-1",
                                          "KMA_APIHUB_AUTH_KEY_BACKUP": "KEY-2", "KMA_APIHUB_HOST_2": ""}):
            factory = collector.http_source_factory("unused")
            with mock.patch("requests.Session", return_value=mock.Mock()):
                self.assertEqual(factory("kim").api.keys, ["KEY-1", "KEY-0"])
            out, clock = io.StringIO(), [1000.0]
            with contextlib.redirect_stdout(out), mock.patch.dict(apihub_aux._spent, clear=True), \
                    mock.patch.object(apihub_aux.time, "monotonic", lambda: clock[0]):
                api = kim_api.KimApi(Session(refused("한도 KEY-1")), ["KEY-1", "KEY-0"], sleep=lambda _: None)
                for lead in (3, 4, 5):
                    clock[0] += apihub_aux.SPENT_SECONDS if lead == 5 else 0
                    self.assertEqual(float(api.get("2026121712", lead, "t2m")[2][0, 0]), 280.0)
                # A spent key is left alone for ten minutes, then the limit may have been reset.
                self.assertEqual(asked, [general, main, main, general])
                self.assertEqual(json.loads(out.getvalue()), {"event": "apihub_quota_spent", "message": "한도 ***"})
                asked.clear()                                           # a server error is no spent limit
                api = kim_api.KimApi(Session((504, b"")), ["KEY-1", "KEY-0"], sleep=lambda _: None)
                api.get("2026121712", 3, "t2m")
                self.assertEqual(asked, [general, general])
                for answer, text in (((401, b"key"), "KIM API HTTP 401"),
                                     (refused("일반사용자용 도메인입니다."), "KIM API HTTP 403 일반사용자용 도메인입니다."),
                                     (refused("활용신청이 필요합니다."), "KIM API HTTP 403 활용신청이 필요합니다.")):
                    asked.clear()
                    with self.assertRaises(kim_api.KimApiError) as caught:
                        kim_api.KimApi(Session(answer), ["KEY-1", "KEY-0"], sleep=lambda _: None).get("2026121712", 3, "t2m")
                    self.assertEqual((str(caught.exception), asked), (text, [general]))
            self.assertEqual(out.getvalue().count("apihub_quota_spent"), 1)
            self.assertNotIn("KEY-", out.getvalue())

    def test_retries_a_gateway_timeout(self):
        values = {"t2m": lambda h: 280.0}
        session = self.session(values, 10, flaky={("t2m", 3)})
        api = kim_api.KimApi(session, "KEY-1", sleep=lambda _: None)
        api.get("2026121712", 3, "t2m")
        self.assertEqual((api.requests, api.retries), (2, 1))
