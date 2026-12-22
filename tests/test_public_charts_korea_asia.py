"""APIHUB ECMWF 00/12 UTC Korea maps come from the 0.1 deg asia file only (user 12-21)."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import numpy as np
from PIL import Image

from public_charts import apihub_ecmwf as apihub
from public_charts import producer, sources

CYCLE = "2026121812"


def grid(step, south=28., north=46., west=114., east=139.):
    lat = np.round(np.arange(south, north + step / 2, step), 6)
    lon = np.round(np.arange(west, east + step / 2, step), 6)
    return lat, lon


def arrays(step, *, precipitation=False, **bounds):
    lat, lon = grid(step, **bounds)
    shape = (len(lat), len(lon))
    result = {"latitude": lat, "longitude": lon, "pressure_msl": np.full(shape, 101300., np.float32),
              "terrain_height": np.zeros(shape, np.float32)}
    if precipitation:
        result["precipitation"] = np.full(shape, step, np.float32)
    return result


@mock.patch.dict(os.environ, {"ECMWF_APIHUB": "on", "KMA_APIHUB_AUTH_KEY": "TEST"})
class KoreaAsiaTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_only_apihub_ecmwf_cycles_draw_korea_from_asia(self):
        self.assertEqual(sources.korea_grid("ecmwf", CYCLE, self.root), "asia")
        self.assertIsNone(sources.korea_grid("ecmwf", "2026121806", self.root))
        self.assertIsNone(sources.korea_grid("gfs", CYCLE, self.root))
        apihub.fallback(self.root / "grib-cache", CYCLE, "test")
        self.assertEqual(sources.korea_grid("ecmwf", CYCLE, self.root), "asia", "The base alone changes its source")
        apihub._mark(self.root / "grib-cache", f"coarse-{CYCLE}", "test")
        self.assertIsNone(sources.korea_grid("ecmwf", CYCLE, self.root))
        with self.assertRaises(ValueError):
            sources.collect("gfs", CYCLE, 252, self.root, grid="asia")

    def test_collect_reads_the_asia_grid_into_its_own_cache(self):
        lat, lon = apihub.axes("asia")
        shape = (len(lat), len(lon))
        calls = []

        def fetch(provider, cycle, hour, wanted):
            calls.append((provider.apihub, hour, frozenset(wanted)))
            return {key: sources.Decoded(np.full(shape, 1., np.float32), lat, lon, {}) for key in wanted}

        with mock.patch.object(sources.Provider, "fetch", fetch):
            result, meta, _ = sources.collect("ecmwf", CYCLE, 252, self.root, include_precipitation=False,
                                              upper_level=300, grid="asia")
        self.assertEqual({grid for grid, _, _ in calls}, {"asia"})
        self.assertEqual(result["pressure_msl"].shape, shape)
        self.assertEqual(meta["grid_degrees"], .1)
        directory = self.root / "fields" / CYCLE / "ecmwf" / "252"
        self.assertTrue((directory / "fields-asia.npz").exists())
        self.assertFalse((directory / "fields.npz").exists())
        self.assertEqual(list(directory.glob("*.tmp")), [])

    def test_korea_fields_are_the_asia_file_not_the_base(self):
        base = arrays(.25, south=0., north=85., west=20., east=220., precipitation=True)
        asia = arrays(.1, precipitation=True)
        with mock.patch.object(producer, "collect", return_value=(asia, {}, {})) as collect:
            korea = producer.korea_fields("ecmwf", CYCLE, 252, self.root, base, include_precipitation=True)
        self.assertEqual(collect.call_args.kwargs["grid"], "asia")
        self.assertTrue(collect.call_args.kwargs["include_precipitation"])
        self.assertAlmostEqual(float(np.diff(korea["latitude"])[0]), .1)
        self.assertEqual((korea["latitude"][0], korea["latitude"][-1]), (29., 45.))
        self.assertEqual((korea["longitude"][0], korea["longitude"][-1]), (115., 138.))
        np.testing.assert_allclose(korea["precipitation"], .1)
        with mock.patch.object(producer, "collect") as collect:
            gfs = producer.korea_fields("gfs", CYCLE, 252, self.root, base)
        collect.assert_not_called()
        self.assertAlmostEqual(float(np.diff(gfs["latitude"])[0]), .25)

    def test_upper_air_korea_charts_draw_the_asia_grid(self):
        base = arrays(.25, south=0., north=85., west=20., east=220.)
        asia = arrays(.1)
        drawn = []

        def collect(model, cycle, hour, root, **kwargs):
            return (asia if kwargs.get("grid") == "asia" else base), {}, {}

        def render(selected, cycle, hour, product, domain, *args, **kwargs):
            drawn.append((product, domain, round(float(np.diff(selected["latitude"])[0]), 3)))
            return Image.new("RGB", (8, 8))

        with mock.patch.object(producer, "collect", collect), mock.patch.object(producer, "render", render), \
                mock.patch.object(producer, "encode"), \
                mock.patch.object(producer.policy, "products", return_value=("gph500", "wnd850")), \
                mock.patch.object(producer, "display_fields", lambda selected, *a, **k: selected), \
                mock.patch.object(producer, "closed_contour_predicate", return_value=None):
            result = producer.produce_lead("ecmwf", CYCLE, 252, self.root, set(), lambda *a, **k: None,
                                           with_surface=False)
        self.assertEqual(result["pending_reason"], producer.policy.SURFACE_LOADING)
        self.assertEqual(drawn, [("gph500", "asia", .25), ("wnd850", "asia", .25),
                                 ("gph500", "hkor", .1), ("wnd850", "hkor", .1)])

    def test_winter_set_reads_mslp_rain_and_levels_from_the_asia_file(self):
        base = arrays(.25, south=0., north=85., west=20., east=220., precipitation=True)
        asia = arrays(.1, precipitation=True)
        seen = {}

        def winter(extra, selected, hour, interval, *, cumulative):
            seen["step"] = round(float(np.diff(selected["latitude"])[0]), 3)
            seen["rain"] = round(float(selected["precipitation"][0, 0]), 3)
            return selected, {}

        with mock.patch.object(producer, "collect", return_value=(asia, {}, {})), \
                mock.patch.object(producer, "winter_fields", winter), \
                mock.patch.object(producer.policy, "winter", return_value=True):
            producer.prepare_diagnostic("ecmwf", CYCLE, 252, self.root, base, None, None, cumulative=False)
        self.assertEqual(seen, {"step": .1, "rain": .1})


if __name__ == "__main__":
    unittest.main()
