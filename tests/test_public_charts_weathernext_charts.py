import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import numpy as np

from public_charts import plotter, policy, weathernext_charts as charts


class WeatherNextChartsTest(unittest.TestCase):
    def test_only_past_leads_are_drawn(self):
        now = datetime(2026, 12, 22, 13, tzinfo=timezone.utc)
        self.assertTrue(charts.past("2026120712", 360, now))
        self.assertFalse(charts.past("2026120718", 360, now))
        with self.assertRaises(SystemExit):
            charts.run(None, None, None, "2026120718", [6, 360], "unused", print, now=now)

    def test_every_map_file_is_fetched_before_drawing(self):
        source = Path(plotter.__file__).read_text(encoding="utf-8")
        asked = set(re.findall(r'"(land|coastline|admin_[a-z0-9_]+)"', source))
        self.assertEqual(asked, {name for _, _, name in charts.MAPS})
        with mock.patch("cartopy.io.shapereader.natural_earth") as fetch:
            charts.fetch_maps()
        self.assertEqual(fetch.call_count, len(charts.MAPS))

    def test_windows_follow_the_chart_leads(self):
        leads = (6, 84, 96, 108, 360)
        self.assertEqual([charts.window("2026122912", lead) for lead in leads], [6, 6, 6, 12, 12])
        self.assertEqual([charts.window("2026123000", lead) for lead in leads], [6, 3, 6, 12, 12])
        self.assertEqual(charts.chart_leads("2026123000"), [*range(6, 85, 3), 90, 96, *range(108, 361, 12)])

    def test_the_note_is_for_charts_with_pressure_levels_only(self):
        note = lambda lead, product, cycle="2026123000": charts.interpolated_label(cycle, lead, product) is not None
        self.assertEqual([note(9, name) for name in ("acptot", "acrain", "surfce", "anlsfc")], [False] * 4)
        self.assertEqual([note(9, name) for name in ("gph500", "acptot_snow", "acrain_snowdepth", "anltpw")], [True] * 4)
        self.assertEqual([note(12, "gph500"), note(90, "gph500"), note(9, "gph500", "2026122912")], [True, False, False])

    def test_months_with_the_200_hpa_chart_stay_six_hourly(self):
        self.assertFalse(policy.wn3_3h("2027050100"))
        self.assertTrue(policy.wn3_3h("2027110100"))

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
