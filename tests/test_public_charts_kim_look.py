"""KMA's KIM look: cycles from the cutover only, its map lines and edge names, and where contour numbers go."""
import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import matplotlib
matplotlib.use("Agg")
from matplotlib.font_manager import findfont
import numpy as np
from cartopy.mpl.geoaxes import GeoAxes

from public_charts import chart_style as S, isentropic, kim_map, plotter, producer

CYCLE = S.KIM_LOOK_CUTOVER
BEFORE = (datetime.strptime(CYCLE, "%Y%m%d%H")-timedelta(hours=6)).strftime("%Y%m%d%H")


def ring(radius, points=200):
    turn = np.linspace(0, 2*np.pi, points)
    return np.column_stack([radius*np.cos(turn), radius*np.sin(turn)])


def drawn(product, domain, cycle, height=lambda x, y: 5500+9*y+30*np.sin(x/4)):
    """The figure of a synthetic chart, before it is closed, and the picture."""
    latitude, longitude = np.linspace(10, 60, 201), np.linspace(95, 160, 261)
    x, y = np.meshgrid(longitude, latitude)
    level = int(product[-3:])
    arrays = {"latitude": latitude, "longitude": longitude, f"geopotential_{level}": height(x, y)*9.80665,
              f"temperature_{level}": 273.15-30+.5*y+np.sin(x/3), f"wind_u_{level}": 20*np.sin(y/4)+0*x,
              f"wind_v_{level}": 15*np.cos(x/5)+0*y, f"specific_humidity_{level}": .003+0*x}
    figures = []
    with patch.object(GeoAxes, "add_feature"), patch.object(plotter, "korean_admin_boundaries", return_value=[]), \
         patch.object(plotter.plt, "close", new=figures.append):
        frame = plotter.render(arrays, cycle, 12, product, domain, None, profile=S.PUBLIC_PROFILE, return_frame=True)
    return figures[0], frame


class SwitchTests(unittest.TestCase):
    def test_whole_public_cycles_only(self):
        self.assertFalse(S.kim_look_enabled(BEFORE))
        self.assertTrue(S.kim_look_enabled(CYCLE))
        self.assertFalse(S.kim_look_enabled(CYCLE, None))
        self.assertFalse(S.kim_look_enabled(None))

    def test_settings_do_not_leak_into_other_charts(self):
        before = matplotlib.rcParams["font.family"], matplotlib.rcParams["text.hinting"]
        for cycle in (CYCLE, BEFORE):
            figure, _ = drawn("gph500", "hkor", cycle)
            plotter.plt.close(figure)
            self.assertEqual((matplotlib.rcParams["font.family"], matplotlib.rcParams["text.hinting"]), before)

    def test_every_layout_has_its_bar_and_keeps_its_canvas(self):
        for (domain, product) in {*S.KIM_PRODUCT_LAYOUT, ("asia", "gph200"), ("hkor", "acptot")}:
            old, new = S.kim_layout(domain, product), S.kim_layout(domain, product, look=True)
            self.assertEqual((old["canvas"], old["frame"]), (new["canvas"], new["frame"]))
            self.assertLess(np.abs(np.subtract(old["bar"], new["bar"])).max(), 2)
        self.assertNotEqual(S.kim_layout("hkor", "acptot", True)["bar"], S.kim_layout("hkor", "acptot", True, look=True)["bar"])

    def test_earlier_cycles_keep_their_palette(self):
        new = {int(colour[1:], 16) for colour in (S.KIM_LOOK_FRAME, S.KIM_LOOK_THETA_COLORS[-1])}
        self.assertFalse(new & set(producer.style_keys(BEFORE).tolist()))
        self.assertTrue(new <= set(producer.style_keys(CYCLE).tolist()))

    def test_korea_500_hpa_and_vorticity_follow_kim(self):
        old, new = (S.contour_steps("hkor", 500, S.PUBLIC_PROFILE, kma=True, refine=True, look=look) for look in (False, True))
        self.assertEqual((old["height_major"], old["temperature_major"]), (120, 4))
        self.assertEqual((new["height_major"], new["temperature_major"]), (60, 2))
        self.assertEqual(S.kma_numeric_rule("hkor", "vorticity")["minimum"], 4)
        self.assertEqual(S.kma_numeric_rule("hkor", "vorticity", True)["minimum"], 0)
        self.assertEqual(S.kma_numeric_rule("asia", "vorticity", True), S.kma_numeric_rule("asia", "vorticity"))

    def test_isentropic_step_at_320_k(self):
        self.assertEqual(isentropic.contour_steps(320), (10, 40, 20))
        self.assertEqual(isentropic.contour_steps(320, True), (20, 80, 40))
        self.assertEqual(isentropic.contour_steps(330, True), isentropic.contour_steps(330))


class FontTests(unittest.TestCase):
    def test_bundled_font_is_used_and_licensed(self):
        path = findfont(S.KIM_LOOK_SANS, fallback_to_default=False)
        self.assertEqual(path.replace("\\", "/").rsplit("/", 1)[1], "texgyreheros-regular.otf")
        licence = (kim_map.LINES_FILE.parents[1]/"fonts/GUST-FONT-LICENSE.txt").read_text(encoding="utf-8")
        self.assertIn("GUST Font License", licence)


class MapTests(unittest.TestCase):
    def test_names(self):
        self.assertEqual([kim_map.longitude_name(value) for value in (0, 90, 180, 190, 360)], ["0", "90E", "180E", "170W", "0"])
        self.assertEqual([kim_map.latitude_name(value) for value in (-10, 0, 40)], ["10S", "EQ", "40N"])

    def test_names_stand_inside_the_frame_at_the_grid_lines(self):
        frame = (0., 0., 400., 300.)
        strokes = kim_map.edge_names(lambda lon, lat: ((lon-100)*10, 300-(lat-20)*10), frame, (110, 120, 139), (30, 49), 10.)
        points = np.concatenate(strokes)
        self.assertGreaterEqual(points[:, 0].min(), 0)
        self.assertLessEqual(points[:, 0].max(), 400)
        self.assertGreaterEqual(points[:, 1].min(), 0)
        self.assertLessEqual(points[:, 1].max(), 300)
        # 110E and 120E at the top and bottom and 30N at both sides; 139E would cross the corner and 49N too.
        per_name = {name: sum(len(kim_map.STROKES[letter]) for letter in name) for name in ("110E", "120E", "30N")}
        self.assertEqual(len(strokes), 2*sum(per_name.values()))

    def test_stored_lines_cover_the_asia_map(self):
        stored = json.loads(kim_map.LINES_FILE.read_text(encoding="utf-8"))["lines"]
        self.assertEqual(set(stored), set(S.KIM_LOOK_COASTS["asia"]))
        projection = plotter.map_projection(S.ASIA_KIM_MAP)
        lines = kim_map.asia_lines(projection, S.ASIA_KIM_MAP)
        for kind, least in (("shore", 100), ("border", 20)):
            self.assertGreater(len(lines[kind]), least)
            self.assertTrue(all(np.isfinite(line).all() and len(line) > 1 for line in lines[kind]))
        # Lake Baikal is there; the border between Russia and Kazakhstan is not.
        shore, border = (np.concatenate([np.reshape(line, (-1, 2)) for line in stored[kind]]) for kind in ("shore", "border"))
        self.assertTrue(((np.abs(shore[:, 0]-108) < 3) & (np.abs(shore[:, 1]-53.5) < 2)).any())
        self.assertFalse(((np.abs(border[:, 0]-65) < 5) & (np.abs(border[:, 1]-54) < 1.5)).any())


class NumberTests(unittest.TestCase):
    def test_small_regions_and_short_pieces_get_no_number(self):
        edge = np.sqrt(S.LABEL_MIN_AREA/np.pi)
        self.assertFalse(S.roomy(ring(edge*.95)))
        self.assertTrue(S.roomy(ring(edge*1.05)))
        self.assertTrue(S.roomy(ring(edge*1.05)*2, 2))
        self.assertFalse(S.roomy(ring(edge*1.05), 2))
        length = 2*np.sqrt(np.pi*S.LABEL_MIN_AREA)
        for share, expected in ((.95, False), (1.05, True)):
            self.assertEqual(S.roomy(np.column_stack([np.linspace(0, length*share, 50), np.zeros(50)])), expected)
        self.assertFalse(S.roomy(np.zeros((2, 2))))

    def test_a_narrow_closed_height_line_loses_its_number(self):
        def ridge(x, y):
            return 5475+30*np.exp(-(x-126)**2/4-(y-38)**2/.05)
        labels = {}
        for cycle in (BEFORE, CYCLE):
            figure, _ = drawn("gph500", "hkor", cycle, ridge)
            try:
                heights = next(item for item in figure.axes[0].collections if item.get_gid() == "height-contours")
                self.assertTrue(any(len(path.vertices) for path in heights.get_paths()))
                labels[cycle] = len(heights.labelTexts)
            finally:
                plotter.plt.close(figure)
        self.assertEqual(labels, {BEFORE: 1, CYCLE: 0})

    def test_numbers_keep_clear_of_centres(self):
        figure, frame = drawn("gph500", "hkor", CYCLE,
                              lambda x, y: 5500+150*np.exp(-((x-126)**2+(y-38)**2)/20)-4*(x-126))
        try:
            ax, renderer = figure.axes[0], figure.canvas.get_renderer()
            centres = [text.get_window_extent(renderer).extents for text in ax.texts if str(text.get_gid()).startswith("center-")]
            heights = next(item for item in ax.collections if item.get_gid() == "height-contours")
            self.assertTrue(centres)
            self.assertTrue(heights.labelTexts)
            for label in heights.labelTexts:
                x, y = ax.transData.transform(label.get_position())
                self.assertFalse(any(left < x < right and bottom < y < top for left, bottom, right, top in centres))
            self.assertEqual(frame.size, S.kim_layout("hkor", "gph500")["canvas"])
        finally:
            plotter.plt.close(figure)


class FooterTests(unittest.TestCase):
    def test_lines_end_at_fixed_columns(self):
        edges = {}
        def record(figure, canvas, text, style, family, *, gid, right=None, baseline=None, **options):
            edges.setdefault(gid, []).append((text, right, baseline))
        with patch.object(plotter, "kma_text", record):
            for canvas in ((906, 661), (902, 660)):
                plotter.kim_time_footer(None, canvas, S.KIM_LOOK_TYPE["asia"], datetime(2026, 12, 30, 18), 12)
        self.assertEqual(edges["valid-utc"], [("06UTC 31 DEC 2026(+ 012h)", 264, 638), ("06UTC 31 DEC 2026(+ 012h)", 264, 637)])
        self.assertEqual(edges["valid-kst"][0], ("15KST 31 DEC 2026(+ 012h)", 264, 657))
        self.assertEqual(edges["init-utc"][0], ("TIME: 18UTC 30 DEC 2026", 857, 638))
        self.assertEqual(edges["init-kst"][0], ("03KST 31 DEC 2026", 857, 657))


if __name__ == "__main__":
    unittest.main()
