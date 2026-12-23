"""The faster drawing helpers must return exactly what the calls they replace return."""
import unittest

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.backends.backend_agg import RendererAgg
from matplotlib.font_manager import FontProperties
from matplotlib.textpath import TextPath
from PIL import Image
from scipy.ndimage import gaussian_filter

from public_charts import fast_paths, plotter
from public_charts.chart_style import PUBLIC_PROFILE, map_spec


class FastPathTests(unittest.TestCase):
    def setUp(self):
        self.random = np.random.default_rng(20261221)

    def test_smoothing_matches_scipy(self):
        field = self.random.normal(280, 12, (61, 97))
        for value in (field, field.astype("float32"), field.T, np.asfortranarray(field), field[::-1, ::2]):
            for sigma in (.8, 3, (2.7, 5.1), (0, 2), (2, 0), 0):
                for mode in ("reflect", "nearest"):
                    expected = gaussian_filter(value, sigma, mode=mode)
                    actual = fast_paths.smooth(value, sigma, mode=mode)
                    self.assertEqual(actual.dtype, expected.dtype)
                    np.testing.assert_array_equal(actual, expected)
        counts = self.random.integers(0, 50, (30, 40))
        np.testing.assert_array_equal(fast_paths.smooth(counts, 2, output=float),
                                      gaussian_filter(counts, 2, output=float))

    def test_smoothing_never_returns_the_input_itself(self):
        field = self.random.normal(size=(20, 20))
        self.assertFalse(np.shares_memory(fast_paths.smooth(field, 0), field))

    def test_smoothing_keeps_gaps_where_scipy_does(self):
        field = self.random.normal(size=(40, 50))
        field[7, 9] = np.nan
        np.testing.assert_array_equal(fast_paths.smooth(field, 1.5), gaussian_filter(field, 1.5))

    def test_glyph_extents_match_matplotlib(self):
        for text in ("2026.12.21.(MON) 12UTC", "850hPa Temp, Wind", "SOQC@&g8", "-", "ØÅ기온"):
            for size in (6.5, 11, 23.7):
                path = TextPath((3, -2), text, size=size, prop=FontProperties(family="DejaVu Sans"))
                np.testing.assert_array_equal(fast_paths.path_extents(path).get_points(),
                                              path.get_extents().get_points())

    def test_nearest_contour_matches_matplotlib_while_labels_replace_paths(self):
        figure, axes = plt.subplots(figsize=(6, 5), dpi=120)
        try:
            y, x = np.mgrid[0:6:60j, 0:7:70j]
            lines = axes.contour(x, y, np.sin(x) * np.cos(y) + .2 * x, levels=np.linspace(-1, 2, 9))
            lines.rightside_up = True  # clabel sets it
            indices = [1, 2, 4, 5, 7]
            search = fast_paths.NearestContour(lines, indices)
            box = axes.get_window_extent()
            for number, point in enumerate(self.random.uniform((box.x0, box.y0), (box.x1, box.y1), (60, 2))):
                expected = lines._find_nearest_contour(point, indices)
                actual = search.find(point)
                self.assertEqual(actual[:2], expected[:2])
                np.testing.assert_array_equal(actual[2], expected[2])
                if number % 5 == 0:
                    _, path = lines._split_path_and_get_label_rotation(lines._paths[expected[0]], expected[1],
                                                                       expected[2], 20, 2)
                    lines._paths[expected[0]] = path
        finally:
            plt.close(figure)

    def test_palette_matches_pillow(self):
        for trial in range(60):
            span = int(self.random.choice([4, 16, 64, 256]))
            keys = np.unique(self.random.integers(0, span, (int(self.random.integers(3, 6000)), 3)) @ [65536, 256, 1])
            colours = np.stack([keys >> 16, keys >> 8 & 255, keys & 255], axis=1)
            colours = colours[self.random.permutation(len(colours))]
            weights = self.random.integers(1, 40, len(colours))
            size = int(self.random.integers(1, 200))
            image = Image.fromarray(np.repeat(colours, weights, axis=0).reshape(1, -1, 3).astype(np.uint8))
            pillow = image.quantize(size, method=Image.Quantize.MAXCOVERAGE, dither=Image.Dither.NONE)
            expected = np.asarray(pillow.getpalette()[:3 * size]).reshape(-1, 3)
            actual = fast_paths.spread_colours(colours, weights, size)
            np.testing.assert_array_equal(actual[:len(expected)], expected, f"trial {trial}")

    def test_shared_text_sizes_match_each_renderer(self):
        for dpi in (100, 160):
            renderer = RendererAgg(300, 200, dpi)
            for text in ("1016", "-12", "H", "850hPa"):
                for size in (7.7, 10.5):
                    font = FontProperties(size=size, weight="bold")
                    self.assertEqual(plotter._shared_text_metrics(renderer, text, font, False, dpi),
                                     renderer.get_text_width_height_descent(text, font, False))


class SharedGridTests(unittest.TestCase):
    def test_the_contour_window_keeps_every_point_near_the_map(self):
        for domain in ("asia", "hkor"):
            spec = map_spec(domain, "2026122112", PUBLIC_PROFILE)
            latitude, longitude = np.arange(80, -10.1, -1.), np.arange(60., 200.1, 1.)
            grid = plotter.projected_grid(plotter.map_projection(spec), spec, .04, latitude, longitude)
            outside = np.ones(grid["visible"].shape, dtype=bool)
            outside[grid["window"]] = False
            self.assertFalse((outside & grid["visible"]).any())
            self.assertTrue(outside.any())
            again = plotter.projected_grid(plotter.map_projection(spec), spec, .04, latitude.copy(), longitude.copy())
            self.assertIs(again, grid)
            shifted = plotter.projected_grid(plotter.map_projection(spec), spec, .04, latitude + .25, longitude)
            self.assertIsNot(shifted, grid)

    def test_cached_extremes_match_a_fresh_search(self):
        random = np.random.default_rng(5)
        latitude, longitude = np.arange(60, 9.9, -.5), np.arange(90., 160.1, .5)
        field = gaussian_filter(random.normal(size=(len(latitude), len(longitude))), 6) * 500 + 1010
        cache = {}
        for high in (True, False):
            for prominence in (1., .5):
                for radius in (300, 600):
                    arguments = (field, latitude, longitude, radius, prominence, high)
                    self.assertEqual(plotter.extrema_candidates(*arguments, smooth_km=60, cache=cache),
                                     plotter.extrema_candidates(*arguments, smooth_km=60))


if __name__ == "__main__":
    unittest.main()
