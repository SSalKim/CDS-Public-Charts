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
        self.assertEqual([charts.window("2026122900", lead) for lead in leads], [6, 6, 6, 12, 12])
        self.assertEqual([charts.window("2026122912", lead) for lead in leads], [6, 3, 6, 12, 12])
        self.assertEqual(charts.chart_leads("2026122912"), [*range(6, 85, 3), 90, 96, *range(108, 361, 12)])

    def test_the_note_is_for_charts_with_pressure_levels_only(self):
        note = lambda lead, product, cycle="2026122912": charts.interpolated_label(cycle, lead, product) is not None
        self.assertEqual([note(9, name) for name in ("acptot", "acrain", "surfce", "anlsfc")], [False] * 4)
        self.assertEqual([note(9, name) for name in ("gph500", "acptot_snow", "acrain_snowdepth", "anltpw")], [True] * 4)
        self.assertEqual([note(12, "gph500"), note(90, "gph500"), note(9, "gph500", "2026122900")], [True, False, False])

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

    @staticmethod
    def column(surface, aloft_925, aloft_850, pressure=101500.):
        """Two cells of a nearly saturated column (C), as Lead.fields holds them; 1000 hPa halfway to the ground."""
        full = lambda value: np.full((1, 2), float(value))
        humid = lambda celsius, level: full(.95 * .622 * 6.112 * np.exp(17.67 * celsius / (celsius + 243.5)) / level)
        ground = (surface + aloft_925) / 2
        q1000, q925 = humid(ground, 1000), humid(aloft_925, 925)
        layer = ((ground + aloft_925) / 2 + 273.15) * (1 + .608 * (q1000 + q925) / 2)
        return {"temperature_2m": full(surface + 273.15), "dewpoint_2m": full(surface + 272.65), "surface_pressure": full(pressure),
                "temperature_925": full(aloft_925 + 273.15), "temperature_850": full(aloft_850 + 273.15),
                "geopotential_1000": full(1000.), "geopotential_925": 1000 + charts.DRY_GAS * np.log(1000 / 925) * layer,
                "specific_humidity_1000": q1000, "specific_humidity_925": q925, "specific_humidity_850": humid(aloft_850, 850)}

    def test_thickness_gives_the_1000_hpa_temperature(self):
        np.testing.assert_allclose(charts.temperature_1000(self.column(4, -2, -6)), 273.15 + 1, atol=1e-6)

    def test_share_of_snow_follows_the_profile(self):
        rain = np.full((1, 2), 3.)
        cold, mixed, warm = (charts.snow_profile(self.column(*at)) for at in ((-6, -10, -14), (1.5, -1, -4), (9, 5, 1)))
        water, pure = charts.snowfall(rain, 6, cold, cold)
        self.assertGreater(water.min(), 2.9)
        self.assertGreaterEqual(pure.min(), .95)
        water, pure = charts.snowfall(rain, 6, mixed, mixed)
        self.assertTrue(np.all((water > .3) & (water < 2.9)) and pure.max() < .95, (water, pure))
        self.assertLess(charts.snowfall(rain, 6, warm, warm)[0].max(), .05)
        # The first window has no start; 6 mm in 12 h are read as 3 mm in 6 h.
        np.testing.assert_allclose(charts.snowfall(rain, 6, None, mixed)[0], water)
        np.testing.assert_allclose(charts.snowfall(2 * rain, 12, mixed, mixed)[0], 2 * water)

    def test_new_snowfall_starts_with_its_cycle(self):
        upper = {name: value for name, value in self.column(1.5, -1, -4).items()
                 if name.startswith(("temperature_9", "temperature_8", "geopotential", "specific"))}
        column = self.column(1.5, -1, -4)

        class Surface:
            latitude, longitude = np.array([36.]), np.array([127., 128.])

            def __init__(self, store):
                pass

            def collect(self, ends):
                return ({lead: {name: column[name] for name in ("temperature_2m", "dewpoint_2m")} for lead in ends},
                        {lead: np.full((1, 2), 3.) for lead in ends})

        def lead(upper, surface, rain, terrain, axes):
            return mock.Mock(fields={**upper, **surface, "surface_pressure": column["surface_pressure"], "precipitation": rain})

        between = {**upper, "latitude": 0, "longitude": 0}
        middle = mock.Mock(pack=lambda lead: between, upper=lambda lead: between)

        def totals(cycle, three_hourly=False):
            with mock.patch.multiple(charts, Surface=Surface, Lead=lead), \
                    mock.patch.object(policy, "wn3_3h", lambda cycle: three_hourly), \
                    mock.patch.object(charts.weathernext_middle, "Middle", lambda *arguments: middle), \
                    mock.patch.object(charts.weathernext_upper, "unpack", lambda body: ({**upper, "latitude": 0, "longitude": 0}, None)):
                ground = mock.Mock(values=0, latitude=0, longitude=0)
                return [out[-1] for out in charts.lead_fields(mock.Mock(), mock.Mock(bytes=0), ground, cycle, [12, 18], lambda event: None)]

        self.assertNotIn("pure", totals("2026122900")[0])
        first, second = totals(policy.WEATHERNEXT_SNOW_CUTOVER)
        self.assertLess(first["pure"].max(), .95)
        self.assertTrue(np.all((first["snow"] > .3) & (first["snow"] < 2.9)))
        np.testing.assert_allclose(second["total_snow"], 3 * second["snow"], rtol=1e-5)     # +6, +12 and +18 h
        # 3 mm in each 3 h window are read at their rate, and the hours between count in the totals.
        first, second = totals(policy.WEATHERNEXT_SNOW_CUTOVER, three_hourly=True)
        profile = charts.snow_profile({**upper, **{name: column[name] for name in ("temperature_2m", "dewpoint_2m", "surface_pressure")}})
        np.testing.assert_allclose(first["snow"], charts.snowfall(np.full((1, 2), 3.), 3, profile, profile)[0])
        np.testing.assert_allclose(second["total_rain"], 15)     # +6, +9, +12, +15 and +18 h


if __name__ == "__main__":
    unittest.main()
