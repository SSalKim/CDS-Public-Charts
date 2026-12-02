import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from public_charts import policy
from public_charts.quality import (GRAVITY,MODEL_TERRAIN_KM,UKMO_KOREA_BELOW_GROUND_KM,below_ground_levels,
                                   display_fields)
from public_charts.ukmo import DIAGNOSTIC_VERSION,WinterDiagnostics,produce_ukmo
from public_charts_run import current_render_keys

BEFORE,AFTER=policy.UKMO_BELOW_GROUND_CUTOVER[:8]+"06",policy.UKMO_BELOW_GROUND_CUTOVER


def base():
    ones=np.ones((2,2))
    below=np.array([[True,True],[True,False]])
    return {"latitude":np.array([35.,36.]),"longitude":np.array([127.,128.]),
            "pressure_msl":ones*101000,"terrain_height":ones*0,"temperature_2m":ones*268,
            "relative_humidity_2m":ones*90,"surface_pressure":ones*100000,
            **{f"valid_{level}":below.copy() for level in (200,300,500,700,850,925)}}


class Native:
    """One cell (1,1) where 850 hPa lies below ground."""
    def value(self,hour,token,unit,**kwargs):
        if token=="snowfall_rate": return np.full((2,2),.002/3600)
        if token.startswith("snowfall_rate_from_convection"): return np.zeros((2,2))
        if token.startswith("precipitation_accumulation"): return np.full((2,2),.001*kwargs["duration"])
        if token=="temperature_at_screen_level": return np.full((2,2),268.)
        if token=="relative_humidity_at_screen_level": return np.full((2,2),.9)
        raise AssertionError(token)

    def field(self,hour,token,levels,**kwargs):
        return {"value_850":np.full((2,2),260.),"flag_850":np.array([[0,0],[0,1]])},{}


def diagnostics(root,cycle,hour=15):
    diag=WinterDiagnostics(root,cycle,base(),hour)
    diag.native=Native()
    return diag


class UkmoBelowGroundTests(unittest.TestCase):
    def test_render_version_moves_ukmo_only_from_the_cutover(self):
        step=policy.UKMO_BELOW_GROUND_RENDER_STEP
        for product,domain in (("gph500","asia"),("ept925","hkor"),("acrain","hkor")):
            self.assertEqual(policy.render_version(AFTER,"ukmo",product,domain),
                             policy.render_version(BEFORE,"ukmo",product,domain)+step)
            self.assertEqual(policy.render_version(AFTER,"gfs",product,domain),
                             policy.render_version(BEFORE,"gfs",product,domain))
        old=policy.render_version(BEFORE,"ukmo","ept925","hkor")
        rows={"before":{"model":"ukmo","cycle":BEFORE,"product":"ept925","domain":"hkor","render_version":old},
              "after":{"model":"ukmo","cycle":AFTER,"product":"ept925","domain":"hkor","render_version":old}}
        # Charts from the cutover cycle on were drawn with the holes and are rerendered.
        self.assertEqual(current_render_keys(rows),{"before"})

    def test_sr_depth_keeps_cells_where_850_is_below_ground_from_the_cutover(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(diagnostics(root,BEFORE).step(15)["sr_valid"][1,1])
        with tempfile.TemporaryDirectory() as root:
            step=diagnostics(root,AFTER).step(15)
            self.assertTrue(step["sr_valid"].all())
            self.assertGreater(step["depth"][1,1],0)

    def test_steps_cached_under_the_old_rule_are_not_reused(self):
        with tempfile.TemporaryDirectory() as root:
            diag=diagnostics(root,AFTER)
            stale={"rain":np.full((2,2),3.),"swe":np.full((2,2),3.),"raw_swe":np.full((2,2),3.),
                   "depth":np.full((2,2),9.),"sr_valid":np.array([[True,True],[True,False]])}
            diag.save_checkpoint(f"{DIAGNOSTIC_VERSION}/steps/015.npz",stale)
            diag.save_checkpoint(f"{DIAGNOSTIC_VERSION}/totals/015.npz",stale)
            self.assertTrue(diag.step(15)["sr_valid"].all())
            self.assertTrue(diag.prefix(15)["sr_valid"].all())

    def test_winter_composites_stop_masking_925_from_the_cutover(self):
        with tempfile.TemporaryDirectory() as root:
            _,_,masks=diagnostics(root,BEFORE,6).fields(6,cumulative=False)
            self.assertIn(925,masks)
            self.assertFalse(masks["snowfall_depth_diagnostic"][1,1])
        with tempfile.TemporaryDirectory() as root:
            _,_,masks=diagnostics(root,AFTER,6).fields(6,cumulative=False)
            self.assertNotIn(925,masks)
            self.assertTrue(masks["snowfall_depth_diagnostic"].all())
            self.assertTrue(masks["total_snowfall_depth_diagnostic"].all())

    def test_pressure_level_charts_are_not_blanked_from_the_cutover(self):
        def masks_drawn(cycle):
            seen=[]
            def picture(*args,**kwargs):
                if kwargs.get("field_masks"): seen.append(set(kwargs["field_masks"]))
                return Image.fromarray(np.tile(np.array([0,255],dtype=np.uint8),(16,8))).convert("RGB")
            with tempfile.TemporaryDirectory() as root, \
                 patch("public_charts.ukmo.collect_ukmo",return_value=(base(),{"sources":[]},{})), \
                 patch("public_charts.ukmo.RainDiagnostics.window",return_value=np.zeros((2,2))), \
                 patch("public_charts.ukmo.WinterDiagnostics.fields",return_value=(base(),np.zeros((2,2)),{})), \
                 patch("public_charts.plotter.render",side_effect=picture):
                self.assertTrue(produce_ukmo(cycle,0,root,set(),lambda *args,**kwargs:None)["complete"])
            return set().union(*seen)
        # 06/18Z leads draw the full UKMO catalogue, pressure levels included.
        self.assertEqual(masks_drawn(BEFORE),{200,300,500,700,850,925})
        self.assertEqual(masks_drawn(AFTER[:8]+"18"),set())

    def test_korea_map_smooths_only_ukmo_levels_below_the_terrain_from_the_cutover(self):
        # UKMO's own grid spacing (0.094 x 0.141 degrees).
        latitude,longitude=np.arange(35,45,.09375),np.arange(122,132,.140625)
        shape=(len(latitude),len(longitude))
        terrain=np.zeros(shape); terrain[50:56,33:39]=2000.
        # A grid-scale warm spike in the extrapolated 925 hPa temperature, 750 m above sea level.
        temperature=np.full(shape,270.); temperature[53,36]=280.
        fields={"latitude":latitude,"longitude":longitude,"terrain_height":terrain,
                "geopotential_925":np.full(shape,750*GRAVITY),"temperature_925":temperature,
                "pressure_msl":np.full(shape,101000.)}
        drawn=display_fields(fields,AFTER,"hkor",model_id="ukmo")
        korea=below_ground_levels(fields,UKMO_KOREA_BELOW_GROUND_KM)["temperature_925"]
        self.assertTrue(np.array_equal(drawn["temperature_925"],korea))
        # Lightly: the spike is damped, yet far less than with the Asia map's width.
        asia=below_ground_levels(fields,MODEL_TERRAIN_KM["ukmo"])["temperature_925"]
        self.assertLess(drawn["temperature_925"][53,36],279)
        self.assertGreater(drawn["temperature_925"][53,36]-270,3*(asia[53,36]-270))
        # Lowland cells and MSLP keep their published values on the Korea map.
        self.assertTrue(np.array_equal(drawn["temperature_925"][:40],temperature[:40]))
        self.assertIs(drawn["pressure_msl"],fields["pressure_msl"])
        self.assertIs(display_fields(fields,BEFORE,"hkor",model_id="ukmo"),fields)
        self.assertIs(display_fields(fields,AFTER,"hkor",model_id="gfs"),fields)


if __name__=="__main__": unittest.main()
