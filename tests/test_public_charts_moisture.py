import unittest

import numpy as np

from public_charts import policy
from public_charts.moisture import PROXY_RH_FLOOR, below_ground_water, integrated_water, surface_dewpoint
from public_charts.sources import PW_LEVELS, product_fields


class MoistureTests(unittest.TestCase):
    def test_constant_humidity_integrates_from_the_surface_to_300_hpa(self):
        q = {level: np.full((1, 2), .01) for level in PW_LEVELS}
        # Sea level and a Tibetan surface at 580 hPa: the column starts at the surface either way.
        water = integrated_water(q, np.array([[100000., 58000.]]))
        expected = .01 * (np.array([1000., 580.]) - 300.) * 100 / 9.80665
        np.testing.assert_allclose(water[0], expected, rtol=1e-3)

    def test_levels_below_ground_take_the_first_level_above(self):
        q = {level: np.full((1, 1), .002) for level in PW_LEVELS}
        q[1000][:] = q[925][:] = q[850][:] = .05  # extrapolated below a 650 hPa surface
        dry = integrated_water({level: np.full((1, 1), .002) for level in PW_LEVELS}, np.array([[65000.]]))
        self.assertAlmostEqual(float(integrated_water(q, np.array([[65000.]]))[0, 0]), float(dry[0, 0]), places=4)

    def test_high_ground_adds_a_column_down_to_1000_hpa_at_the_2m_humidity(self):
        # Tibet: surface 550 hPa, 2 m dewpoint -25 C -> about 4.2 mm under the ground; none at sea level.
        water = below_ground_water(np.array([248.15, 290.]), np.array([55000., 101500.]))
        self.assertAlmostEqual(float(water[0]), 4.2, delta=.1)
        self.assertEqual(float(water[1]), 0.)

    def test_rh_proxy_dewpoint_is_floored_and_never_above_temperature(self):
        arrays = {"temperature_2m": np.array([250., 280.])}
        dew = surface_dewpoint(arrays, np.maximum(np.array([0., 120.]), PROXY_RH_FLOOR))
        self.assertGreater(dew[0], 250 - 40)
        self.assertLessEqual(dew[1], 280.)

    def test_catalog_from_the_cutover_with_model_inputs(self):
        before, after = "2026121412", policy.SURFACE_PRODUCTS_CUTOVER
        self.assertEqual(policy.surface_products(before), ())
        self.assertEqual(policy.surface_products(after), ("anltpw", "anlsfc"))
        keys = policy.expected_keys("gfs", after, 24)
        self.assertIn(policy.key("gfs", after, 24, "anltpw", "hkor"), keys)
        self.assertFalse(any("anltpw" in key for key in policy.expected_keys("gfs", before, 24)))
        with self.assertRaises(ValueError):
            policy.key("gfs", before, 24, "anltpw", "hkor")
        self.assertIn("precipitable_water", product_fields("gfs"))
        self.assertIn("specific_humidity_925", product_fields("aifs"))
        self.assertNotIn("dewpoint_2m", product_fields("aigfs"))


if __name__ == "__main__":
    unittest.main()
