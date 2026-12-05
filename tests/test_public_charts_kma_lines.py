"""Line colours, weights and palettes matched to KMA's own KIM/UM charts."""
import unittest
from unittest.mock import patch

import matplotlib
matplotlib.use("Agg")
import numpy as np
from cartopy.mpl.geoaxes import GeoAxes
from matplotlib.colors import to_hex

from public_charts import plotter, producer
from public_charts.chart_style import (BARB_LENGTH, BARB_SPACING, LABEL_MIN_LENGTH, ISOBAR_THIN_ASIA, KMA_BLACK, KMA_BLUE, KMA_RED,
                                       LINE_THICK, LINE_THIN, PUBLIC_PROFILE, VORT_COLORS, VORT_LABEL_SPACING,
                                       VORT_LEVELS, surface_steps, vorticity_smoothing_km)


def render(product, domain, **options):
    latitude, longitude = np.linspace(10, 60, 101), np.linspace(95, 160, 131)
    x, y = np.meshgrid(longitude, latitude)
    level = int(product[-3:])
    arrays = {"latitude": latitude, "longitude": longitude,
              f"geopotential_{level}": (5500+9*y)*9.80665,
              f"temperature_{level}": 273.15-30+.5*y+np.sin(x/3),
              f"wind_u_{level}": 20*np.sin(y/4)+0*x, f"wind_v_{level}": 15*np.cos(x/5)+0*y,
              f"specific_humidity_{level}": .003+0*x}
    figures = []
    close = plotter.plt.close
    with patch.object(GeoAxes, "add_feature"), \
         patch.object(plotter, "korean_admin_boundaries", return_value=[]), \
         patch.object(plotter.plt, "close", new=figures.append):
        plotter.render(arrays, "2026120500", 12, product, domain, None, profile=PUBLIC_PROFILE, return_frame=True, **options)
    try:
        return figures[0].axes[0]
    finally:
        for figure in figures:
            close(figure)


class KmaLineTests(unittest.TestCase):
    def contours(self, ax, gid):
        return next(artist for artist in ax.collections if artist.get_gid() == gid)

    def test_500hpa_lines_use_kma_colours_and_one_or_two_pixel_weights(self):
        ax = render("gph500", "hkor")
        heights = self.contours(ax, "height-contours")
        self.assertEqual({to_hex(color) for color in heights.get_edgecolor()}, {KMA_BLUE})
        self.assertEqual(set(np.round(heights.get_linewidths(), 3)), {LINE_THIN, LINE_THICK})
        temperatures = self.contours(ax, "temperature-contours")
        self.assertEqual({to_hex(color) for color in temperatures.get_edgecolor()}, {KMA_RED})
        vorticity = self.contours(ax, "vorticity-contours")
        self.assertEqual({to_hex(color) for color in vorticity.get_edgecolor()}, {KMA_BLACK})
        self.assertGreaterEqual(min(vorticity.levels), 0)

    def test_vorticity_labels_keep_their_distance(self):
        ax = render("gph500", "asia")
        vorticity = self.contours(ax, "vorticity-contours")
        points = np.array([ax.transData.transform(text.get_position()) for text in vorticity.labelTexts])
        for number, point in enumerate(points):
            for other in points[number+1:]:
                self.assertGreaterEqual(np.hypot(*(point-other)), VORT_LABEL_SPACING["asia"])

    def test_barbs_are_ten_and_twenty_percent_larger_and_spaced_apart(self):
        self.assertAlmostEqual(BARB_LENGTH["hkor"], 4.4*1.1)
        self.assertAlmostEqual(BARB_LENGTH["asia"], 4.4*1.2)
        self.assertEqual(BARB_SPACING["hkor"], (.35, .6))
        self.assertEqual(BARB_SPACING["asia"], (2.4, 2.4))

    def test_barbs_sit_in_straight_image_rows_whatever_the_grid(self):
        ax = render("gph700", "hkor", physical_barb_spacing=True)
        barbs = next(artist for artist in ax.collections if artist.get_gid() == "wind-barbs")
        lonlat = barbs.get_offsets()
        projected = ax.projection.transform_points(plotter.ccrs.PlateCarree(), lonlat[:, 0], lonlat[:, 1])
        rows = np.unique(np.round(projected[:, 1]))
        step = .35*np.pi*6371229/180
        self.assertTrue(np.allclose(np.diff(rows), step, atol=2))

    def test_asia_thin_isobars_sit_between_the_old_and_kma_weights(self):
        self.assertLess(.42, ISOBAR_THIN_ASIA)
        self.assertLess(ISOBAR_THIN_ASIA, LINE_THIN)

    def test_labels_sit_only_on_lines_long_enough_to_carry_them(self):
        ax = render("gph500", "hkor")
        heights = self.contours(ax, "height-contours")
        self.assertTrue(heights.labelTexts)
        segments = [ax.transData.transform(segment) for level in heights.allsegs for segment in level if len(segment) > 1]
        for text in heights.labelTexts:
            point = ax.transData.transform(text.get_position())
            host = min(segments, key=lambda segment: np.min(np.hypot(*(segment-point).T)))
            self.assertGreaterEqual(np.sum(np.hypot(*np.diff(host, axis=0).T)), LABEL_MIN_LENGTH["hkor"]-30)

    def test_asia_vorticity_is_smoothed_like_kmas_um_chart(self):
        self.assertEqual(vorticity_smoothing_km("asia", "gfs"), 60)
        self.assertEqual(vorticity_smoothing_km("asia", "ukmo"), 60)
        self.assertEqual(vorticity_smoothing_km("asia", "aifs"), 40)
        self.assertIsNone(vorticity_smoothing_km("hkor", "gfs"))
        widths = []
        real = plotter.contour_sigma
        def record(latitude, longitude, km, center):
            widths.append(km)
            return real(latitude, longitude, km, center)
        with patch.object(plotter, "contour_sigma", side_effect=record):
            render("gph500", "asia", model_id="aifs")
        self.assertIn(40, widths)

    def test_vorticity_palette_is_kmas_and_kept_through_palette_quantization(self):
        self.assertEqual(len(VORT_COLORS), len(VORT_LEVELS)-1)
        self.assertEqual((VORT_COLORS[0], VORT_COLORS[-1]), ("#ffff9b", "#cd0000"))
        for colour in (*VORT_COLORS, KMA_RED, KMA_BLUE, KMA_BLACK):
            self.assertIn(int(colour[1:], 16), producer.STYLE_KEYS)

    def test_isobars_are_numbered_every_other_line_like_kma(self):
        self.assertEqual(surface_steps("asia", PUBLIC_PROFILE)["label"], 4)
        self.assertEqual(surface_steps("hkor", PUBLIC_PROFILE)["label"], 2)


if __name__ == "__main__":
    unittest.main()
