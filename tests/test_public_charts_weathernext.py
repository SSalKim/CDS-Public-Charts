from datetime import datetime, timezone
import gzip
import io
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
import zstandard  # not in the chart requirements: tests.yml and the weathernext command install it

from public_charts import r2_keys
from public_charts.meteogram import collector, grid, weathernext as wn

NOW = datetime(2026, 12, 23, 8, tzinfo=timezone.utc)
CYCLE = "2026122300"
STATIONS = [{"id": "47108", "stn": 108, "lat": 37.57, "lon": 126.97, "elevation_m": 86.0}]


def array(shape, chunk, unit="", dtype="float32"):
    return {"shape": shape, "data_type": dtype, "attributes": {"units": unit},
            "chunk_grid": {"configuration": {"chunk_shape": chunk}},
            "codecs": [{"name": "bytes", "configuration": {"endian": "little"}}, {"name": "zstd"}]}


class Raw(io.BytesIO):
    read_to = 0

    def read(self, *args):
        body = super().read(*args)
        self.read_to = self.tell()
        return body


class FakeBucket:
    """One finished run on coarse global grids whose values are functions of the position and the lead."""

    AXES = {"0p1": (np.arange(-90, 90.5, 0.5), np.arange(0, 360, 0.5)), "0p05": (np.arange(-90, 90.25, 0.25), np.arange(0, 360, 0.25))}

    def __init__(self, cycle=CYCLE, flip=False, missing=(), unit=None):
        self.root = f"{wn.BASE}{cycle[:8]}_{cycle[8:]}hr_01_preds/predictions.zarr/"
        self.missing, self.opened = missing, []
        self.axes = {size: (lat[::-1] if flip else lat, lon) for size, (lat, lon) in self.AXES.items()}
        self.arrays = {"lead_time": array([360], [360], "hours", "int64")}
        for size, (lat, lon) in self.axes.items():
            self.arrays["lat_" + size], self.arrays["lon_" + size] = array([len(lat)], [len(lat)]), array([len(lon)], [len(lon)])
        for name, (own, size) in wn.FIELDS.items():
            shape = [len(axis) for axis in self.axes[size]]
            self.arrays[name] = array([360, *shape], [1, *shape], unit or own)
        self.cache = {}

    def list(self, prefix, delimiter="/", limit=None):
        folder = self.root[:-len("predictions.zarr/")]
        if delimiter:
            return ([folder] if folder.startswith(prefix) else []), []
        name, lead = prefix[len(self.root):].rstrip("/").split("/c/")
        return [], [] if (name, int(lead) + 1) in self.missing else [(prefix + "0/0", 1, "t")]

    def read(self, name, cap):
        return json.dumps({"consolidated_metadata": {"metadata": self.arrays}}).encode()

    def values(self, name, lead):
        lat, lon = self.axes[wn.FIELDS[name][1]]
        kind = {"mean_sea_level_pressure_mean": 101000., "total_precipitation_1hr_mean": .001, "wind_speed_10m_mean": 5.,
                "u_component_of_wind_10m_mean": 0., "v_component_of_wind_10m_mean": 4.}.get(name)
        if kind is not None:
            return np.full((len(lat), len(lon)), kind)
        base = 270. if "dewpoint" in name else 280.
        return np.broadcast_to((base + lat / 10 + lead / 100)[:, None], (len(lat), len(lon)))

    def open(self, path):
        name, chunk = path[len(self.root):].split("/c/")
        if name == "lead_time":
            values = np.arange(1, 361, dtype="<i8")
        elif name.startswith(("lat_", "lon_")):
            values = self.axes[name[4:]][name.startswith("lon_")].astype("<f4")
        else:
            lead = int(chunk.split("/")[0]) + 1
            values = self.values(name, lead).astype("<f4")
        response = type("Response", (), {"raw": Raw(zstandard.compress(values.tobytes())), "close": lambda self: None})()
        self.opened.append((name, chunk))
        return response


def static(cycle):
    lat, lon = np.arange(32.5, 39.5, 0.5), np.arange(124., 133., 0.5)
    return lat, lon, np.full((len(lat), len(lon)), 100.), np.ones((len(lat), len(lon))), "ecmwf lsm"


class CycleTests(unittest.TestCase):
    def test_recent_cycles_first_then_the_scored_ones(self):
        cycles = wn.candidate_cycles(NOW)
        self.assertEqual(cycles[:6], ["2026122300", "2026122218", "2026122212", "2026122206", "2026122200", "2026122112"])
        self.assertTrue(all(cycle[8:] in ("00", "12") for cycle in cycles[5:]))


class CollectTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.private = collector.LocalStorage(Path(folder.name))
        self.events = []

    def run_job(self, bucket, **options):
        return wn.run(bucket, self.private, STATIONS, static, now=NOW, cycles=[CYCLE], emit=self.events.append, **options)

    def pack(self):
        return wn.get_gz(self.private, r2_keys.STATE_GUEST_FORECAST("weathernext", CYCLE))

    def test_a_run_is_stored_once_with_the_other_models_units(self):
        for flip in (False, True):
            with self.subTest(flip=flip):
                self.private.delete(r2_keys.STATE_GUEST_FORECAST("weathernext", CYCLE))
                self.assertEqual(self.run_job(FakeBucket(flip=flip)), 0, self.events)
                pack = self.pack()
                series = pack["stations"]["47108"]
                self.assertEqual((pack["source"], pack["leads"][0], pack["leads"][-1]), ("gcs", 1, 360))
                # The nearest 0.05 deg point without a terrain (no height correction); the rest as every model.
                self.assertEqual((series["grid"], series["grid_0p1"]["terrain_m"]), ({"lat": 37.5, "lon": 127., "terrain_m": None}, 100.))
                self.assertEqual((series["mslp"][0], series["precip"][0]), (1010., 1.))
                # The mean speed (5) along the mean vector (0, 4).
                self.assertEqual((series["u10"][0], series["v10"][0]), (0., 5.))
                self.assertAlmostEqual(series["t2m"][0], 280 + 3.75 + .01 - 273.15, places=2)  # follows the latitude
        blob = self.private.get(r2_keys.STATE_GUEST_GRID("weathernext", CYCLE))
        stored = grid.GridSeries.decode(blob)
        self.assertEqual(len(stored.filled()), 360)
        # Behind the 0.1 deg points: temperature and dewpoint of every 0.05 deg point.
        head = stored.meta["station_head"]
        fine = np.frombuffer(blob[-len(head["lat"]) * len(head["lon"]) * 2 * 360 * 2:], "<i2").reshape(len(head["lat"]), len(head["lon"]), 2, 360)
        j, i = head["lat"].index(37.5), head["lon"].index(127.)
        scale = next(field["scale"] for field in grid.FIELDS if field["name"] == "t2m")
        for f, name in enumerate(head["fields"]):
            np.testing.assert_allclose(fine[j, i, f] * scale, series[name], atol=scale)
        again = FakeBucket()
        self.run_job(again)
        self.assertEqual(again.opened, [])

    def test_pressure_levels_are_added_to_both_files_and_nothing_else_changes(self):
        lat, lon = np.arange(32., 39.6, .25), np.arange(123.5, 133.1, .25)
        leads = [(lead, lat, lon, {"t850": np.broadcast_to((-lat / 10 - lead / 100)[:, None], (len(lat), len(lon))),
                                   "z500": np.full((len(lat), len(lon)), 5400.)}) for lead in (6, 12)]
        self.assertFalse(wn.add_upper(self.private, CYCLE, leads))      # the run is not stored yet
        self.run_job(FakeBucket())
        key = r2_keys.STATE_GUEST_GRID("weathernext", CYCLE)
        before, blob = self.pack(), self.private.get(key)
        for _ in range(2):      # a second pass changes nothing
            self.assertTrue(wn.add_upper(self.private, CYCLE, iter(leads)))
        after, series = self.pack(), grid.GridSeries.decode(self.private.get(key))
        own, old = after["stations"]["47108"], before["stations"]["47108"]
        self.assertEqual({name: own[name] for name in old}, old)
        self.assertEqual([field["name"] for field in after["fields"]], [*(field["name"] for field in before["fields"]), "t850", "z500"])
        at = own["grid_0p1"]
        self.assertEqual([k + 1 for k, value in enumerate(own["t850"]) if value is not None], [6, 12])
        self.assertAlmostEqual(own["t850"][5], -at["lat"] / 10 - .06, delta=.006)
        self.assertEqual((own["z500"][11], len(own["z500"])), (5400, 360))
        self.assertEqual(series.filled(), grid.GridSeries.decode(blob).filled())
        head = series.meta["station_head"]
        size = len(head["lat"]) * len(head["lon"]) * 2 * 360 * 2
        self.assertEqual(self.private.get(key)[-size:], blob[-size:])
        self.assertEqual(self.private.get(key)[:8], blob[:8])

    def test_a_file_from_before_the_station_head_values_gets_them_too(self):
        self.run_job(FakeBucket())
        key = r2_keys.STATE_GUEST_GRID("weathernext", CYCLE)
        series = grid.GridSeries.decode(self.private.get(key))
        series.meta["station_head"] = ["t2m", "td2m"]
        old = series.encode()
        self.private.put(key, old, cache_control="", content_type="")
        lat, lon = np.arange(32., 39.6, .25), np.arange(123.5, 133.1, .25)
        self.assertTrue(wn.add_upper(self.private, CYCLE, [(12, lat, lon, {"t850": np.full((len(lat), len(lon)), -9.)})]))
        blob = self.private.get(key)
        points = len(series.latitude) * len(series.longitude)
        header = len(json.dumps(grid.GridSeries.decode(blob).header(), ensure_ascii=False, separators=(",", ":")).encode())
        self.assertEqual(len(blob), (12 + header + 7) // 8 * 8 + points * 7 * 360 * 2)      # nothing behind the grid
        self.assertEqual(self.pack()["stations"]["47108"]["t850"][11], -9.)

    def test_an_unfinished_run_is_left_for_later_without_a_download(self):
        bucket = FakeBucket(missing={("wind_speed_10m_mean", 360)})
        self.assertEqual(self.run_job(bucket), 0)
        self.assertEqual(self.events[-1]["event"], "weathernext_waiting")
        self.assertFalse([name for name, _ in bucket.opened if name in wn.FIELDS])
        self.assertIsNone(self.pack())

    def test_another_unit_is_refused(self):
        self.assertEqual(self.run_job(FakeBucket(unit="degC")), 1)
        self.assertIsNone(self.pack())

    def test_a_dry_run_stores_nothing_and_events_carry_no_values(self):
        other = {"stations": {"47108": {name: [1.] * 360 for name in ("t2m", "td2m", "mslp", "precip", "u10", "v10")}}}
        key = r2_keys.STATE_GUEST_FORECAST("weathernext", CYCLE)
        self.private.put(key, gzip.compress(json.dumps(other).encode()), cache_control="", content_type="")
        self.run_job(FakeBucket(), dry_run=True)
        self.assertEqual(self.pack(), other)
        self.assertEqual(set(self.events[-1]), {"event", "cycle", "leads", "stations", "seconds", "gigabytes", "stored", "difference_to_openmeteo"})
        self.assertFalse(self.events[-1]["stored"])


if __name__ == "__main__":
    unittest.main()
