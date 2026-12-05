"""Public charts on KMA's own KIM canvas: image size, map frame, extent, header and footer."""
import unittest
from unittest.mock import patch

import matplotlib
matplotlib.use("Agg")
import numpy as np
from cartopy.mpl.geoaxes import GeoAxes

from public_charts import plotter
from public_charts.chart_style import (ASIA_KIM_MAP, KOREA_KIM_MAP, KIM_LAYOUT, PUBLIC_PROFILE, kim_layout,
                                       public_image_size, winter_composite_size)
from public_charts.remote import image_size


def render(product, domain, panel=False, hour=12, cycle="2026120518"):
    latitude, longitude = np.linspace(10, 60, 101), np.linspace(95, 160, 131)
    x, y = np.meshgrid(longitude, latitude)
    level = int(product[-3:]) if product[-3:].isdigit() else 500
    arrays = {"latitude": latitude, "longitude": longitude,
              f"geopotential_{level}": (5500+9*y)*9.80665, f"temperature_{level}": 273.15-30+.5*y+np.sin(x/3),
              f"wind_u_{level}": 20*np.sin(y/4)+0*x, f"wind_v_{level}": 15*np.cos(x/5)+0*y,
              f"specific_humidity_{level}": .003+0*x}
    figures = []
    close = plotter.plt.close
    with patch.object(GeoAxes, "add_feature"), \
         patch.object(plotter, "korean_admin_boundaries", return_value=[]), \
         patch.object(plotter.plt, "close", new=figures.append):
        frame = plotter.render(arrays, cycle, hour, product, domain, None, profile=PUBLIC_PROFILE,
                               model_name="NCEP GFS (C768 L127)", return_frame=True, panel=panel)
    return frame, figures[0], close


class KmaLayoutTests(unittest.TestCase):
    def test_image_sizes_follow_kmas_kim_chart_for_each_product(self):
        self.assertEqual(public_image_size("asia", "gph700"), (906, 661))
        self.assertEqual(public_image_size("asia", "gph500"), (902, 661))
        self.assertEqual(public_image_size("asia", "wnd850"), (902, 660))
        self.assertEqual(public_image_size("hkor", "gph700"), (645, 735))
        self.assertEqual(public_image_size("hkor", "gph300"), (644, 735))
        self.assertEqual(public_image_size("hkor", "gph500"), (638, 735))
        self.assertEqual(winter_composite_size(False), (1752, 666))
        self.assertEqual(winter_composite_size(True), (584, 1998))
        self.assertEqual(image_size("wnd925", "hkor", "gfs", "2026120518"), (638, 735))

    def test_map_fills_kmas_frame_with_the_fitted_extent(self):
        for product, domain, spec in (("gph500", "hkor", KOREA_KIM_MAP), ("wnd850", "asia", ASIA_KIM_MAP)):
            with self.subTest(product=product, domain=domain):
                frame, figure, close = render(product, domain)
                try:
                    layout = kim_layout(domain, product)
                    self.assertEqual(frame.size, layout["canvas"])
                    ax = figure.axes[0]
                    width, height = layout["canvas"]
                    left, top, right, bottom = layout["frame"]
                    box = ax.get_position()
                    np.testing.assert_allclose((box.x0*width, (1-box.y1)*height, box.x1*width, (1-box.y0)*height),
                                               (left, top, right, bottom), atol=1e-6)
                    self.assertEqual(ax.get_aspect(), "auto")
                    np.testing.assert_allclose(ax.get_xlim(), spec["xlim"])
                    np.testing.assert_allclose(ax.get_ylim(), spec["ylim"])
                finally:
                    close(figure)

    def test_winter_panels_share_the_korea_extent_on_kmas_panel_canvas(self):
        frame, figure, close = render("gph500", "hkor", panel=True)
        try:
            self.assertEqual(frame.size, KIM_LAYOUT["panel"]["canvas"])
            np.testing.assert_allclose(figure.axes[0].get_xlim(), KOREA_KIM_MAP["xlim"])
        finally:
            close(figure)

    def test_header_and_footer_use_kmas_strings_and_positions(self):
        frame, figure, close = render("gph700", "asia", hour=12)
        try:
            labels = {}
            for artist in figure.artists:
                labels.setdefault(artist.get_gid(), []).append(artist.get_label())
            self.assertEqual(labels["valid-prefix"], ["VALID:"])
            self.assertEqual(labels["valid-utc"], ["06UTC", "06", "DEC", "2026", "(+ 012h)"])
            self.assertEqual(labels["valid-kst"], ["15KST", "06", "DEC", "2026", "(+ 012h)"])
            self.assertEqual(labels["init-prefix"], ["TIME:"])
            self.assertEqual(labels["init-utc"], ["18UTC", "05", "DEC", "2026"])
            self.assertEqual(labels["init-kst"], ["03KST", "06", "DEC", "2026"])
            self.assertEqual(labels["model-title"], ["NCEP GFS (C768 L127)"])
            renderer = figure.canvas.get_renderer()
            scale = figure.bbox.width/frame.size[0]
            boxes = {}
            for artist in figure.artists:
                box = artist.get_window_extent(renderer)
                boxes[artist.get_gid()] = box if artist.get_gid() not in boxes else boxes[artist.get_gid()].union(
                    [boxes[artist.get_gid()], box])
            # Model name right-aligned at KMA's x=856, the init time too; the title starts at x=2.
            self.assertAlmostEqual(boxes["model-title"].x1/scale, 856, delta=.5)
            self.assertAlmostEqual(boxes["init-utc"].x1/scale, 856, delta=1.5)
            self.assertAlmostEqual(boxes["product-title"].x0/scale, 2, delta=.5)
            self.assertLess(boxes["product-title"].x1, boxes["model-title"].x0)
        finally:
            close(figure)


class CutoverTests(unittest.TestCase):
    """The KIM layout starts with the 2026120518 cycle; earlier cycles keep their old look and size."""

    def test_sizes_extents_and_colours_switch_at_the_18z_cycle(self):
        from public_charts.chart_style import (KIM_LAYOUT_CUTOVER, LEGACY_ASIA_KIM_MAP, LEGACY_KOREA_KIM_MAP,
                                               barb_spacing, kim_layout_enabled, map_spec, upper_center_colors)
        self.assertEqual(KIM_LAYOUT_CUTOVER, "2026120518")
        self.assertFalse(kim_layout_enabled("2026120512"))
        self.assertTrue(kim_layout_enabled("2026120518"))
        self.assertFalse(kim_layout_enabled("2026120518", None))
        self.assertEqual(public_image_size("asia", "gph500", "2026120512"), (910, 660))
        self.assertEqual(public_image_size("hkor", "gph500", "2026120512"), (634, 725))
        self.assertEqual(winter_composite_size(False, "2026120512"), (1750, 660))
        self.assertEqual(winter_composite_size(True, "2026120512"), (600, 2000))
        self.assertEqual(image_size("acptot", "hkor", "gfs", "2026120512"), (1750, 660))
        self.assertEqual(image_size("acptot", "hkor", "gfs", "2026120518"), (1752, 666))
        self.assertIs(map_spec("asia", "2026120512", PUBLIC_PROFILE), LEGACY_ASIA_KIM_MAP)
        self.assertIs(map_spec("hkor", "2026120512", PUBLIC_PROFILE), LEGACY_KOREA_KIM_MAP)
        self.assertIs(map_spec("asia", "2026120518", PUBLIC_PROFILE), ASIA_KIM_MAP)
        self.assertIs(map_spec("hkor", "2026120518", PUBLIC_PROFILE), KOREA_KIM_MAP)
        self.assertEqual(barb_spacing("hkor", "2026120512"), (.35, .6))
        self.assertEqual(barb_spacing("hkor", "2026120518"), (.35, .5))
        self.assertEqual(upper_center_colors("2026120512")["L"], "#b00000")
        self.assertEqual(upper_center_colors("2026120518")["L"], "#8b0000")

    def test_old_cycles_render_on_the_old_canvas_and_new_ones_keep_the_frame_on_top(self):
        for cycle, size, framed in (("2026120512", (634, 725), False), ("2026120518", (638, 735), True)):
            with self.subTest(cycle=cycle):
                frame, figure, close = render("gph500", "hkor", cycle=cycle)
                try:
                    self.assertEqual(frame.size, size)
                    spines = {spine.get_zorder() for spine in figure.axes[0].spines.values()}
                    self.assertEqual(spines == {50}, framed)
                    self.assertEqual(any(a.get_gid() == "model-title" for a in figure.artists), framed)
                finally:
                    close(figure)


class FooterTableTests(unittest.TestCase):
    def test_footer_columns_do_not_move_between_forecast_hours_or_dates(self):
        from datetime import datetime
        from public_charts.chart_style import KIM_TYPE
        seen = set()
        for cycle in (datetime(2026, 12, 5), datetime(2026, 11, 30, 18), datetime(2027, 5, 9, 6)):
            for hour in (0, 3, 9, 57, 120, 240, 384):
                figure = plotter.plt.figure(figsize=(9.06, 6.61), dpi=100)
                try:
                    columns = plotter.kma_time_footer(figure, (906, 661), KIM_TYPE["asia"], cycle, hour)
                finally:
                    plotter.plt.close(figure)
                seen.add(tuple((block, name, round(x, 6)) for block, lefts in sorted(columns.items())
                               for name, x in lefts.items()))
        self.assertEqual(len(seen), 1)


if __name__ == "__main__":
    unittest.main()
