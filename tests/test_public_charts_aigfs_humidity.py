"""The learned 2 m humidity of AIGFS: fixed weights, sensible answers and one result for every chart."""
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from public_charts import aigfs_humidity, moisture, policy
from public_charts.extended_sources import ExtraFields, aigfs_surface_fields, snow_checkpoint_name
from public_charts.sources import Decoded

CYCLE = policy.AIGFS_LEARNED_CUTOVER
LAT, LON = np.array([37.5, 37.25]), np.array([126.5, 126.75, 127.])
SHAPE = (2, 3)


def fields(rh, t2=275.15, terrain=0.):
    """A well-mixed lowest layer with ``rh`` % at every level."""
    result = {"temperature_2m": np.full(SHAPE, t2), "pressure_msl": np.full(SHAPE, 101800.),
              "wind_u_10m": np.full(SHAPE, 3.), "wind_v_10m": np.full(SHAPE, -4.),
              "wind_u_925": np.full(SHAPE, 6.), "wind_v_925": np.full(SHAPE, -8.),
              "terrain_height": np.full(SHAPE, terrain), "land_mask": np.array([[0., 1., 1.]] * 2)}
    for level, t in ((1000, t2 - 1.), (925, t2 - 6.), (850, t2 - 12.)):
        vapour = rh / 100 * aigfs_humidity.vapour_pressure(t)
        result[f"temperature_{level}"] = np.full(SHAPE, t)
        result[f"specific_humidity_{level}"] = np.full(SHAPE, .622 * vapour / (level - .378 * vapour))
    return result


def extra_result(values, cycle=CYCLE, hour=12):
    with tempfile.TemporaryDirectory() as root:
        extra = ExtraFields(root, "aigfs", cycle)
        extra.reference_terrain = Decoded(values["terrain_height"], LAT, LON, {})
        extra.reference_land = Decoded(values["land_mask"], LAT, LON, {})
        with patch.object(extra, "prefetch"), patch.object(
                extra, "get", side_effect=lambda step, key, sflux=False: Decoded(values[key], LAT, LON, {})):
            return aigfs_surface_fields(extra, hour)


class LearnedHumidity(unittest.TestCase):
    def test_follows_the_humidity_of_the_lowest_levels(self):
        dry, middle, wet = (extra_result(fields(rh))["relative_humidity_2m"] for rh in (25., 60., 97.))
        self.assertTrue((dry < middle).all() and (middle < wet).all())
        self.assertTrue((dry < 45).all(), dry)
        self.assertTrue((wet > 80).all(), wet)
        self.assertTrue((wet <= 100).all())

    def test_charts_and_products_share_one_humidity(self):
        values = {**fields(70.), "latitude": LAT, "longitude": LON}
        rh, pressure = moisture.aigfs_surface(CYCLE, values, 12)
        chart = extra_result(values)
        np.testing.assert_allclose(rh, chart["relative_humidity_2m"], atol=.05)
        np.testing.assert_allclose(pressure, chart["surface_pressure"], rtol=1e-6)

    def test_starts_at_its_cutover_with_its_own_checkpoints(self):
        old = extra_result({**fields(70.), "temperature_700": np.full(SHAPE, 255.)}, "2026122912")
        self.assertGreater(np.abs(old["relative_humidity_2m"] - extra_result(fields(70.))["relative_humidity_2m"]).max(), .5)
        self.assertFalse(policy.aigfs_learned("2026122912"))
        self.assertEqual(snow_checkpoint_name(ExtraFields(".", "aigfs", CYCLE), "snow/006.npz")[:16], "aigfs-learned-v1")
        self.assertEqual(snow_checkpoint_name(ExtraFields(".", "aigfs", "2026122912"), "snow/006.npz")[:12], "aigfs-sea-v3")

    def test_missing_input_is_an_error(self):
        values = fields(70.)
        values["specific_humidity_1000"] = values["specific_humidity_1000"].copy()
        values["specific_humidity_1000"][0, 0] = np.nan
        with self.assertRaises(ValueError):
            extra_result(values)


if __name__ == "__main__":
    unittest.main()
