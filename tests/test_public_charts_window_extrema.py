import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cartopy.crs as ccrs
import numpy as np
from matplotlib.axes import Axes

from public_charts import chart_style as S, plotter as P, policy
from public_charts.window_extrema import MAP_GRIDS, window_extrema

NEW, OLD = S.WINDOW_RULES_CUTOVER, "2026123012"


def grid(domain, step=.25):
    south, north, west, east = S.GRID_BOUNDS[domain]
    return np.arange(south, north+step/2, step), np.arange(west, east+step/2, step)


def bump(latitude, longitude, lat, lon, size, width):
    far = P.great_circle_km(latitude[:, None], longitude[None, :], lat, lon)
    return size*np.exp(-(far/width)**2)


class WindowExtremaTest(unittest.TestCase):
    def setUp(self):
        self.projection = {domain: P.map_projection(S.map_spec(domain, NEW, S.PUBLIC_PROFILE)) for domain in MAP_GRIDS}

    def find(self, value, latitude, longitude, domain="hkor", kind="pressure", high=False, mask=None):
        return window_extrema(value, latitude, longitude, self.projection[domain], domain, S.WINDOW_RULES[domain][kind], high, mask)

    def test_a_weak_low_counts_like_a_deep_one(self):
        latitude, longitude = grid("hkor")
        value = 1015-bump(latitude, longitude, 38.5, 131, 12, 150)-bump(latitude, longitude, 34, 123, .3, 80)
        found = self.find(value, latitude, longitude)
        places = [(latitude[row], longitude[column]) for row, column, _ in found]
        for lat, lon in ((38.5, 131), (34, 123)):
            self.assertTrue(any(abs(a-lat) <= .3 and abs(b-lon) <= .3 for a, b in places), (lat, lon, places))
        self.assertAlmostEqual(found[0][2], value.min(), places=6)

    def test_only_the_stronger_of_two_inside_one_window(self):
        latitude, longitude = grid("hkor")
        near = 1015-bump(latitude, longitude, 37, 126, 5, 40)-bump(latitude, longitude, 37, 127.2, 4, 40)
        far = 1015-bump(latitude, longitude, 37, 126, 5, 40)-bump(latitude, longitude, 37, 129, 4, 40)
        def deep(value):
            return [item for item in self.find(value, latitude, longitude) if item[2] < 1013]
        self.assertEqual((len(deep(near)), len(deep(far))), (1, 2))

    def test_the_order_and_spacing_of_the_model_grid_do_not_matter(self):
        latitude, longitude = grid("asia", .5)
        value = (1010+bump(latitude, longitude, 45, 100, 20, 700)-bump(latitude, longitude, 40, 175, 25, 600)
                 + 4*np.sin(np.deg2rad(5*latitude))[:, None]*np.cos(np.deg2rad(6*longitude))[None, :])
        for high in (True, False):
            first = {(latitude[r], longitude[c]) for r, c, _ in self.find(value, latitude, longitude, "asia", high=high)}
            turned = {(latitude[::-1][r], longitude[c]) for r, c, _ in
                      self.find(value[::-1], latitude[::-1], longitude, "asia", high=high)}
            self.assertEqual(first, turned)
            self.assertTrue(any(abs(a-(45 if high else 40)) <= 1.5 and abs(b-(100 if high else 175)) <= 2 for a, b in first), first)
        # GFS's surface grid has uneven latitudes.
        uneven = latitude+.05*np.sin(latitude)
        self.assertTrue(self.find(value, uneven, longitude, "asia", high=True))

    def test_a_flat_field_and_masked_points(self):
        latitude, longitude = grid("hkor")
        flat = np.zeros((len(latitude), len(longitude)))
        self.assertEqual(self.find(flat, latitude, longitude, kind="precipitation", high=True), [])
        self.assertEqual(self.find(flat, latitude, longitude), [])
        value = 1015-bump(latitude, longitude, 38.5, 131, 12, 100)
        mask = value > 1010
        for row, column, _ in self.find(value, latitude, longitude, mask=mask):
            self.assertTrue(mask[row, column])
        self.assertEqual(self.find(value, latitude, longitude, mask=np.zeros(value.shape, dtype=bool)), [])

    def test_the_window_ends_at_the_map_and_its_rim_is_never_marked(self):
        latitude, longitude = grid("hkor")
        step, left, top, columns, rows = MAP_GRIDS["hkor"]
        x, y = self.projection["hkor"].transform_points(ccrs.PlateCarree(), *np.meshgrid(longitude, latitude))[..., :2].transpose(2, 0, 1)
        # Falling towards a low 40 km inside the western frame, and towards one 100 km outside it.
        for offset, expected in ((40000., 1), (-100000., 0)):
            value = np.hypot(x-(left+offset), y)/1e5
            self.assertEqual(len([item for item in self.find(value, latitude, longitude) if item[2] < 2]), expected)

    def test_the_number_is_the_models_own_value(self):
        latitude, longitude = grid("hkor", .1)
        rain = bump(latitude, longitude, 36.03, 128.07, 30, 15)
        (row, column, actual), = [item for item in self.find(rain, latitude, longitude, kind="precipitation", high=True)]
        self.assertEqual(actual, rain[row, column])
        self.assertEqual(actual, rain.max())

    def test_a_typhoon_beside_a_deeper_low_keeps_its_mark(self):
        latitude, longitude = grid("asia")
        def lows(*items, step=1, mask=None):
            value = 1010.-sum(bump(latitude, longitude, *item) for item in items)
            value = value[::step]
            axis = latitude[::step]
            return [(axis[r], longitude[c], round(v, 1)) for r, c, v in
                    self.find(value, axis, longitude, "asia", mask=None if mask is None else mask[::step])]
        deep, typhoon = (22, 130, 60, 150), (22, 136, 35, 120)
        for step in (1, -1):
            found = lows(deep, typhoon, step=step)
            for lat, lon, size, _ in (deep, typhoon):
                self.assertEqual([v for a, b, v in found if (a, b) == (lat, lon)], [1010.-size], found)
        # One mark for one typhoon; none for a shallow low, a broad one, one far north or one beside missing data.
        self.assertEqual(len([1 for a, b, _ in lows(typhoon) if abs(a-22) < 3 and abs(b-136) < 3]), 1)
        for other in ((22, 136, 4, 120), (22, 136, 35, 1200)):
            self.assertFalse([1 for a, b, _ in lows(deep, other) if (a, b) == other[:2]], other)
        self.assertFalse([1 for a, b, _ in lows((50, 130, 60, 150), (50, 137, 35, 120)) if (a, b) == (50, 137)])
        inland = lows((40, 95, 60, 150), (40, 101, 35, 120)), lows((18, 85, 60, 150), (18, 91, 35, 120))
        self.assertEqual([len([1 for a, b, _ in found if (a, b) in ((40, 101), (18, 91))]) for found in inland], [0, 1])
        hole = np.ones((len(latitude), len(longitude)), dtype=bool)
        hole[(latitude > 24) & (latitude < 25.5)] = False
        self.assertFalse([1 for a, b, _ in lows(deep, typhoon, mask=hole) if (a, b) == (22, 136)])
        self.assertNotIn("closed_low", S.WINDOW_RULES["hkor"]["pressure"])

    def test_whole_cycles_change_at_the_cutover(self):
        self.assertIsNone(S.window_rule("asia", "pressure", OLD))
        self.assertIsNone(S.window_rule("asia", "pressure", NEW, "internal"))
        self.assertEqual(S.window_rule("asia", "pressure", NEW)["cells"], 17)
        self.assertIsNone(S.window_rule("hkor", "precipitable_water", NEW))
        for product in ("surfce", "gph500"):
            self.assertEqual(policy.render_version(NEW, "gfs", product, "asia")-policy.render_version(OLD, "gfs", product, "asia"),
                             policy.WINDOW_RULES_RENDER_STEP)

    def test_the_korea_map_has_a_window_for_each_model_and_a_limit(self):
        after, before = S.KOREA_LETTERS_CUTOVER, NEW
        cells = {model: tuple(S.window_rule("hkor", kind, after, model=model)["cells"] for kind in ("pressure", "height", "temperature"))
                 for model in ("ecmwf", "ecmwf01", "icon", "gfs", "aigfs", "aifs", None)}
        self.assertEqual(cells, {"ecmwf": (4, 4, 4), "ecmwf01": (4, 4, 4), "icon": (4, 4, 4), "gfs": (5, 5, 4), "aigfs": (6, 6, 5),
                                 "aifs": (3, 3, 2), None: (4, 4, 4)})
        self.assertIs(S.window_rule("hkor", "pressure", before, model="aigfs"), S.WINDOW_RULES["hkor"]["pressure"])
        for domain, kind in (("asia", "pressure"), ("asia", "temperature"), ("hkor", "wind"), ("hkor", "vorticity"), ("hkor", "precipitation")):
            self.assertIs(S.window_rule(domain, kind, after, model="aigfs"), S.WINDOW_RULES[domain][kind])
        # The charts of the first cycle that were there before the merge stay; from the next cycle the version is a new one.
        version = lambda cycle, domain: policy.render_version(cycle, "gfs", "gph700", domain)
        self.assertEqual(version(after, "hkor"), version(before, "hkor"))
        self.assertEqual(version(policy.KOREA_LETTERS_VERSION_CUTOVER, "hkor")-version(after, "hkor"), policy.KOREA_LETTERS_RENDER_STEP)
        self.assertEqual(version(policy.KOREA_LETTERS_VERSION_CUTOVER, "asia"), version(before, "asia"))

    def test_a_crowded_korea_map_is_drawn_with_a_wider_window(self):
        latitude, longitude = grid("hkor")
        rows, columns = np.meshgrid(latitude, longitude, indexing="ij")
        crowded = 101500+200*np.sin(rows*2.6)*np.cos(columns*2.1)+20*(rows-37)
        quiet = 101500+900*np.sin((rows-30)*.35)*np.cos((columns-126)*.3)
        def letters(value, cycle):
            arrays = {"latitude": latitude, "longitude": longitude, "pressure_msl": value,
                      "total_precipitation_3h": np.zeros_like(value), "total_precipitation_12h": np.zeros_like(value)}
            for level, height in ((850, 1450), (925, 750)):
                arrays[f"geopotential_{level}"], arrays[f"temperature_{level}"] = np.full_like(value, height*9.80665), np.full_like(value, 270.)
            seen, annotate = [], Axes.annotate
            def record(axes, text, *args, **options):
                if str(options.get("gid", "")).startswith("center-pressure"):
                    seen.append(text)
                return annotate(axes, text, *args, **options)
            with mock.patch.object(Axes, "annotate", record), tempfile.TemporaryDirectory() as folder:
                P.render(arrays, cycle, 24, "surfce", "hkor", Path(folder)/"map.png", profile=S.PUBLIC_PROFILE, model_id="gfs")
            return len(seen)//2
        self.assertGreater(letters(crowded, NEW), S.KOREA_LETTERS_LIMIT)
        self.assertTrue(0 < letters(crowded, S.KOREA_LETTERS_CUTOVER) <= S.KOREA_LETTERS_LIMIT)
        self.assertTrue(0 < letters(quiet, S.KOREA_LETTERS_CUTOVER) <= S.KOREA_LETTERS_LIMIT)


if __name__ == "__main__":
    unittest.main()
