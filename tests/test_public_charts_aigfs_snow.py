import unittest

import numpy as np

from public_charts import aigfs_snow

COLD = {"t2": -4., "w2": -5., "t": (-6., -9., -13.), "w": (-6.5, -9.5, -14.)}
ONE = np.ones((1, 1))


def end(t2, w2, t, w, pressure=1015.):
    return aigfs_snow.profile(t2 * ONE, w2 * ONE, pressure * 100 * ONE, dict(zip(aigfs_snow.LEVELS, (v * ONE for v in t))),
                              dict(zip(aigfs_snow.LEVELS, (v * ONE for v in w))))


def share(rain, start, stop=None):
    return float(aigfs_snow.snow_share(rain * ONE, end(**start), end(**(stop or start)))[0, 0])


class SnowShare(unittest.TestCase):
    def test_cold_and_warm(self):
        self.assertGreater(share(2, COLD), .97)
        self.assertLess(share(2, dict(t2=8., w2=7., t=(7., 4., 1.), w=(6.5, 3.5, .5))), .02)

    def test_a_warm_layer_aloft_melts_the_snow(self):
        layered = lambda warm: dict(t2=-.5, w2=-.6, t=(-.5, warm, -1.), w=(-.6, warm, -1.))
        self.assertLess(share(2, layered(2.)), .3)
        self.assertGreater(share(2, layered(-2.)), share(2, layered(2.)) + .3)

    def test_dry_air_above_freezing(self):
        # Temperatures above 0 C with wet bulbs below it, then moist and warm: Gyeongsang, 30-31 Dec 2026 (user).
        dry = dict(t2=1.5, w2=-1.4, t=(1.4, 1.8, .7), w=(-1.2, -2.4, -6.))
        less = dict(t2=3.1, w2=.1, t=(3., 2.8, .9), w=(.2, -.3, -3.6))
        moist = dict(t2=3.5, w2=2.9, t=(3.4, 2.9, 3.1), w=(2.9, 2.8, 3.1))
        self.assertLess(share(3, less, moist), .1)      # AIFS .01, IFS .03, GFS .11 in cells like these
        self.assertTrue(.2 < share(1.9, dry, less) < .85)   # the models disagree here: .33, .62, .29
        self.assertLess(share(3, dict(dry, t=(3., 4., 3.)), less), share(3, dry, less))   # warmer at the same wet bulbs

    def test_never_more_snow_when_any_level_warms(self):
        rng = np.random.default_rng(1)
        for _ in range(40):
            low = np.stack([np.r_[rng.uniform(-8, 5, 8), 1000.] for _ in range(2)])[..., None, None]
            for side in range(2):
                for layer in range(8):
                    high = low.copy()
                    high[side, layer] += 1
                    self.assertLessEqual(aigfs_snow.snow_share(2 * ONE, *high)[0, 0], aigfs_snow.snow_share(2 * ONE, *low)[0, 0] + 1e-12)

    def test_a_level_under_the_ground_does_not_count(self):
        high = dict(t2=-1., w2=-2., t=(9., 6., 1.), w=(8., 5., 0.), pressure=870.)
        other = dict(high, t=(-9., -9., 1.), w=(-9., -9., 0.))
        self.assertEqual(share(2, high), share(2, other))

    def test_shape(self):
        start = np.zeros((9, 3, 4)); start[-1] = 1000
        self.assertEqual(aigfs_snow.snow_share(np.ones((3, 4)), start, start).shape, (3, 4))


if __name__ == "__main__":
    unittest.main()
