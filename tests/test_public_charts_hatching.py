"""Hatch lines of the winter panels: equally dark after resampling, and one colour each in the palette."""
import unittest

import matplotlib
matplotlib.use("Agg")
from matplotlib import hatch, pyplot as plt
from matplotlib.patches import Rectangle
import numpy as np
from PIL import Image

from public_charts import chart_style as S, hatching, producer

SHADE = np.array([184, 184, 255])


def hatched(pattern, even):
    """A shaded square hatched as in plotter: drawn at 160 dpi, resampled to 90 dpi."""
    figure = plt.figure(figsize=(3, 3), dpi=160)
    try:
        width = S.KIM_LOOK_HATCH_WIDTH/(hatching.STRANDS if even else 1)
        with matplotlib.rc_context({"hatch.linewidth": width}):
            figure.add_artist(Rectangle((0, 0), 1, 1, facecolor=SHADE/255, edgecolor="none", linewidth=0))
            box = Rectangle((0, 0), 1, 1, facecolor="none", edgecolor="#00cd00", linewidth=0, hatch=pattern)
            figure.add_artist(box)
            box.set_hatch_linewidth(width)
            if even:
                with hatching.even_hatches():
                    figure.canvas.draw()
            else:
                figure.canvas.draw()
        return Image.fromarray(np.asarray(figure.canvas.buffer_rgba())).convert("RGB").resize((270, 270), Image.Resampling.LANCZOS)
    finally:
        plt.close(figure)


def lines(image, pattern):
    pixels = np.asarray(image).astype(int)
    section = pixels[20:250, 135] if pattern == "---" else pixels[135, 20:250]
    return section[section[:, 0] < 140]


class HatchTests(unittest.TestCase):
    def test_lines_are_equally_dark_and_five_pixels_apart(self):
        for pattern in ("---", "|||"):
            with self.subTest(pattern):
                images = [hatched(pattern, mode) for mode in (True, False)]
                even, plain = (lines(image, pattern) for image in images)
                self.assertEqual(len(even), 46)
                self.assertEqual(len(plain), 46)
                self.assertLessEqual(np.ptp(even, axis=0).max(), 6)
                self.assertGreater(np.ptp(plain, axis=0).max(), 12)
                # The same ink in all: a line's centre is a little lighter and its sides a little darker.
                ink = [(SHADE-np.asarray(image)[20:250, 20:250].reshape(-1, 3).mean(0)) for image in images]
                self.assertLess(abs(ink[0]/ink[1]-1)[[0, 2]].max(), .05)

    def test_matplotlib_is_left_as_it_was(self):
        before = list(hatch._hatch_types)
        with self.assertRaises(RuntimeError), hatching.even_hatches():
            self.assertNotEqual(hatch._hatch_types, before)
            raise RuntimeError
        self.assertEqual(hatch._hatch_types, before)


class PaletteTests(unittest.TestCase):
    def test_a_line_of_close_colours_keeps_its_colour(self):
        noise = np.random.default_rng(1).integers(0, 256, (200, 400, 3), dtype=np.uint8)
        pixels = np.vstack([noise, np.broadcast_to(SHADE, (200, 400, 3)).astype(np.uint8)])
        line = np.array([102, 193, 141])
        rows = np.arange(205, 400, 5)
        pixels[rows] = line+np.random.default_rng(2).integers(-2, 3, (len(rows), 400, 3))
        kept = np.asarray(producer.palette_quantize(Image.fromarray(pixels), common=producer.PANEL_COMMON_COLORS)).astype(int)
        self.assertLessEqual(len(np.unique(kept.reshape(-1, 3), axis=0)), producer.PALETTE_COLORS)
        self.assertLessEqual(abs(kept[rows]-line).max(), 6)
        self.assertTrue((kept[203] == SHADE).all())

    def test_hatch_colours_do_not_depend_on_the_rest_of_the_chart(self):
        square = np.asarray(hatched("---", True))
        centre = np.array([103, 193, 143])          # 44% of the green on the lightest rain shade
        for seed in range(3):
            random = np.random.default_rng(seed)
            around = random.integers(0, 256, (150, 270, 3))
            around[:60] = centre+random.integers(-12, 13, (60, 270, 3))     # near misses must not take the lines
            chart = Image.fromarray(np.vstack([around.clip(0, 255).astype(np.uint8), square]))
            kept = np.asarray(producer.palette_quantize(chart, common=producer.PANEL_COMMON_COLORS)).astype(int)
            self.assertLessEqual(len(np.unique(kept.reshape(-1, 3), axis=0)), producer.PALETTE_COLORS)
            green = lines(Image.fromarray(kept[150:].astype(np.uint8)), "---")
            self.assertEqual(len(green), 46)
            self.assertTrue((green == centre).all())

    def test_only_joined_panels_ask_for_common_colours(self):
        panels = [Image.new("RGB", (20, 20))]*3
        self.assertEqual(producer.compose(panels, False, S.KIM_LOOK_CUTOVER).info["panels"], 3)


if __name__ == "__main__":
    unittest.main()
