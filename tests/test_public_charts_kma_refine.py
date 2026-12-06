"""Second KMA refinement: wet-bulb line weight, Asia 200/300 hPa heights, even streamline heads."""
import time
import unittest

import matplotlib
matplotlib.use("Agg")
import numpy as np
from matplotlib import pyplot as plt
from scipy.spatial import cKDTree

from public_charts import plotter
from public_charts.chart_style import (KMA_REFINE_CUTOVER, PUBLIC_PROFILE, WET_BULB_WIDTH, contour_steps,
                                       kma_refine_enabled)


class KmaRefineTests(unittest.TestCase):
    def test_refinement_starts_with_whole_cycles_and_only_for_public_charts(self):
        before = f"{int(KMA_REFINE_CUTOVER) - 6}"
        self.assertFalse(kma_refine_enabled(before))
        self.assertTrue(kma_refine_enabled(KMA_REFINE_CUTOVER))
        self.assertFalse(kma_refine_enabled(KMA_REFINE_CUTOVER, None))
        self.assertGreater(WET_BULB_WIDTH[True], WET_BULB_WIDTH[False])

    def test_asia_upper_heights_every_120_gpm_bold_every_fourth_like_kma(self):
        for level in (200, 300):
            steps = contour_steps("asia", level, PUBLIC_PROFILE, kma=True, refine=True)
            self.assertEqual((steps["height"], steps["height_major"], steps["height_label"]), (120, 480, 240))
            levels = np.arange(0, 15001, steps["height"])
            bold = levels[(levels - steps["height_anchor"]) % steps["height_major"] == 0]
            self.assertTrue({8640, 9120, 9600} <= set(bold.tolist()))
            old = contour_steps("asia", level, PUBLIC_PROFILE, kma=True)
            self.assertEqual(old["height"], 60)
            korea = contour_steps("hkor", level, PUBLIC_PROFILE, kma=True, refine=True)
            self.assertEqual((korea["height"], korea["height_major"]), (60, 240))

    def test_stream_heads_spread_evenly_over_parallel_flow(self):
        figure = plt.figure(figsize=(6, 6), dpi=100)
        try:
            ax = figure.add_axes([0, 0, 1, 1])
            ax.set_xlim(0, 600)
            ax.set_ylim(0, 600)
            lines = [np.column_stack([np.full(200, x), np.linspace(0, 600, 200)]) for x in np.arange(5, 600, 9)]
            arrows = plotter.stream_direction_arrows(ax, lines, lattice=40)
            renderer = figure.canvas.get_renderer()
            centres = np.array([arrow.get_window_extent(renderer).get_points().mean(axis=0) for arrow in arrows])
            distance, _ = cKDTree(centres).query(centres, k=2)
            nearest = distance[:, 1]
            self.assertGreaterEqual(nearest.min(), .6 * 40 - 1)
            # No clumps or holes: the nearest neighbour of every head is close to the lattice spacing.
            self.assertLess(nearest.std() / nearest.mean(), .25)
            self.assertGreater(len(arrows), .6 * 600 * 600 / (40 * 40 * np.sqrt(3) / 2))
        finally:
            plt.close(figure)


    def test_stream_heads_stay_fast_where_lines_pile_up_at_a_convergence_centre(self):
        # ICON 2026120600 +18 h: lines circling a centre in sub-pixel steps stalled head placement
        # and took the runner's memory.
        from public_charts.streamlines import streamlines
        x = y = np.linspace(-1, 1, 464)
        gx, gy = np.meshgrid(x, y)
        paths = streamlines(x, y, -gx-.3*gy, -gy+.3*gx, density=1.4, minlength=.08, maxlength=8, step_scale=.25)
        figure = plt.figure(figsize=(9, 10), dpi=100)
        try:
            ax = figure.add_axes([0, 0, 1, 1])
            ax.set_xlim(-1, 1)
            ax.set_ylim(-1, 1)
            centre = ax.transData.transform([[0, 0]])[0]
            raw = np.concatenate([ax.transData.transform(path) for path in paths])
            self.assertGreater((np.hypot(*(raw-centre).T) < 5).sum(), 100000)
            started = time.monotonic()
            arrows = plotter.stream_direction_arrows(ax, paths, lattice=40)
            self.assertLess(time.monotonic()-started, 10)
            self.assertGreater(len(arrows), 400)
        finally:
            plt.close(figure)

    def test_thinned_lines_keep_their_shape_and_ends(self):
        line = np.column_stack([np.linspace(0, 100, 1001), np.zeros(1001)])
        thinned = plotter.thin_screen(line)
        self.assertEqual(thinned[0].tolist(), [0, 0])
        self.assertEqual(thinned[-1].tolist(), [100, 0])
        self.assertLessEqual(np.diff(thinned[:, 0]).max(), 1.01)
        self.assertLess(len(thinned), 110)


if __name__ == "__main__":
    unittest.main()
