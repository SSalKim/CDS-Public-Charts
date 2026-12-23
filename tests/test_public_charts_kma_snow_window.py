"""SR snow depth over KMA's display windows (policy.kma_snow_window, 12-22)."""
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from public_charts import policy
from public_charts.diagnostics import snow_ratio
from public_charts.extended_sources import ExtraFields, snow_checkpoint_name, winter_fields
from public_charts.sources import Decoded, accumulation_hours, native_steps, snow_window_ends
from public_charts.ukmo import KMA_WINDOW_DIAGNOSTIC_VERSION, RAIN_SPLIT_DIAGNOSTIC_VERSION, WinterDiagnostics, diagnostic_ends

NEW, OLD = policy.KMA_SNOW_WINDOW_CUTOVER, "2026122206"
LAT, LON = np.array([35., 36.]), np.array([127., 128.])
ONES = np.ones((2, 2))


def rain_rate(hour):
    return .2 + (hour % 9) * .1


def rain_between(start, end):
    return sum(rain_rate(hour) for hour in range(start + 1, end + 1))


def temperature(hour):  # C: some windows end above 0 C, some below
    return -4 + 5 * np.sin(hour / 17)


def temperature_850(hour):
    return -8 + 4 * np.cos(hour / 23)


def expected(hours, end):
    total = window = 0.
    for before, now in zip(hours, hours[1:]):
        if now > end:
            break
        rain = rain_between(before, now) * ONES
        window = snow_ratio(rain, temperature(now) * ONES, 80 * ONES, temperature_850(now) * ONES, interval_hours=None)[1]
        total = total + window
    return window, total


def base():
    return {"latitude": LAT, "longitude": LON, "precipitation": ONES, "terrain_height": ONES * 0,
            "pressure_msl": ONES * 101000, "surface_pressure": ONES * 101000, "temperature_2m": ONES * 270,
            "relative_humidity_2m": ONES * 80, "valid_925": ONES > 0,
            **{key: ONES for key in ("geopotential_925", "geopotential_850", "temperature_925", "temperature_850",
                                     "wind_u_925", "wind_v_925")}}


def fake_step(extra, end, cadence):
    result = {"latitude": LAT, "longitude": LON, "temperature_2m": (temperature(end) + 273.15) * ONES,
              "relative_humidity_2m": 80 * ONES, "surface_pressure": 101000 * ONES, "snow_ratio": ONES,
              "snow_expected": ONES, "snowfall_water_equivalent": cadence * ONES, "snowfall_depth_diagnostic": 99 * ONES}
    if policy.kma_snow_window(extra.cycle):
        result.update(interval_rain=rain_between(end - cadence, end) * ONES, temperature_850_c=temperature_850(end) * ONES)
    return result


class KmaSnowWindowTests(unittest.TestCase):
    def fields(self, root, model, hour, cycle=NEW, **kwargs):
        extra = ExtraFields(root, model, cycle)
        with patch("public_charts.extended_sources.snow_step", side_effect=fake_step), \
                patch.object(extra, "get", return_value=Decoded(ONES, LAT, LON, {})):
            return winter_fields(extra, base(), hour, accumulation_hours(model, hour), **kwargs)

    def test_period_can_be_closed_again(self):
        self.assertEqual([policy.kma_snow_window(cycle) for cycle in (OLD, NEW, "2026122300")], [False, True, True])
        with patch.object(policy, "KMA_SNOW_WINDOW_END", "2026122900"):
            self.assertEqual([policy.kma_snow_window(cycle) for cycle in (OLD, NEW, "2026122818", "2026122900")],
                             [False, True, True, False])

    def test_only_snow_charts_get_a_new_render_version(self):
        for product, step in (("acptot", policy.KMA_SNOW_WINDOW_RENDER_STEP), ("acrain1", policy.KMA_SNOW_WINDOW_RENDER_STEP),
                              ("surfce", 0), ("gph500", 0)):
            self.assertEqual(policy.render_version(NEW, "gfs", product, "hkor") - policy.render_version(OLD, "gfs", product, "hkor"), step)

    def test_ratio_takes_the_rain_unchanged(self):
        rain, cold = 12 * ONES, -3 * ONES
        self.assertAlmostEqual(float(snow_ratio(rain, cold, 80 * ONES, -10 * ONES, interval_hours=None)[0][0, 0]),
                               -3.738 * np.log(12) + 20.784, places=4)
        self.assertAlmostEqual(float(snow_ratio(rain, cold, 80 * ONES, -10 * ONES, interval_hours=12)[0][0, 0]),
                               -3.738 * np.log(3) + 20.784, places=4)

    def test_windows_are_the_displayed_leads_and_end_on_native_steps(self):
        self.assertEqual(snow_window_ends("icon", 120), [*range(3, 85, 3), 90, 96, 108, 120])
        self.assertEqual(snow_window_ends("aifs", 108), [*range(6, 85, 6), 90, 96, 108])
        for model, last in (("gfs", 360), ("aifs", 360), ("aigfs", 360), ("ecmwf", 360), ("cmc", 240), ("icon", 180)):
            self.assertLessEqual(set(snow_window_ends(model, last)), set(native_steps(model, last)))
        self.assertLessEqual(set(snow_window_ends("ukmo", 168)), set(diagnostic_ends(0, 168)))
        with self.assertRaises(ValueError):
            snow_window_ends("icon", 99)

    def test_chain_settles_whole_windows_and_resumes_inside_one(self):
        for model, hour in (("icon", 120), ("ecmwf", 252), ("aifs", 108)):
            with self.subTest(model=model), tempfile.TemporaryDirectory() as root:
                current, metadata = self.fields(root, model, hour)
                window, total = expected([0, *snow_window_ends(model, hour)], hour)
                np.testing.assert_allclose(current["snowfall_depth_diagnostic"], window, rtol=1e-4)
                np.testing.assert_allclose(current["total_snowfall_depth_diagnostic"], total, rtol=1e-4)
                np.testing.assert_allclose(current["total_snowfall_water_equivalent"], hour * ONES)
                self.assertIn("display window", metadata["ratio_convention"])
                only, _ = self.fields(root + "/window", model, hour, cumulative=False)
                np.testing.assert_allclose(only["snowfall_depth_diagnostic"], window, rtol=1e-4)
        with tempfile.TemporaryDirectory() as root:
            self.fields(root, "icon", 120)
            extra = ExtraFields(root, "icon", NEW)
            for path in extra.checkpoints.rglob("snow/120.npz"):
                path.unlink()
            extra.root.joinpath("120").joinpath("winter-v2-kma-window.npz").unlink()
            self.assertIsNotNone(extra.checkpoint(snow_checkpoint_name(extra, "snow/117.npz")))
            again, _ = self.fields(root, "icon", 120)
            np.testing.assert_allclose(again["total_snowfall_depth_diagnostic"],
                                       expected([0, *snow_window_ends("icon", 120)], 120)[1], rtol=1e-4)

    def test_earlier_cycles_keep_the_native_steps(self):
        with tempfile.TemporaryDirectory() as root:
            current, _ = self.fields(root, "icon", 108, cycle=OLD)
            np.testing.assert_allclose(current["snowfall_depth_diagnostic"], 4 * 99)
            self.assertEqual(snow_checkpoint_name(ExtraFields(root, "icon", OLD), "snow/003.npz"), "snow/003.npz")
            self.assertEqual(snow_checkpoint_name(ExtraFields(root, "gfs", NEW), "snow/003.npz"),
                             "gfs-hourly-v2/kma-window-v1/snow/003.npz")

    def test_ukmo_uses_the_same_windows(self):
        class Native:
            def value(self, hour, token, unit, **kwargs):
                duration = kwargs.get("duration")
                if token.startswith("precipitation_accumulation"):
                    value = rain_between(hour - duration, hour) / 1000
                elif token.startswith("temperature"):
                    value = temperature(hour) + 273.15
                else:
                    value = .8 if token.startswith("relative_humidity") else 0.
                return value * ONES

            def field(self, hour, token, levels=(), **kwargs):
                return {"value_850": (temperature_850(hour) + 273.15) * ONES, "flag_850": ONES * 0}, {}

        for hour in (48, 90, 108, 168):
            with self.subTest(hour=hour), tempfile.TemporaryDirectory() as root:
                diagnostics = WinterDiagnostics(root, NEW, base(), hour)
                diagnostics.native = Native()
                self.assertEqual(diagnostics.version, KMA_WINDOW_DIAGNOSTIC_VERSION)
                diagnostics.prefix(hour - 6 if hour > 84 else hour - 3)  # resume from here, inside a 12 h window
                arrays, rain, _ = diagnostics.fields(accumulation_hours("ukmo", hour), cumulative=True)
                window, total = expected([0, *snow_window_ends("ukmo", hour)], hour)
                np.testing.assert_allclose(arrays["snowfall_depth_diagnostic"], window, rtol=1e-4)
                np.testing.assert_allclose(arrays["total_snowfall_depth_diagnostic"], total, rtol=1e-4)
                np.testing.assert_allclose(rain, rain_between(0, hour), rtol=1e-6)
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(WinterDiagnostics(root, OLD, base(), 48).version, RAIN_SPLIT_DIAGNOSTIC_VERSION)


if __name__ == "__main__":
    unittest.main()
