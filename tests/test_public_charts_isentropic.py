import unittest

import numpy as np

from public_charts import isentropic


class IsentropicTest(unittest.TestCase):
    def setUp(self):
        self.latitude, self.longitude = np.arange(30, 41, 1.), np.arange(120, 131, 1.)
        self.levels = (1000, 900, 800, 700, 600, 500)
        shape = len(self.latitude), len(self.longitude)
        # theta falls linearly in ln p from 300 K at 500 hPa to 270 K at 1000 hPa; no wind.
        self.theta = {level: 300-30*np.log(level/500)/np.log(2) for level in self.levels}
        self.fields = {"t": {level: np.full(shape, theta*(level/1000)**isentropic.KAPPA) for level, theta in self.theta.items()},
                       "u": {level: np.zeros(shape) for level in self.levels},
                       "v": {level: np.zeros(shape) for level in self.levels}}
        self.surface = np.full(shape, 1e5)

    def on(self, theta):
        return isentropic.on_surface(self.latitude, self.longitude, self.fields, self.surface, theta)

    def test_pressure_and_pv_of_a_resting_column(self):
        result = self.on(285)
        pressure = 500*2**.5
        self.assertTrue(result["valid"].all())
        np.testing.assert_allclose(result["pressure"], pressure, rtol=1e-6)
        coriolis = 2*isentropic.OMEGA*np.sin(np.deg2rad(self.latitude))[:, None]
        expected = isentropic.GRAVITY*coriolis*30/np.log(2)/(pressure*100)*1e6
        np.testing.assert_allclose(result["pv"], np.broadcast_to(expected, result["pv"].shape), rtol=.01)

    def test_surface_below_ground_or_outside_the_levels_is_left_out(self):
        self.surface[0] = 6e4
        result = self.on(285)
        self.assertFalse(result["valid"][0].any())
        self.assertTrue(result["valid"][1:].all())
        self.assertFalse(self.on(260)["valid"].any())
        self.assertFalse(self.on(310)["valid"].any())


if __name__ == "__main__":
    unittest.main()
