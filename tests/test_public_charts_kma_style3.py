"""Third KMA refinement (thinner ordinary lines, denser labels and Korea streamlines) and faster streamlines."""
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import matplotlib
matplotlib.use("Agg")
import numpy as np
from cartopy.mpl.geoaxes import GeoAxes

from public_charts import plotter, streamlines
from public_charts.chart_style import (KMA_STYLE3_CUTOVER, LINE_THIN, PUBLIC_PROFILE, THIN_LINE_SCALE,
                                       UPPER_JET_CENTER_COLORS, kma_style3_enabled)


def render(product, domain, cycle):
    latitude, longitude = np.linspace(10, 60, 101), np.linspace(95, 160, 131)
    x, y = np.meshgrid(longitude, latitude)
    level = int(product[-3:])
    arrays = {"latitude": latitude, "longitude": longitude,
              f"geopotential_{level}": (5500+9*y+30*np.sin(x/4))*9.80665,
              f"temperature_{level}": 273.15-30+.5*y+np.sin(x/3),
              f"wind_u_{level}": 20*np.sin(y/4)+0*x, f"wind_v_{level}": 15*np.cos(x/5)+0*y,
              f"specific_humidity_{level}": .003+0*x}
    figures = []
    close = plotter.plt.close
    with patch.object(GeoAxes, "add_feature"), \
         patch.object(plotter, "korean_admin_boundaries", return_value=[]), \
         patch.object(plotter.plt, "close", new=figures.append):
        plotter.render(arrays, cycle, 12, product, domain, None, profile=PUBLIC_PROFILE, return_frame=True)
    return figures[0], close


def previous_cycle(cycle):
    return (datetime.strptime(cycle, "%Y%m%d%H") - timedelta(hours=6)).strftime("%Y%m%d%H")


class Style3Tests(unittest.TestCase):
    def test_cutover_is_by_whole_cycle_and_public_only(self):
        before = previous_cycle(KMA_STYLE3_CUTOVER)
        self.assertFalse(kma_style3_enabled(before))
        self.assertTrue(kma_style3_enabled(KMA_STYLE3_CUTOVER))
        self.assertFalse(kma_style3_enabled(KMA_STYLE3_CUTOVER, None))
        self.assertEqual(UPPER_JET_CENTER_COLORS, {"W": "#8b0000", "L": "red"})

    def test_ordinary_lines_thinner_and_long_lines_carry_more_labels(self):
        results = {}
        for cycle in (previous_cycle(KMA_STYLE3_CUTOVER), KMA_STYLE3_CUTOVER):
            figure, close = render("gph500", "hkor", cycle)
            try:
                ax = figure.axes[0]
                heights = next(a for a in ax.collections if a.get_gid() == "height-contours")
                results[cycle] = (round(float(min(heights.get_linewidths())), 4), len(heights.labelTexts))
            finally:
                close(figure)
        (old_width, old_labels), (new_width, new_labels) = results.values()
        self.assertAlmostEqual(old_width, LINE_THIN, places=3)
        self.assertAlmostEqual(new_width, LINE_THIN*THIN_LINE_SCALE, places=3)
        self.assertGreater(new_labels, old_labels)


class FastStreamlineTests(unittest.TestCase):
    def test_seed_batches_do_not_change_the_lines(self):
        x = np.linspace(-1, 1, 120)
        y = np.linspace(-1, 1, 100)
        gx, gy = np.meshgrid(x, y)
        u, v = -gy + .4*np.sin(3*gx), gx + .3*np.cos(2*gy)
        results = []
        for batches in (1, 2, 5):
            with patch.object(streamlines, "SEED_BATCHES", batches):
                results.append(streamlines.streamlines(x, y, u, v, density=1.4, minlength=.08, maxlength=8,
                                                       step_scale=.25))
        for other in results[1:]:
            self.assertEqual(len(other), len(results[0]))
            for a, b in zip(results[0], other):
                np.testing.assert_array_equal(a, b)


if __name__ == "__main__":
    unittest.main()
