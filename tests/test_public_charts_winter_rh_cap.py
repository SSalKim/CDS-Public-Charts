import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from public_charts import policy
from public_charts.diagnostics import snow_ratio,surface_snow_possible
from public_charts.extended_sources import ExtraFields,snow_step
from public_charts.sources import Decoded
from public_charts.ukmo import WinterDiagnostics

AFTER,BEFORE=policy.WINTER_RH_CAP_CUTOVER,"2026121018"


class Supersaturated:
    """UKMO screen humidity of 115 % in every cell at -5 C."""
    def value(self,hour,token,unit,**kwargs):
        if token=="snowfall_rate": return np.full((2,2),.002/3600)
        if token.startswith("snowfall_rate_from_convection"): return np.zeros((2,2))
        if token.startswith(("precipitation_accumulation","rainfall_accumulation")):
            return np.full((2,2),.001*kwargs["duration"] if token.startswith("precipitation") else 0.)
        if token.startswith("temperature_at_screen_level"): return np.full((2,2),268.15)
        if token=="relative_humidity_at_screen_level": return np.full((2,2),1.15)
        raise AssertionError(token)

    def field(self,hour,token,levels,**kwargs):
        return {"value_850":np.full((2,2),263.15),"flag_850":np.zeros((2,2))},{}


class WinterHumidityCapTests(unittest.TestCase):
    def test_capped_humidity_decides_as_100_percent(self):
        rain,temperature,humidity=np.ones(3),np.array([-5.,.9,-5.]),np.array([110.,110.,np.nan])
        np.testing.assert_array_equal(surface_snow_possible(rain,temperature,humidity),[False,False,False])
        np.testing.assert_array_equal(surface_snow_possible(rain,temperature,humidity,cap_humidity=True),
                                      [True,False,False])
        capped=snow_ratio(10.,-5.,115.,-10.,cap_humidity=True)[1]
        self.assertEqual(capped,snow_ratio(10.,-5.,100.,-10.)[1])
        self.assertGreater(capped,0)
        np.testing.assert_array_equal(humidity,[110.,110.,np.nan])

    def test_native_models_use_the_cap_from_the_cutover_and_keep_the_humidity(self):
        latitude,longitude=np.array([35.,36.]),np.array([127.,128.])
        ones=np.ones((2,2))
        surface={"latitude":latitude,"longitude":longitude,"temperature_2m":ones*268,
                 "relative_humidity_2m":ones*102,"surface_pressure":ones*101000}
        def get(hour,key,**kwargs):
            return Decoded(ones*(260 if key=="temperature_850" else 1),latitude,longitude,{"startStep":0,"endStep":3})
        for cycle,has_depth in ((BEFORE,False),(AFTER,True)):
            for model in ("cmc","icon"):
                with self.subTest(model=model,cycle=cycle),tempfile.TemporaryDirectory() as root:
                    extra=ExtraFields(root,model,cycle)
                    with patch.object(extra,"prefetch"),patch.object(extra,"get",side_effect=get), \
                         patch("public_charts.extended_sources.near_surface_fields",return_value=surface), \
                         patch("public_charts.extended_sources.collect_rainfall",
                               return_value=(ones*5,Decoded(ones,latitude,longitude,{}),[])):
                        step=snow_step(extra,3,3)
                    self.assertEqual(bool((step["snowfall_depth_diagnostic"]>0).all()),has_depth)
                    np.testing.assert_allclose(step["relative_humidity_2m"],102.)

    def test_ukmo_supersaturated_cells_are_kept_from_the_cutover(self):
        ones=np.ones((2,2))
        base={"latitude":np.array([35.,36.]),"longitude":np.array([127.,128.]),"temperature_2m":ones*268.15,
              "relative_humidity_2m":ones*115,"surface_pressure":ones*100000,"pressure_msl":ones*101000}
        for cycle,kept in ((BEFORE,False),(AFTER,True)):
            with self.subTest(cycle=cycle),tempfile.TemporaryDirectory() as root:
                diagnostics=WinterDiagnostics(root,cycle,base,3)
                diagnostics.native=Supersaturated()
                step=diagnostics.step(3)
                self.assertEqual(bool(step["sr_valid"].all()),kept)
                self.assertTrue((step["depth"]>0).all())
                _,_,masks=diagnostics.fields(3,cumulative=False)
                self.assertEqual(bool(masks["wet_bulb_2m"].all()),kept)
                self.assertEqual(bool(masks["snowfall_depth_diagnostic"].all()),kept)

    def test_ukmo_masks_saved_before_the_cap_are_dropped(self):
        ones=np.ones((2,2))
        base={"latitude":np.array([35.,36.]),"longitude":np.array([127.,128.]),"temperature_2m":ones*268.15,
              "relative_humidity_2m":ones*90,"surface_pressure":ones*100000,"pressure_msl":ones*101000}
        masked={"rain":ones,"swe":ones,"raw_swe":ones,"depth":ones,"sr_valid":np.zeros((2,2),dtype=bool)}
        with tempfile.TemporaryDirectory() as root:
            diagnostics=WinterDiagnostics(root,AFTER,base,3)
            diagnostics.native=Supersaturated()
            diagnostics.save_checkpoint(f"{diagnostics.version}/steps/003.npz",masked)
            _,_,masks=diagnostics.fields(3,cumulative=True)
            self.assertTrue(masks["snowfall_depth_diagnostic"].all())
            self.assertTrue(masks["total_snowfall_depth_diagnostic"].all())


if __name__=="__main__":
    unittest.main()
