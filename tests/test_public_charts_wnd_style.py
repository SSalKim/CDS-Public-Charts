"""KMA look of the stream line and isotach (wnd) charts."""
import unittest
from unittest.mock import patch

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from cartopy.mpl.geoaxes import GeoAxes
from matplotlib.colors import to_hex

from public_charts import plotter
from public_charts.chart_style import (PUBLIC_PROFILE, STREAM_DENSITY, stream_isotach_bold_levels,
                                      stream_isotach_levels)


def render_wnd(product, domain):
    latitude, longitude = np.linspace(10, 60, 101), np.linspace(95, 160, 131)
    x, y = np.meshgrid(longitude, latitude)
    level = int(product[-3:])
    # A strong jet core south-west of Korea and a calm pocket to its north-east.
    jet = 30*np.exp(-((x-124)**2+(y-33)**2)/8)
    calm = np.exp(-((x-131)**2+(y-39)**2)/6)
    arrays = {"latitude": latitude, "longitude": longitude,
              f"wind_u_{level}": (8+jet)*(1-calm), f"wind_v_{level}": (6+.5*jet)*(1-calm)}
    figures = []
    close = plotter.plt.close
    def keep(figure=None):
        figures.append(figure)
    with patch.object(GeoAxes, "add_feature"), \
         patch.object(plotter, "korean_admin_boundaries", return_value=[]), \
         patch.object(plotter.plt, "close", new=keep):
        plotter.render(arrays, "2026120500", 6, product, domain, None,
                       profile=PUBLIC_PROFILE, return_frame=True)
    try:
        return figures[0].axes[0]
    finally:
        for figure in figures:
            close(figure)


class WndStyleTests(unittest.TestCase):
    def test_bold_isotachs_start_at_the_shading_threshold(self):
        self.assertEqual(stream_isotach_bold_levels(stream_isotach_levels("hkor", 925), 925)[:3], (25, 50, 75))
        self.assertEqual(stream_isotach_bold_levels(stream_isotach_levels("asia", 850), 850)[:3], (25, 50, 75))
        self.assertEqual(stream_isotach_bold_levels(stream_isotach_levels("asia", 200), 200), (50, 150, 250))

    def test_isotach_widths_maxima_red_minima_blue_and_larger_arrows(self):
        ax = render_wnd("wnd925", "hkor")
        contours = next(artist for artist in ax.collections if artist.get_gid() == "stream-isotach-contours")
        widths = dict(zip(contours.levels, contours.get_linewidths()))
        self.assertGreater(widths[25], widths[20])
        self.assertGreater(widths[50], widths[45])
        self.assertEqual(widths[30], widths[45])
        streams = next(artist for artist in ax.collections if artist.get_gid() == "streamlines")
        self.assertTrue(contours.labelTexts)
        for label in contours.labelTexts:
            self.assertLess(label.get_zorder(), streams.get_zorder())
        extremes = [text for text in ax.texts if text.get_gid() == "wind-extreme"]
        colors = {to_hex(text.get_color()) for text in extremes}
        self.assertIn("#ff0000", colors)
        self.assertIn("#0000ff", colors)
        for text in extremes:
            value = float(text.get_text())
            self.assertEqual(to_hex(text.get_color()), "#ff0000" if value > 20 else "#0000ff")
        arrows = [patch for patch in ax.patches if patch.get_gid() == "stream-direction-arrow"]
        self.assertTrue(arrows)
        self.assertEqual(arrows[0].get_mutation_scale(), plotter.STREAM_ARROW_SCALE)
        self.assertEqual(plotter.STREAM_ARROW_SCALE, 10)

    def test_heads_are_thinned_where_lines_bundle_but_kept_on_spread_lines(self):
        figure = plt.figure(figsize=(8, 4), dpi=100)
        try:
            ax = figure.add_axes((0, 0, 1, 1))
            ax.set_xlim(0, 800)
            ax.set_ylim(0, 400)
            x = np.linspace(0, 800, 400)
            bundle = [np.column_stack((x, 100+2*number+0*x)) for number in range(10)]
            spread = [np.column_stack((x, 200+30*number+0*x)) for number in range(5)]
            arrows = plotter.stream_direction_arrows(ax, bundle+spread)
            heights = [np.mean(ax.transData.inverted().transform(
                arrow.get_path().vertices)[:, 1]) for arrow in arrows]
            # Inside the bundle no head is drawn; its two edge lines may still carry a few.
            self.assertFalse([height for height in heights if 101 < height < 117])
            self.assertGreaterEqual(len([height for height in heights if height > 150]), 10)
        finally:
            plt.close(figure)

    def test_asia_draws_more_streamlines_than_before(self):
        self.assertEqual(STREAM_DENSITY["hkor"], 1.35)
        self.assertGreater(STREAM_DENSITY["asia"], STREAM_DENSITY["hkor"])


if __name__ == "__main__":
    unittest.main()
