"""Streamlines circling a low or a high stop before they fill it (streamlines loop_gap)."""
import unittest

import numpy as np

from public_charts import plotter
from public_charts.streamlines import streamlines

X = np.linspace(-1, 1, 61)
GX, GY = np.meshgrid(X, X)
OPTIONS = dict(density=1.6, minlength=.08, maxlength=8, step_scale=.25)


def ink(lines, inside):
    """Total drawn length of the lines within ``inside`` (x, y) -> bool."""
    total = 0.
    for line in lines:
        middle = (line[1:] + line[:-1]) / 2
        total += np.hypot(*np.diff(line, axis=0).T)[inside(middle[:, 0], middle[:, 1])].sum()
    return total


class LoopTests(unittest.TestCase):
    def test_a_spiral_is_no_longer_filled_but_still_drawn(self):
        u, v = -GY - .08 * GX, GX - .08 * GY   # a low: counter-clockwise and slowly inward
        near = lambda x, y: np.hypot(x, y) < .2
        before, after = (ink(streamlines(X, X, u, v, **OPTIONS, **extra), near) for extra in ({}, {"loop_gap": plotter.STREAM_LOOP_GAP}))
        self.assertLess(after, .5 * before)
        self.assertGreater(after, 2 * np.pi * .2 * 2)   # still several turns around the centre

    def test_lines_meeting_along_a_convergence_zone_are_untouched(self):
        u, v = -3 * GX, np.ones_like(GX) + .3 * np.sin(4 * GY)
        plain, gap = (streamlines(X, X, u, v, **OPTIONS, **extra) for extra in ({}, {"loop_gap": plotter.STREAM_LOOP_GAP}))
        self.assertEqual(len(plain), len(gap))
        self.assertTrue(all(np.array_equal(a, b) for a, b in zip(plain, gap)))

    def test_it_starts_with_the_cutover(self):
        self.assertEqual(plotter.STREAM_LOOP_CUTOVER, "2026122212")


if __name__ == "__main__":
    unittest.main()
