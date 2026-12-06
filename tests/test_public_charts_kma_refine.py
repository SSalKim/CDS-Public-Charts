"""Second KMA refinement: wet-bulb line weight, Asia 200/300 hPa heights, even streamline heads."""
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


if __name__ == "__main__":
    unittest.main()
