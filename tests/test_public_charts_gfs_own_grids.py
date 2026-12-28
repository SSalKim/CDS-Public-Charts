"""GFS surface fields on the native sflux grid, MSLP and pressure levels on 0.25 deg (policy.gfs_own_grids)."""
import tempfile
import unittest
from unittest import mock

import numpy as np

from public_charts import extended_sources, plotter, policy, producer
from public_charts.moisture import dewpoint_from_specific_humidity, product_arrays, surface_specific_humidity
from public_charts.sources import Decoded, NotReady, product_fields

NEW = policy.GFS_OWN_GRIDS_CUTOVER
OLD = "2026122906"
FINE = (np.linspace(20., 50., 121), np.linspace(105., 145., 161))
COARSE = (np.linspace(20., 50., 61), np.linspace(105., 145., 81))


def base():
    lat, lon = np.meshgrid(*COARSE, indexing="ij")
    return {"latitude": COARSE[0], "longitude": COARSE[1], "terrain_height": np.zeros(lat.shape),
            "pressure_msl": 101500. + 1500 * np.exp(-((lat - 37) ** 2 + (lon - 127) ** 2) / 20),
            "wind_u_500": np.full(lat.shape, 20.), "wind_v_500": np.zeros(lat.shape),
            "temperature_850": np.full(lat.shape, 270.)}


def sflux(keys):
    shape = len(FINE[0]), len(FINE[1])
    values = {"temperature_2m": 280., "specific_humidity_2m": .004, "surface_pressure": 100500., "wind_u_10m": 5.,
              "wind_v_10m": 5., "precipitable_water": 12.}
    ripple = np.linspace(0, 1, shape[1])[None, :]
    return {key: Decoded((values[key] * (1 + .01 * ripple) * np.ones(shape)).astype(np.float32), *FINE, {"endStep": 24})
            for key in keys}


class GfsOwnGridTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name

    def fields(self):
        extra = extended_sources.ExtraFields(self.root, "gfs", NEW)
        with mock.patch.object(extra.provider, "sflux_surface", side_effect=lambda cycle, hour, keys: sflux(keys)) as fetch:
            result = extended_sources.gfs_product_fields(extra, base(), 24)
            extended_sources.gfs_product_fields(extra, base(), 24)
        fetch.assert_called_once()   # one inventory, then the lead's own files
        return result

    def test_only_gfs_mixed_grid_charts_change_from_the_cutover(self):
        self.assertLess(OLD, NEW)
        self.assertIn("precipitable_water", product_fields("gfs", OLD))
        self.assertEqual(product_fields("gfs", NEW), set())
        self.assertEqual(product_fields("ecmwf", NEW), product_fields("ecmwf", OLD))
        for product in policy.SURFACE_PRODUCTS:
            for domain in ("asia", "hkor"):
                self.assertEqual(policy.render_version(NEW, "gfs", product, domain)
                                 - policy.render_version(OLD, "gfs", product, domain), policy.GFS_OWN_GRIDS_RENDER_STEP)
                self.assertEqual(policy.render_version(NEW, "icon", product, domain),
                                 policy.render_version(OLD, "icon", product, domain))
        for product, step in (("acptot", policy.GFS_OWN_GRIDS_RENDER_STEP), ("acrain", policy.GFS_OWN_GRIDS_RENDER_STEP),
                              ("gph500", 0), ("ept925", 0)):
            self.assertEqual(policy.render_version(NEW, "gfs", product, "hkor")
                             - policy.render_version(OLD, "gfs", product, "hkor"), step, product)
            self.assertEqual(policy.render_version(NEW, "cmc", product, "hkor"), policy.render_version(OLD, "cmc", product, "hkor"))

    def winter(self, cycle, model="gfs"):
        """prepare_diagnostic's fields for a lead whose snow diagnostics sit on the fine grid."""
        lat, _ = np.meshgrid(*COARSE, indexing="ij")
        source = {**base(), "geopotential_925": (780 + 5 * (lat - 38)) * 9.80665, "geopotential_850": (1500 + 5 * (lat - 38)) * 9.80665,
                  "temperature_925": 273.15 - (lat - 38), "wind_u_925": np.full(lat.shape, 10.), "wind_v_925": np.zeros(lat.shape)}
        fine = {key: field.values for key, field in sflux(("temperature_2m",)).items()}
        snow = {"latitude": FINE[0], "longitude": FINE[1], **fine, "wet_bulb_2m": fine["temperature_2m"] - 279.,
                **{key: np.full(fine["temperature_2m"].shape, 2.) for key in
                   ("precipitation", "snowfall_water_equivalent", "snowfall_depth_diagnostic")}}
        thousand = Decoded(np.full(lat.shape, 210 * 9.80665), *COARSE, {})
        with mock.patch.object(producer, "winter_fields", return_value=(producer.crop(snow, "hkor"), {})), \
                mock.patch.object(producer.ExtraFields, "get", return_value=thousand):
            return producer.prepare_diagnostic(model, cycle, 24, self.root, source, None, None, cumulative=False)[0]

    def test_winter_panels_draw_pressure_levels_from_the_coarse_grid_alone(self):
        # The fine-grid fields here hold no MSLP or 925 hPa field at all, so a panel that still read them would fail.
        fields = self.winter(NEW)
        self.assertNotIn("pressure_msl", fields)
        self.assertLess(len(fields["coarse"]["latitude"]), len(fields["latitude"]))
        for product in ("acptot", "acptot_snow", "acptot_snowdepth"):
            with self.subTest(product=product):
                plotter.render(fields, NEW, 24, product, "hkor", None, model_name="GFS", physical_barb_spacing=True,
                               precipitation_field="precipitation", profile=plotter.PUBLIC_PROFILE, model_id="gfs",
                               return_frame=True, panel=True)

    def test_other_models_and_older_cycles_keep_one_grid(self):
        self.assertNotIn("coarse", self.winter(OLD))
        self.assertNotIn("coarse", self.winter(NEW, model="cmc"))

    def test_dewpoint_inverts_the_humidity_of_the_same_module(self):
        dew, pressure = np.array([233.15, 273.15, 298.15]), np.array([60000., 100000., 101000.])
        np.testing.assert_allclose(dewpoint_from_specific_humidity(surface_specific_humidity(dew, pressure), pressure),
                                   dew, atol=.01)
        self.assertTrue(np.isfinite(dewpoint_from_specific_humidity([0.], [50000.])).all())

    def test_fields_keep_both_grids_as_published(self):
        fields, source = self.fields(), base()
        self.assertEqual(fields["precipitable_water"].shape, (121, 161))
        np.testing.assert_array_equal(fields["coarse"]["pressure_msl"], source["pressure_msl"])
        self.assertNotIn("pressure_msl", fields)
        self.assertNotIn("specific_humidity_2m", fields)
        korea = producer.crop(product_arrays("gfs", NEW, fields), "hkor")
        for part in (korea, korea["coarse"]):
            self.assertTrue(part["latitude"].min() >= 29 and part["latitude"].max() <= 45)
        self.assertEqual(korea["dewpoint_2m"].shape, (len(korea["latitude"]), len(korea["longitude"])))
        self.assertEqual(korea["coarse"]["pressure_msl"].shape,
                         (len(korea["coarse"]["latitude"]), len(korea["coarse"]["longitude"])))

    def test_pressure_is_drawn_on_its_own_grid_and_the_surface_on_sflux(self):
        korea = producer.crop(product_arrays("gfs", NEW, self.fields()), "hkor")
        for product in policy.SURFACE_PRODUCTS:
            drawn, centres = [], []
            on_map, candidates = plotter.on_map, plotter.extrema_candidates
            def record(grid, value):
                drawn.append((len(grid["latitude"]), float(np.nanmax(value))))
                return on_map(grid, value)
            def find(value, latitude, longitude, *args, **kwargs):
                centres.append((len(latitude), float(np.nanmax(value))))
                return candidates(value, latitude, longitude, *args, **kwargs)
            with self.subTest(product=product), mock.patch.object(plotter, "on_map", side_effect=record), \
                    mock.patch.object(plotter, "extrema_candidates", side_effect=find):
                plotter.render(korea, NEW, 24, product, "hkor", None, model_name="GFS", physical_barb_spacing=True,
                               profile=plotter.PUBLIC_PROFILE, model_id="gfs", return_frame=True)
            fine, coarse = len(korea["latitude"]), len(korea["coarse"]["latitude"])
            for calls in (drawn, centres):
                self.assertEqual({count for count, top in calls if top > 900}, {coarse})
                self.assertEqual({count for count, top in calls if top < 900}, {fine})

    def test_missing_sflux_leaves_the_lead_pending_after_its_other_charts(self):
        published = []
        existing = {key for key in policy.expected_keys("gfs", NEW, 24)
                    if not any(f"/{product}/" in key for product in policy.SURFACE_PRODUCTS)}
        fields = {**base(), "precipitation": np.zeros((61, 81))}
        with mock.patch.object(producer, "collect", return_value=(fields, {}, {})), \
                mock.patch.object(producer, "gfs_product_fields", side_effect=NotReady("no sflux")):
            result = producer.produce_lead("gfs", NEW, 24, self.root, existing,
                                           lambda *args, **kwargs: published.append(args))
        self.assertFalse(result["complete"])
        self.assertEqual(result["pending"], "no sflux")
        self.assertEqual(published, [])


if __name__ == "__main__":
    unittest.main()
