import unittest
from datetime import datetime, timezone

import numpy as np

from public_charts import plotter, weathernext_charts as charts


class WeatherNextChartsTest(unittest.TestCase):
    def test_only_past_leads_are_drawn(self):
        now = datetime(2026, 12, 22, 13, tzinfo=timezone.utc)
        self.assertTrue(charts.past("2026120712", 360, now))
        self.assertFalse(charts.past("2026120718", 360, now))
        with self.assertRaises(SystemExit):
            charts.run(None, None, None, "2026120718", [6, 360], "unused", print, now=now)

    def test_windows_follow_the_chart_leads(self):
        self.assertEqual([charts.window(lead) for lead in (6, 84, 96, 108, 360)], [6, 6, 6, 12, 12])

    def test_interpolation_and_pressure(self):
        latitude, longitude = np.arange(30, 33.), np.arange(120, 124.)
        field = latitude[:, None] * 2 + longitude
        out = charts.onto(field, latitude, longitude, np.array([30., 31.5, 32.]), np.array([120.25, 123.]))
        np.testing.assert_allclose(out, np.array([30., 31.5, 32.])[:, None] * 2 + [120.25, 123.], rtol=1e-6)
        # Standard atmosphere: 1500 m is 845.6 hPa.
        self.assertAlmostEqual(float(charts.surface_pressure(101325., 288.15 - 9.75, np.array(1500.))) / 100, 845.6, delta=.5)
        self.assertAlmostEqual(float(charts.humidity(np.array(290.), np.array(290.))), 100, places=6)

    def test_plotter_takes_an_ensembles_own_means(self):
        fields = {"wind_u_850": np.array([3.]), "wind_v_850": np.array([4.])}
        self.assertEqual(plotter.wind_speed(fields, 850)[0], 5)
        self.assertEqual(plotter.wind_speed({**fields, "wind_speed_850": np.array([7.])}, 850)[0], 7)
        self.assertEqual(plotter.equivalent_potential_temperature({"theta_e_850": np.array([300.])}, 850)[0], 300)


if __name__ == "__main__":
    unittest.main()
