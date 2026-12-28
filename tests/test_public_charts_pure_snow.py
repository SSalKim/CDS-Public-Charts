"""Nearly pure snow (policy.pure_snow, 12-28): the green hatch and the UKMO snowfall split."""
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from public_charts import extended_sources, policy
from public_charts.diagnostics import PURE_SNOW_SHARE, pure_snow_share
from public_charts.extended_sources import ExtraFields, snow_checkpoint_name, winter_fields
from public_charts.sources import Decoded, ncep_field
from public_charts.ukmo import PURE_SNOW_DIAGNOSTIC_VERSION, WinterDiagnostics, split_snowfall

NEW, OLD = policy.PURE_SNOW_CUTOVER, "2026122806"
LAT, LON = np.array([35., 36.]), np.array([127., 128.])
ONES = np.ones((2, 2))


def base():
    return {"latitude": LAT, "longitude": LON, "precipitation": ONES, "terrain_height": ONES * 0,
            "pressure_msl": ONES * 101000, "surface_pressure": ONES * 101000, "temperature_2m": ONES * 270,
            "relative_humidity_2m": ONES * 80, "valid_925": ONES > 0,
            **{key: ONES for key in ("geopotential_925", "geopotential_850", "temperature_925", "temperature_850",
                                     "wind_u_925", "wind_v_925")}}


class Share(unittest.TestCase):
    def test_threshold_and_packing_tolerance(self):
        share = pure_snow_share([[.96, .94, .3]], [[1., 1., .4]])
        np.testing.assert_array_equal(share >= PURE_SNOW_SHARE, [[True, False, False]])
        # 0.1 mm short on 0.4 mm is within ECMWF's 0.12 mm tp steps; on 4 mm it is 5% + 0.12 mm.
        share = pure_snow_share([[.3, 3.7, 3.5]], [[.4, 4., 4.]], .12)
        np.testing.assert_array_equal(share >= PURE_SNOW_SHARE, [[True, True, False]])

    def test_dry_cells_take_the_nearest_wet_share(self):
        share = pure_snow_share([[1., 0., 0., 0.]], [[1., 0., 0., 2.]])
        np.testing.assert_array_equal(share, [[1., 1., 0., 0.]])
        self.assertFalse(pure_snow_share(ONES * 0, ONES * 0).any())


class Ukmo(unittest.TestCase):
    def test_split(self):
        def split(p, ls, cs, lsr, cr, t):
            return float(split_snowfall(*(np.array([v]) for v in (p, ls, cs, lsr, cr, t)))[0])
        self.assertAlmostEqual(split(3., 1., .5, 1., 0., 274.), 2.)      # no convective rain: all the rest is snow
        self.assertAlmostEqual(split(3., 1., .5, 1., 3., 274.), .875)    # shared out by the two rates
        self.assertAlmostEqual(split(3., 1., .5, 0., 0., 275.), .5)      # no rate, warm: rain
        self.assertAlmostEqual(split(3., 1., .5, 0., 0., 270.), 2.)      # no rate, cold: snow
        self.assertAlmostEqual(split(1., 1.2, 1.5, 0., 0., 270.), 1.)    # never above the precipitation

    def test_step_reads_convective_rain_only_from_the_cutover(self):
        class Native:
            def __init__(self): self.tokens = set()
            def value(self, hour, token, unit, **kwargs):
                self.tokens.add(token)
                hours = kwargs.get("duration", 1)
                rate = 1 / 3600000  # 1 mm/h
                return ONES * next(value for name, value in (
                    ("snowfall_rate_from_convection", 0.), ("snowfall_rate", rate), ("rainfall_rate_from_convection", rate),
                    ("precipitation_accumulation", .003 * hours), ("rainfall_accumulation", .001 * hours),
                    ("temperature_at_screen_level", 274.), ("relative_humidity_at_screen_level", .9)) if token.startswith(name))
            def field(self, hour, token, levels, **kwargs):
                return {"value_850": ONES * 268., "flag_850": np.zeros((2, 2))}, {}
        for cycle, snow, share in ((NEW, 3., 1 / 3), (OLD, 3., None)):
            with self.subTest(cycle), tempfile.TemporaryDirectory() as root:
                diagnostic = WinterDiagnostics(root, cycle, base(), 6)
                diagnostic.native = Native()
                self.assertEqual(diagnostic.version == PURE_SNOW_DIAGNOSTIC_VERSION, cycle == NEW)
                arrays = diagnostic.fields(3, cumulative=False)[0]
                np.testing.assert_allclose(arrays["snowfall_water_equivalent"], snow)
                self.assertEqual("rainfall_rate_from_convection" in diagnostic.native.tokens, cycle == NEW)
                if share is None:
                    self.assertNotIn("pure_snow_share", arrays)
                else:
                    np.testing.assert_allclose(arrays["pure_snow_share"], share)


class Models(unittest.TestCase):
    def test_names_change_at_the_cutover_only(self):
        with tempfile.TemporaryDirectory() as root:
            for cycle, inside in ((NEW, True), (OLD, False)):
                self.assertEqual("pure-snow-v1/" in snow_checkpoint_name(ExtraFields(root, "icon", cycle), "steps/003.npz"), inside)
        step = lambda product: (policy.render_version(NEW, "icon", product, "hkor")
                                - policy.render_version(OLD, "icon", product, "hkor"))
        self.assertEqual(step("acrain"), policy.PURE_SNOW_RENDER_STEP)
        # Only acptot carries the hatch, so only its charts drawn before #226 are drawn again.
        for product in ("acptot", "acptot1"):
            self.assertEqual(step(product), policy.PURE_SNOW_RENDER_STEP + policy.PURE_SNOW_EDGE_RENDER_STEP)
        drawn = {"model": "icon", "cycle": NEW, "domain": "hkor"}
        before = policy.render_version(NEW, "icon", "acptot", "hkor") - policy.PURE_SNOW_EDGE_RENDER_STEP
        self.assertFalse(policy.render_is_current({**drawn, "product": "acptot", "render_version": before}))
        self.assertTrue(policy.render_is_current({**drawn, "product": "acrain",
                                                  "render_version": policy.render_version(NEW, "icon", "acrain", "hkor")}))
        self.assertEqual(policy.render_version(NEW, "icon", "gph500", "asia"), policy.render_version(OLD, "icon", "gph500", "asia"))
        self.assertEqual(ncep_field({"parameter": "CPOFP", "level": "surface", "description": ""}), "frozen_precipitation_percent")

    def test_window_share_comes_from_window_sums(self):
        def step(extra, end, cadence):
            snow = 1. if end == 90 else 3.   # 87: 3 of 3 mm, 90: 1 of 2 mm -> 4/5 over the 6 h window
            return {"latitude": LAT, "longitude": LON, "temperature_2m": 270 * ONES, "relative_humidity_2m": 80 * ONES,
                    "surface_pressure": 101000 * ONES, "snow_ratio": ONES, "snowfall_water_equivalent": snow * ONES,
                    "snowfall_depth_diagnostic": ONES, "interval_rain": ONES, "temperature_850_c": -9 * ONES,
                    "phase_snow": snow * ONES, "phase_rain": (3. if end == 87 else 2.) * ONES, "phase_error": np.array(0.)}
        with tempfile.TemporaryDirectory() as root, patch.object(extended_sources, "snow_step", step), \
                patch.object(ExtraFields, "get", lambda self, hour, key, **_: Decoded(ONES, LAT, LON, {})):
            result = winter_fields(ExtraFields(root, "icon", NEW), base(), 90, 6, cumulative=False)[0]
        np.testing.assert_allclose(result["pure_snow_share"], .8)
        self.assertFalse([key for key in result if key.startswith("phase_")])

    def test_gfs_weights_rain_by_the_mean_of_both_ends(self):
        percent = {4: -50., 5: 100., 6: 50.}   # 3 h carries -50 too: hour 4 has no precipitation at either end
        class Extra:
            model, cycle, provider = "gfs", NEW, None
            def check_budget(self): pass
            def prefetch(self, *_, **__): pass
            def get(self, step, key, *, sflux=False):
                assert sflux   # the 0.25 deg file blends the -50 of dry cells into their neighbours
                value = {"frozen_precipitation_percent": percent.get(step, -50.), "temperature_2m": 263.,
                         "specific_humidity_2m": .001, "surface_pressure": 101000.}[key]
                return Decoded(ONES * value, LAT, LON, {})
        rain = lambda provider, cycle, end, duration: (ONES * 1., Decoded(ONES, LAT, LON, {}), [])
        with patch.object(extended_sources, "collect_rainfall", rain):
            total = extended_sources.gfs_frozen_rain(Extra(), 6, 3, LAT, LON)
        np.testing.assert_allclose(total, 1. + 1. + .75)   # cold and dry: KMA rule says snow

    def test_aigfs_chance_of_snow(self):
        def chance(t, t925):
            return float(extended_sources.aigfs_snow_chance({"temperature_2m": ONES * t, "relative_humidity_2m": ONES * 90,
                                                             "surface_pressure": ONES * 100000}, ONES * t925)[0, 0])
        self.assertGreater(chance(271., -6.), extended_sources.AIGFS_PURE_SNOW_CHANCE)
        self.assertGreater(chance(275., -5.), .5)    # a mild surface under cold air, as on the islands
        self.assertLess(chance(275., 0.), .2)
        self.assertLess(chance(273., 3.), .2)        # a warm layer above a cold surface

    def test_aigfs_profile_chance_of_snow(self):
        def chance(t, wet925, wet850, rh=95, pressure=101500, wet1000=-9., dry=0.):
            """``dry``: how far the air at 925 and 850 hPa is above its wet bulb."""
            wet = {1000: ONES * wet1000, 925: ONES * wet925, 850: ONES * wet850}
            score = extended_sources.aigfs_profile_snow_score(
                {"temperature_2m": ONES * t, "relative_humidity_2m": ONES * rh, "surface_pressure": ONES * pressure},
                {level: value + (dry if level < 1000 else 0) for level, value in wet.items()}, wet)
            return float(1 / (1 + np.exp(-score[0, 0])))
        self.assertGreater(chance(271., -5., -10.), .85)
        self.assertGreater(chance(268., -5., -10.), extended_sources.AIGFS_PROFILE_PURE_SNOW_CHANCE)
        self.assertGreater(chance(275., -5., -12., 70), .5)     # a mild surface under cold air
        self.assertLess(chance(276., -1., -5.), .2)
        self.assertGreater(chance(276., -1., -5., 40), .5)      # dry air below: evaporation cools it
        # The surface and 850 hPa just below 0 C with a warm 925 hPa between them: rain or freezing rain.
        self.assertGreater(chance(272.85, -.5, -.5), .5)
        self.assertLess(chance(272.85, 1., -.5), .3)
        self.assertLess(chance(272.85, 2., -.5), .1)
        self.assertLess(chance(272., -2., 2.), .2)              # the warm layer at 850 hPa
        # A shallow cold layer: only 1000 hPa is above 0 C.
        self.assertGreater(chance(272.85, -.5, -3., wet1000=-.3), .6)
        self.assertLess(chance(272.85, -.5, -3., wet1000=1.), .4)
        self.assertLess(chance(272.85, -.5, -3., wet1000=2.), .12)
        # Wet bulbs below 0 C in dry air well above it, as over Gyeongsang on 30 Dec 2026: mostly rain.
        self.assertGreater(chance(274.65, -2.4, -6., rh=55), .7)
        self.assertLess(chance(274.65, -.3, -3.6, rh=55, dry=4.), .35)
        self.assertEqual(chance(272.85, -.5, -3., wet1000=2., pressure=100500), chance(272.85, -.5, -3., pressure=100500))
        # A mountain whose surface is above 925 hPa: the extrapolated warm air under the ground does not count.
        self.assertGreater(chance(272., 3., -2., pressure=88000), .6)
        self.assertGreater(chance(271., 6., 3., pressure=83000), .8)
        rising = [chance(272.85, value, -.5) for value in (-1., 0., .5, 1., 2.)]
        self.assertEqual(rising, sorted(rising, reverse=True))
        self.assertAlmostEqual(chance(272.85, -1e-6, -.5), chance(272.85, 1e-6, -.5), places=4)   # no step at 0 C

    def test_aigfs_level_wet_bulb(self):
        from public_charts.moisture import surface_specific_humidity
        humidity = surface_specific_humidity(ONES * 272.15, ONES * 92500)
        wet = extended_sources.aigfs_level_wet_bulb(925, ONES * 274.65, humidity)
        self.assertTrue(((wet > -1.) & (wet < 1.5)).all())
        saturated = extended_sources.aigfs_level_wet_bulb(925, ONES * 274.65, surface_specific_humidity(ONES * 274.65, ONES * 92500))
        np.testing.assert_allclose(saturated, 1.5, atol=.1)

    def test_aigfs_chance_changes_at_its_cutover_only(self):
        surface = {"latitude": LAT, "longitude": LON, "temperature_2m": 272.85 * ONES, "relative_humidity_2m": 95 * ONES,
                   "surface_pressure": 100000 * ONES}
        class Extra:
            model, provider = "aigfs", None
            def prefetch(self, *_, **__): pass
            def checkpoint(self, name): return None
            def get(self, step, key, **_):
                value = {"temperature_850": 270., "temperature_925": 275. if step == 90 else 270.,
                         "temperature_1000": 272., "specific_humidity_1000": .0033, "specific_humidity_850": .003, "specific_humidity_925": .0045 if step == 90 else .003}[key]
                return Decoded(ONES * value, LAT, LON, {})
        rain = lambda provider, cycle, end, duration: (ONES * 4., Decoded(ONES, LAT, LON, {}), [])
        def step(cycle):
            extra = Extra(); extra.cycle = cycle
            with patch.object(extended_sources, "collect_rainfall", rain), \
                    patch.object(extended_sources, "near_surface_fields", lambda extra, step: dict(surface)):
                return extended_sources.snow_step(extra, 90, 6)
        old = [extended_sources.aigfs_snow_chance(surface, ONES * (value - 273.15)) for value in (275., 270.)]
        wet = extended_sources.aigfs_level_wet_bulb
        def score(*level_925):
            air = {1000: (272., .0033), 925: level_925, 850: (270., .003)}
            return extended_sources.aigfs_profile_snow_score(
                surface, {level: (t - 273.15) * ONES for level, (t, _) in air.items()},
                {level: wet(level, t * ONES, q * ONES) for level, (t, q) in air.items()})
        ends = [score(275., .0045), score(270., .003)]
        before, after = step("2026122912"), step(policy.AIGFS_LEARNED_CUTOVER)
        np.testing.assert_allclose(before["snowfall_water_equivalent"], 4 * (old[0] + old[1]) / 2, rtol=1e-5)
        np.testing.assert_allclose(after["snowfall_water_equivalent"], 4 * (1 / (1 + np.exp(-(ends[0] + ends[1]) / 2)) - .05) / .95, rtol=1e-5)
        self.assertEqual(extended_sources.AIGFS_PROFILE_NO_SNOW_CHANCE, .05)
        np.testing.assert_allclose(after["snow_chance"], ends[0], rtol=1e-5)   # the next step takes it as its first end
        self.assertLess(float(ends[0].max()), -.8)

    def test_aigfs_snowfall_is_the_rain_times_the_mean_chance_of_both_ends(self):
        surface = {"latitude": LAT, "longitude": LON, "temperature_2m": 274.5 * ONES, "relative_humidity_2m": 95 * ONES,
                   "surface_pressure": 100000 * ONES}   # the KMA rule says rain here
        class Extra:
            model, cycle, provider = "aigfs", NEW, None
            def prefetch(self, *_, **__): pass
            def checkpoint(self, name): return None
            def get(self, step, key, **_):
                value = {"temperature_850": 262., "temperature_925": 263. if step == 90 else 268.}[key]
                return Decoded(ONES * value, LAT, LON, {})
        rain = lambda provider, cycle, end, duration: (ONES * 4., Decoded(ONES, LAT, LON, {}), [])
        with patch.object(extended_sources, "collect_rainfall", rain), \
                patch.object(extended_sources, "near_surface_fields", lambda extra, step: dict(surface)):
            step = extended_sources.snow_step(Extra(), 90, 6)
        ends = [extended_sources.aigfs_snow_chance(surface, ONES * (value - 273.15)) for value in (263., 268.)]
        np.testing.assert_allclose(step["snowfall_water_equivalent"], 4 * (ends[0] + ends[1]) / 2, rtol=1e-5)
        np.testing.assert_allclose(step["snow_chance"], ends[0], rtol=1e-5)
        np.testing.assert_array_equal(step["snow_expected"], 1.)      # the magenta area follows the snowfall
        np.testing.assert_array_equal(step["snowfall_depth_diagnostic"], 0.)   # the depth keeps the KMA rule


if __name__ == "__main__":
    unittest.main()
