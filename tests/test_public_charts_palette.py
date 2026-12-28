import io
from pathlib import Path
import tempfile
import unittest

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from public_charts import policy
from public_charts.chart_style import (PUBLIC_RAIN_COLORS, PUBLIC_SNOW_COLORS, STEADY_LEGEND_CUTOVER, THETA_COLORS,
                                       kim_layout, legend_box)
from public_charts.producer import PALETTE_RESERVED_MAX, STYLE_KEYS, compose, encode, palette_quantize

KEY = np.array([65536, 256, 1])


def chart_like(width=600, height=400, seed=7):
    """Flat shading levels and lines, anti-aliased like a resized matplotlib frame."""
    rng = np.random.default_rng(seed)
    image = Image.new("RGB", (width * 2, height * 2), "white")
    draw = ImageDraw.Draw(image)
    levels = [(int(r), int(g), int(b)) for r, g, b in rng.integers(0, 256, (40, 3))]
    for index, colour in enumerate(levels):
        x, y = rng.integers(0, width * 2, 2)
        draw.ellipse((x - 160, y - 110, x + 160 + index, y + 110), fill=colour)
    for index in range(120):
        points = [tuple(int(v) for v in rng.integers(0, width * 2, 2)) for _ in range(4)]
        draw.line(points, fill=levels[index % len(levels)], width=3)
    for index in range(60):
        x, y = rng.integers(0, width * 2 - 40, 2)
        draw.text((int(x), int(y)), str(500 + index), fill=(200, 0, 0))
    return image.filter(ImageFilter.GaussianBlur(0.8)).resize((width, height), Image.Resampling.LANCZOS)


def colour_counts(image):
    keys = np.asarray(image).reshape(-1, 3).astype(np.int64) @ KEY
    return np.unique(keys, return_inverse=True, return_counts=True)


def webp_size(image):
    buffer = io.BytesIO()
    image.save(buffer, format="WEBP", lossless=True, quality=80, method=4)
    return buffer.tell()


class SteadyLegendTests(unittest.TestCase):
    """The colour bar is the same picture in every lead time, as on KMA's charts (user, 12-29)."""
    BOX = (560, 20, 600, 380)

    def charts(self):
        """Different maps beside one colour bar with soft edges and numbers."""
        bar = Image.new("RGB", (80, 720), "white")
        draw = ImageDraw.Draw(bar)
        for index, colour in enumerate(PUBLIC_RAIN_COLORS):
            draw.rectangle((5, 700 - 34 * (index + 1), 25, 700 - 34 * index), fill=colour, outline="#7e7e7e")
            draw.text((34, 690 - 34 * index), str(5 * index), fill="black")
        bar = bar.resize((40, 360), Image.Resampling.LANCZOS)
        for seed in (3, 7, 11):
            chart = chart_like(seed=seed)
            chart.paste(bar, self.BOX[:2])
            yield chart

    def bars(self, legends):
        return [np.asarray(palette_quantize(chart, legends=legends).crop(self.BOX)).astype(int) for chart in self.charts()]

    def test_the_colour_bar_does_not_depend_on_the_map(self):
        first, *others = self.bars([self.BOX])
        for other in others:
            np.testing.assert_array_equal(first, other)
        before, *others = self.bars(())
        self.assertTrue(any((before != other).any() for other in others), "the fixture must show the old fault")

    def test_designed_colours_stay_exact_and_the_map_keeps_its_quality(self):
        for chart in self.charts():
            source = np.asarray(chart).astype(int)
            plain, steady = (np.asarray(palette_quantize(chart, legends=legends)).astype(int) for legends in ((), [self.BOX]))
            self.assertLessEqual(len(colour_counts(Image.fromarray(steady.astype(np.uint8)))[0]), 256)
            left, top, right, bottom = self.BOX
            bar = source[top:bottom, left:right]
            exact = np.isin(bar @ KEY, STYLE_KEYS)
            self.assertGreater(exact.sum(), 1000)
            np.testing.assert_array_equal(steady[top:bottom, left:right][exact], bar[exact])
            error = [np.abs(result - source).max(2)[:, :left].mean() for result in (plain, steady)]
            self.assertLess(error[1], error[0] * 1.2 + .1)

    def test_whole_cycles_only_and_every_panel_of_a_composite(self):
        layout = kim_layout("hkor", "acptot", True, True)
        box = legend_box(layout)
        self.assertLess(layout["frame"][2], box[0])
        self.assertEqual(box[2], layout["canvas"][0])
        panels = [chart_like(*layout["canvas"], seed=seed) for seed in (1, 2, 3)]
        for panel in panels:
            panel.info["legends"] = [box]
        width, height = layout["canvas"]
        self.assertEqual([item[0] for item in compose(panels, False, STEADY_LEGEND_CUTOVER).info["legends"]],
                         [box[0] + width * index for index in range(3)])
        self.assertEqual([item[1] for item in compose(panels, True, STEADY_LEGEND_CUTOVER).info["legends"]],
                         [box[1] + height * index for index in range(3)])
        with tempfile.TemporaryDirectory() as folder:
            pictures = []
            for cycle in ("2026122806", STEADY_LEGEND_CUTOVER):
                encode(panels[0], Path(folder) / "x.webp", palette=True, cycle=cycle)
                with Image.open(Path(folder) / "x.webp") as image:
                    pictures.append(np.asarray(image.convert("RGB")))
        np.testing.assert_array_equal(pictures[0], np.asarray(palette_quantize(panels[0])))
        np.testing.assert_array_equal(pictures[1], np.asarray(palette_quantize(panels[0], legends=[box])))


class PaletteQuantizeTests(unittest.TestCase):
    def setUp(self):
        self.frame = chart_like()
        self.assertGreater(len(colour_counts(self.frame)[0]), 256, "fixture must need quantization")

    def test_dominant_colours_are_exact_and_output_fits_a_palette(self):
        result = palette_quantize(self.frame)
        before = np.asarray(self.frame).astype(int)
        after = np.asarray(result).astype(int)
        self.assertEqual(result.size, self.frame.size)
        self.assertLessEqual(len(colour_counts(result)[0]), 256)
        unique, inverse, counts = colour_counts(self.frame)
        error = np.abs(before - after).max(2).reshape(-1)
        worst = np.zeros(len(unique))
        np.maximum.at(worst, inverse, error)
        dominant = np.flatnonzero(counts >= 0.001 * len(inverse))
        self.assertTrue((worst[dominant] == 0).all(), "Shading, background and line colours must not change")
        self.assertLess(error.max(), 80)

    def test_quantized_chart_is_smaller_and_deterministic(self):
        result = palette_quantize(self.frame)
        self.assertLess(webp_size(result), webp_size(self.frame))
        np.testing.assert_array_equal(np.asarray(result), np.asarray(palette_quantize(self.frame)))

    def test_charts_that_already_fit_are_unchanged(self):
        small = self.frame.quantize(200, method=Image.Quantize.MAXCOVERAGE).convert("RGB")
        np.testing.assert_array_equal(np.asarray(palette_quantize(small)), np.asarray(small))

    def test_encode_stores_the_quantized_pixels_losslessly(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "chart.webp"
            encode(self.frame, path, palette=True)
            with Image.open(path) as decoded:
                stored = np.asarray(decoded.convert("RGB"))
        np.testing.assert_array_equal(stored, np.asarray(palette_quantize(self.frame)))

    def test_encode_without_palette_is_still_pixel_exact(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "chart.webp"
            encode(self.frame, path)
            with Image.open(path) as decoded:
                np.testing.assert_array_equal(np.asarray(decoded.convert("RGB")), np.asarray(self.frame))


def with_legend(frame, colours, box=(7, 7), top=4):
    """A legend column of small boxes, like the 110-200 mm levels of a dry lead (~50 pixels)."""
    frame = frame.copy()
    draw = ImageDraw.Draw(frame)
    width, height = box
    for index, colour in enumerate(colours):
        y = top + index * (height + 2)
        draw.rectangle((frame.width - width - 4, y, frame.width - 5, y + height - 1), fill=colour)
    return frame


class PaletteLegendTests(unittest.TestCase):
    RAIN_TOP = PUBLIC_RAIN_COLORS[10:]

    def test_every_style_colour_table_is_reserved(self):
        for colours in (PUBLIC_RAIN_COLORS, PUBLIC_SNOW_COLORS, THETA_COLORS["asia"], THETA_COLORS["hkor"]):
            self.assertTrue(np.isin([int(value[1:], 16) for value in colours], STYLE_KEYS).all())

    def test_rare_legend_levels_keep_their_exact_colours_in_every_chart(self):
        # Before 2026-12-02 these fell to per-chart approximations up to 50/255 away.
        for seed in (7, 8, 9):
            with self.subTest(seed=seed):
                frame = with_legend(chart_like(seed=seed), self.RAIN_TOP, box=(5, 10))
                present = set(colour_counts(palette_quantize(frame))[0].tolist())
                self.assertTrue({int(value[1:], 16) for value in self.RAIN_TOP} <= present)

    def test_any_colour_filling_a_block_is_kept_even_outside_the_style_tables(self):
        boxes = [(13, 200 + index, 77) for index in range(12)]
        frame = with_legend(chart_like(), boxes, box=(4, 4))
        present = set(colour_counts(palette_quantize(frame))[0].tolist())
        self.assertTrue({r * 65536 + g * 256 + b for r, g, b in boxes} <= present)

    def test_reserved_colours_are_capped_so_edges_keep_entries(self):
        rng = np.random.default_rng(3)
        boxes = [tuple(int(v) for v in rng.integers(0, 256, 3)) for _ in range(PALETTE_RESERVED_MAX + 40)]
        frame = chart_like(900, 900)
        draw = ImageDraw.Draw(frame)
        for index, colour in enumerate(boxes):
            x, y = (index % 30) * 30, (index // 30) * 30
            draw.rectangle((x, y, x + 5, y + 5), fill=colour)
        self.assertLessEqual(len(colour_counts(palette_quantize(frame))[0]), 256)


class PaletteCutoverTests(unittest.TestCase):
    def test_only_cycles_from_the_cutover_use_the_palette(self):
        self.assertFalse(policy.palette_enabled("2026111906"))
        self.assertTrue(policy.palette_enabled(policy.PALETTE_CUTOVER))

    def test_existing_cycles_keep_their_render_versions(self):
        # Older rows must stay current so retained charts are not re-rendered.
        for model, product, domain in (("gfs", "gph500", "asia"), ("ukmo", "acptot", "hkor"),
                                       ("cmc", "acrain", "hkor"), ("ukmo", "gph500", "asia")):
            old = policy._layout_render_version("2026111906", model, product, domain)
            self.assertEqual(policy.render_version("2026111906", model, product, domain), old)
            row = {"cycle": "2026111906", "model": model, "product": product, "domain": domain, "render_version": old}
            self.assertTrue(policy.render_is_current(row))

    def test_new_cycles_get_a_distinct_render_version(self):
        cycle = policy.PALETTE_CUTOVER
        for model, product, domain in (("gfs", "gph500", "asia"), ("cmc", "acrain", "hkor")):
            layout = policy._layout_render_version(cycle, model, product, domain)
            later = policy.KMA_STYLE_RENDER_STEP if policy.kma_style(cycle) else 0  # styles introduced at the same cutover
            self.assertEqual(policy.render_version(cycle, model, product, domain), layout + policy.PALETTE_RENDER_STEP + later)
            stale = {"cycle": cycle, "model": model, "product": product, "domain": domain, "render_version": layout}
            self.assertFalse(policy.render_is_current(stale), "A pre-palette image of a new cycle is redrawn")


if __name__ == "__main__":
    unittest.main()
