import json
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np

from public_charts.extended_sources import ExtraFields, ptype_snow_fraction, snow_step
from public_charts.sources import Decoded, NotReady, Provider, SnowfallUnavailable


def index(*params):
    return "\n".join(json.dumps({"param": param, "levtype": "sfc", "_offset": 0, "_length": 10})
                     for param in params).encode()


class EcmwfSnowfallInventoryTests(unittest.TestCase):
    def provider(self, inventory):
        provider = Provider("ecmwf", Mock())
        provider._inventory = Mock(return_value=inventory)
        provider.client.get.return_value = b"grib"
        return provider

    def test_complete_inventory_without_sf_is_reported_as_unavailable_snowfall(self):
        provider = self.provider(index("tp", "2t", "ptype", "sd", "sd"))
        with self.assertRaises(SnowfallUnavailable):
            provider._ecmwf_file("https://x/f.grib2", "2026113018", 6, {"snowfall_water_equivalent"})

    def test_incomplete_inventory_stays_an_ordinary_retry(self):
        provider = self.provider(index("2t", "msl"))
        with self.assertRaises(NotReady) as error:
            provider._ecmwf_file("https://x/f.grib2", "2026113018", 6, {"snowfall_water_equivalent"})
        self.assertNotIsInstance(error.exception, SnowfallUnavailable)
        provider = self.provider(index("tp", "2t"))
        with self.assertRaises(NotReady) as error:
            provider._ecmwf_file("https://x/f.grib2", "2026113018", 6, {"snowfall_water_equivalent", "temperature_850"})
        self.assertNotIsInstance(error.exception, SnowfallUnavailable)

    def test_precipitation_type_is_selected_from_the_inventory(self):
        provider = self.provider(index("tp", "ptype"))
        with patch("public_charts.sources.decode", return_value="decoded") as decode:
            result = provider._ecmwf_file("https://x/f.grib2", "2026113018", 6, {"precipitation_type"})
        self.assertEqual(result, {"precipitation_type": "decoded"})
        self.assertEqual(decode.call_args.args[3], "precipitation_type")

    def test_mirrors_keep_the_unavailable_snowfall_signal(self):
        import requests
        failures = [requests.ReadTimeout(), SnowfallUnavailable("no sf"), NotReady("404")]
        with self.assertRaises(SnowfallUnavailable):
            Provider._mirrors(["a", "b", "c"], Mock(side_effect=failures))


class EcmwfSnowfallFallbackTests(unittest.TestCase):
    def test_ptype_solid_fraction(self):
        codes = np.array([0, 1, 3, 5, 6, 7, 8, 12, 5.0000001])
        np.testing.assert_array_equal(ptype_snow_fraction(codes), [0, 0, 0, 1, 1, .5, 1, 0, 1])

    def test_snow_step_diagnoses_snow_only_when_sf_is_not_disseminated(self):
        latitude, longitude = np.array([35., 36.]), np.array([127., 128.])
        ones = np.ones((2, 2))
        rain = np.array([[2., 2.], [2., 4.]])
        codes = np.array([[1., 5.], [7., 6.]])
        native = np.array([[0., 1.5], [.5, 3.]])
        surface = {"latitude": latitude, "longitude": longitude, "temperature_2m": ones*268.,
                   "relative_humidity_2m": ones*90, "surface_pressure": ones*101000}

        def run(model, sf_available):
            def get(hour, key, **kwargs):
                if key == "snowfall_water_equivalent":
                    if not sf_available:
                        raise SnowfallUnavailable("no sf")
                    return Decoded(native, latitude, longitude, {"startStep": 0, "endStep": 3})
                values = codes if key == "precipitation_type" else ones*260
                return Decoded(values, latitude, longitude, {"startStep": 3, "endStep": 3})

            def prefetch(hour, keys, **kwargs):
                if "snowfall_water_equivalent" in keys and not sf_available:
                    raise SnowfallUnavailable("no sf")

            with tempfile.TemporaryDirectory() as root:
                extra = ExtraFields(root, model, "2026113018")
                with patch.object(extra, "prefetch", side_effect=prefetch) as prefetched, \
                        patch.object(extra, "get", side_effect=get), \
                        patch("public_charts.extended_sources.near_surface_fields", return_value=surface), \
                        patch("public_charts.extended_sources.collect_rainfall",
                              return_value=(rain, Decoded(rain, latitude, longitude, {}), [])):
                    return snow_step(extra, 3, 3), prefetched

        step, prefetched = run("ecmwf", False)
        np.testing.assert_allclose(step["snowfall_water_equivalent"], [[0, 2], [1, 4]])
        self.assertEqual(float(step["snowfall_diagnostic"]), 1.)
        self.assertIn(("temperature_850", "precipitation_type"), [call.args[1] for call in prefetched.call_args_list])

        step, _ = run("ecmwf", True)
        np.testing.assert_allclose(step["snowfall_water_equivalent"], native)
        self.assertEqual(float(step["snowfall_diagnostic"]), 0.)

        with self.assertRaises(SnowfallUnavailable):
            run("cmc", False)


if __name__ == "__main__":
    unittest.main()
