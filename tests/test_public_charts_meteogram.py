import json
import struct
import tempfile
import unittest
from datetime import datetime, timezone

import numpy as np

from public_charts import r2
from public_charts import sources as base
from public_charts.meteogram import collector, dem, grid, kma_probe, stations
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
        values = {name: np.full(terrain.shape, float(k)) for k, name in enumerate(grid.FIELD_NAMES)}
        values["t2m"] = np.add.outer(lat, lon * 0.01)
        series.set_lead(0, values)
        series.set_lead(3, {**values, "precip": np.full(terrain.shape, 1.23)})
        return series

    def test_round_trip_keeps_values_missing_leads_and_meta(self):
        series = self.make()
        decoded = grid.GridSeries.decode(series.encode())
        self.assertEqual(decoded.filled(), [0, 3])
        np.testing.assert_allclose(decoded.data[:, :2], series.data[:, :2], atol=0.051)
        self.assertTrue(np.isnan(decoded.data[:, 2]).all())
        self.assertEqual(decoded.meta["attribution"], "x")
        np.testing.assert_array_equal(decoded.land, (series.land >= .5).astype(float))

    def test_one_point_record_is_contiguous_like_the_browser_reads_it(self):
        series = self.make()
        blob = series.encode()
        length = struct.unpack("<I", blob[8:12])[0]
        header = json.loads(blob[12:12 + length])
        offset = (12 + length + 7) // 8 * 8
        j, i = 5, 7
        start = offset + (j * len(header["lon"]) + i) * header["point_bytes"]
        record = np.frombuffer(blob[start:start + header["point_bytes"]], "<i2").reshape(len(grid.FIELDS), 3)
        self.assertAlmostEqual(record[0, 0] * 0.01, series.data[0, 0, j, i], places=2)
        self.assertEqual(record[5, 1], 123)
        self.assertEqual(record[0, 2], grid.MISSING)
        self.assertEqual(len(blob), offset + len(header["lat"]) * len(header["lon"]) * header["point_bytes"])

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
        self.assertEqual(len(mg.leads("gfs", "2026121300")), 121)
        self.assertEqual(mg.leads("aifs", "2026121300")[:3], [0, 6, 12])
        self.assertEqual(mg.leads("cmc", "2026121312")[-1], 240)
        self.assertEqual(mg.previous_lead("ecmwf", "2026121300", 150), 144)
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

    def test_physical_units(self):
        boxed = {"temperature_2m": np.array([273.15]), "dewpoint_2m": np.array([263.15]),
                 "wind_u_10m": np.array([1.0]), "wind_v_10m": np.array([-2.0]),
                 "pressure_msl": np.array([101300.0]), "precipitation": np.array([-0.01])}
        result = mg.physical(boxed)
        self.assertEqual(list(result), list(grid.FIELD_NAMES))
        self.assertAlmostEqual(result["t2m"][0], 0.0)
        self.assertAlmostEqual(result["td2m"][0], -10.0)
        self.assertAlmostEqual(result["mslp"][0], 1013.0)
        self.assertEqual(result["precip"][0], 0.0)


class FakeSource:
    def __init__(self, model, ready_until, fail=None):
        self.model, self.ready_until, self.fail = model, ready_until, fail or set()
        self.cleaned = 0

    def static(self, cycle):
        lat, lon = axes()
        terrain = np.full((len(lat), len(lon)), 100.0)
        return lat, lon, terrain, np.ones_like(terrain), "fake"

    def lead(self, cycle, lead):
        if lead in self.fail:
            raise RuntimeError("decode failed")
        if lead > self.ready_until:
            raise base.NotReady("not yet")
        lat, lon = axes()
        return {name: np.full((len(lat), len(lon)), float(lead)) for name in grid.FIELD_NAMES}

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

    def test_incremental_runs_replace_revisions_and_finish_the_cycle(self):
        index, job, sources = self.run_once(9)
        entry = index["models"]["gfs"]["cycles"]["2026121300"]
        self.assertEqual((entry["filled"], entry["last_lead"], entry["complete"]), (4, 9, False))
        self.assertTrue(all(source.cleaned for source in sources))
        first = entry["grid"]
        pack = collector.load_json(self.storage, entry["stations"])
        self.assertEqual(list(pack["stations"]), ["47108"])
        self.assertEqual(pack["stations"]["47108"]["t2m"][:5], [0.0, 3.0, 6.0, 9.0, None])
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
        self.assertEqual(self.storage.writes - writes, 1)

    def test_a_failed_lead_keeps_the_leads_before_it(self):
        index, job, _ = self.run_once(30, fail={12})
        entry = index["models"]["gfs"]["cycles"]["2026121300"]
        series = grid.GridSeries.decode(self.storage.get(entry["grid"]))
        # The rest of the failed lead's batch is kept; the gap is retried by the next run.
        self.assertEqual(series.filled(), [0, 3, 6, 9, 15, 18, 21])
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
        order = job.order(["gfs", "cmc"])
        self.assertEqual(order[:3], [("gfs", "2026121300"), ("cmc", "2026121300"), ("gfs", "2026121218")])

    def test_deadline_stops_before_fetching(self):
        index, job, _ = self.run_once(360, deadline=0, clock=lambda: 1)
        self.assertEqual(index["models"], {})
        self.assertEqual(job.summary["added_leads"], 0)


class DemTest(unittest.TestCase):
    def test_build_averages_blocks_places_tiles_and_crops_the_box(self):
        def reader(lat, lon):
            if (lat, lon) != (37, 127):
                return None
            tile = np.zeros((dem.TILE, dem.TILE), dtype=np.float32)
            tile[:3, :3] = [[90, 90, 90], [90, 90, 90], [90, 90, 120]]  # north-west corner block
            tile[-3:, -3:] = 30  # south-east corner block
            return tile
        blob, header = dem.build(reader)
        decoded, values = dem.decode(blob)
        self.assertEqual(values.shape, (2280, 3000))
        self.assertEqual(decoded["tiles"], ["37N127E"])
        self.assertEqual(dem.lookup(decoded, values, 37.999, 127.001), 93)
        self.assertEqual(dem.lookup(decoded, values, 37.001, 127.999), 30)
        self.assertEqual(dem.lookup(decoded, values, 36.5, 127.5), 0)
        with self.assertRaises(ValueError):
            dem.lookup(decoded, values, 38.8, 127.0)

    def test_tile_url(self):
        self.assertTrue(dem.tile_url(33, 124).endswith("Copernicus_DSM_COG_30_N33_00_E124_00_DEM.tif"))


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


class R2KeyTest(unittest.TestCase):
    def test_meteogram_keys_are_allowed_and_others_are_not(self):
        for key in ("meteogram/index.json", "meteogram/stations.json", "meteogram/dem.0123456789ab.bin",
                    "meteogram/grid/gfs/2026121300.0123456789ab.bin",
                    "meteogram/station/ecmwf/2026121312.0123456789ab.json"):
            self.assertTrue(r2.KEY_PATTERN.fullmatch(key), key)
        for key in ("meteogram/other.json", "meteogram/grid/gfs/2026121300.bin", "meteogram/../state/x"):
            self.assertFalse(r2.KEY_PATTERN.fullmatch(key), key)


if __name__ == "__main__":
    unittest.main()
