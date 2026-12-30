from concurrent.futures import Future
import argparse
import io
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock,patch

import numpy as np
import requests

from public_charts import policy
from public_charts.kma_gate import KmaReleaseGate,image_header_valid
from public_charts.ukmo import NativeReader,WinterDiagnostics,bounded_swe,estimate_surface_pressure,source_url,PROFILE_LEVELS
from public_charts.sources import Decoded,SourceDeferred
from public_charts.extended_sources import ExtraFields,gfs_sampled_snow,snow_checkpoint_name
from public_charts_run import resolve_plan,run


NOW=datetime(2026,11,18,3,tzinfo=timezone.utc)


def managed(product="acptot",cycle="2026111800",confirmed=False):
    result={"model":"ukmo","cycle":cycle,"hour":3,"product":product,"domain":"hkor",
            "size":100,"file_id":product+cycle,"url":"https://drive.usercontent.google.com/download?id="+product+cycle,"sha256":"a"*64}
    if confirmed: result["kma_confirmed_at"]=NOW.isoformat()
    return result


class UkmoPolicyTests(unittest.TestCase):
    def test_winter_only_original_cycles_and_korea_precipitation_only(self):
        self.assertEqual(len(policy.expected_keys("ukmo","2026111800",54)),4)
        self.assertEqual(policy.TITLES["ukmo"],"UKMO (UM N1280 L70)")
        self.assertEqual(policy.hours("ukmo")[-1],168)
        for cycle in ("2026111806","2026111818","2027051800","2027091812"):
            self.assertTrue(policy.supports_cycle("ukmo",cycle))
        for product,domain in (("surfce","asia"),("gph500","hkor"),("acptot","asia")):
            with self.assertRaises(ValueError): policy.key("ukmo","2026111800",54,product,domain)

    def test_cutover_does_not_backfill_older_cycles(self):
        plan=resolve_plan(["ukmo"],now=NOW,start_cycle="2026111512",requested_hours=[0])
        self.assertEqual(plan,[{"model":"ukmo","cycle":"2026111800","hour":0}])
        self.assertEqual(policy.render_version("2026111718"),3)
        self.assertEqual(policy.render_version("2026111800"),4)

    def test_unconfirmed_upload_is_not_public_and_confirmation_is_product_specific(self):
        rows=[managed(),managed("acrain",confirmed=True)]
        manifest=policy.public_manifest(rows,now=NOW)
        self.assertEqual([r["product"] for r in manifest["charts"]],["acrain"])
        self.assertIn("kma_confirmed_at",manifest["charts"][0])

    def test_48h_expiry_removes_public_row_and_allows_file_cleanup(self):
        row=managed(confirmed=True)
        self.assertEqual(len(policy.public_manifest([row],now=NOW)["charts"]),1)
        expiry=datetime(2026,11,20,0,tzinfo=timezone.utc)
        self.assertEqual(len(policy.public_manifest([row],now=expiry)["charts"]),1)
        self.assertEqual(policy.public_manifest([row],now=expiry+timedelta(seconds=1))["charts"],[])
        kept,delete=policy.retain([row],now=expiry+timedelta(seconds=1))
        self.assertEqual(kept,[])
        self.assertEqual(delete,[row["file_id"]])

    def test_future_ukmo_rows_cannot_be_released(self):
        self.assertEqual(policy.public_manifest([managed(cycle="2026111812",confirmed=True)],now=NOW)["charts"],[])

    def test_completed_private_images_wait_and_publish_without_rerendering(self):
        class Store:
            folder_id="isolated-test-folder"
            def verify_account_and_folder(self): pass
            def read_json(self,name,default): return self.data.get(name,default)
            def write_json(self,name,value): self.data[name]=json.loads(json.dumps(value))
            def inventory(self):
                return [{"id":r["file_id"],"size":r["size"],"appProperties":{"kind":"image","key":policy.row_key(r),"sha256":r["sha256"]}}
                        for r in self.data["state.json"]["rows"]]
        class Gate:
            release=False
            def poll(self,rows):
                changed=False
                for row in rows.values():
                    if self.release and row["product"] in {"acptot","acptot1"} and not row.get("kma_confirmed_at"):
                        row["kma_confirmed_at"]=NOW.isoformat();changed=True
                return changed
            def close(self): pass
        store=Store();gate=Gate()
        store.data={"state.json":{"schema_version":1,"rows":[{**managed(p),"render_version":4} for p in ("acptot","acptot1","acrain","acrain1")]}}
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            args=argparse.Namespace(models=["ukmo"],cycle="2026111800",hours=[3],start_cycle=None,dry_run=False,
                workdir=root/"work",local=False,max_leads=1,force=False,workers=1,cache_root=None,
                max_bytes=1_000_000,manifest=root/"manifest.json",publish_incremental=True,fail_fast=True)
            with patch("public_charts_run.resolve_plan",return_value=[]),patch("public_charts_run.publish_manifest"), \
                 patch("public_charts.kma_gate.KmaReleaseGate",return_value=gate), \
                 patch("public_charts_run.execute_leads",side_effect=lambda *a,**k:k["on_idle"]()), \
                 patch("public_charts.policy.datetime") as clock:
                clock.now.return_value=NOW
                self.assertEqual(run(args,store),0)
                self.assertEqual(len(store.data["state.json"]["rows"]),4)
                self.assertEqual(store.data["manifest.json"]["charts"],[])
                gate.release=True
                self.assertEqual(run(args,store),0)
                self.assertEqual({r["product"] for r in store.data["manifest.json"]["charts"]},{"acptot","acptot1"})


class GateTests(unittest.TestCase):
    def test_html_empty_and_small_error_images_are_rejected(self):
        valid=b"\x89PNG\r\n\x1a\n"+b"\0\0\0\rIHDR"+struct.pack(">II",600,730)
        self.assertTrue(image_header_valid(valid))
        self.assertFalse(image_header_valid(b"<html>200 OK</html>"))
        self.assertFalse(image_header_valid(valid[:16]+struct.pack(">II",20,20)))

    def test_gate_is_nonblocking_deduplicates_layouts_and_does_not_release_other_product(self):
        gate=KmaReleaseGate(clock=lambda:0)
        gate.pool.shutdown()
        class Pool:
            def __init__(self): self.jobs=[]
            def submit(self,fn,key):
                future=Future();self.jobs.append((key,future));return future
            def shutdown(self,**kwargs): pass
        gate.pool=Pool()
        rows={i:managed(p) for i,p in enumerate(("acptot","acptot1","acrain","acrain1"))}
        self.assertFalse(gate.poll(rows))
        self.assertEqual(len(gate.pool.jobs),2)
        for key,future in gate.pool.jobs: future.set_result(NOW.isoformat() if key[3]=="acptot" else None)
        self.assertTrue(gate.poll(rows))
        self.assertTrue(rows[0].get("kma_confirmed_at"))
        self.assertTrue(rows[1].get("kma_confirmed_at"))
        self.assertNotIn("kma_confirmed_at",rows[2])
        self.assertFalse(gate.poll(rows))
        gate.close()


class FakeNative:
    def __init__(self): self.calls=[]
    def value(self,hour,token,unit,**kwargs):
        self.calls.append((hour,token))
        if token=="snowfall_rate": return np.full((2,2),.002/3600)
        if token.startswith("snowfall_rate_from_convection"): return np.zeros((2,2))
        if token.startswith("precipitation_accumulation"): return np.full((2,2),.001*kwargs["duration"])
        if token=="temperature_at_screen_level": return np.full((2,2),268.)
        if token=="relative_humidity_at_screen_level": return np.full((2,2),.9)
        raise AssertionError(token)
    def field(self,hour,token,levels,**kwargs):
        return {"value_850":np.full((2,2),260.),"flag_850":np.array([[0,0],[0,1]])},{}


def base():
    ones=np.ones((2,2))
    return {"latitude":np.array([35.,36.]),"longitude":np.array([127.,128.]),"pressure_msl":ones*101000,
            "temperature_2m":ones*268.,"relative_humidity_2m":ones*90,"surface_pressure":ones*100000,
            "valid_925":ones.astype(bool),"valid_850":ones.astype(bool)}


class UkmoDiagnosticsTests(unittest.TestCase):
    def test_raw_source_timeout_is_retryable_not_a_corrupt_forecast_error(self):
        with tempfile.TemporaryDirectory() as root:
            fs=Mock()
            fs.open.side_effect=lambda *args,**kwargs:fs.session.get("https://example.invalid/source.nc")
            reader=NativeReader(root,"2026111800")
            with patch("fsspec.implementations.http_sync.HTTPFileSystem",return_value=fs), \
                 patch("requests.Session.request",side_effect=requests.ReadTimeout("source delay")), \
                 self.assertRaises(SourceDeferred) as error:
                reader.download(39,"snowfall_rate",())
            self.assertEqual(error.exception.reason,"ukmo_source_transient")

    def test_a_slow_request_is_asked_again_in_place_and_no_more_than_the_limit(self):
        from public_charts import ukmo
        from public_charts.extended_sources import DiagnosticDeferred
        from public_charts.sources import NotReady
        cut=requests.exceptions.ChunkedEncodingError("Connection broken: IncompleteRead")   # run 2995, 12-30
        slow,busy,missing=requests.ReadTimeout("source delay"),self.source_response(503),self.source_response(404)
        cases=(([slow,missing],NotReady,2,None),([busy,slow,missing],NotReady,3,None),([missing],NotReady,1,None),
               ([cut,missing],NotReady,2,None),([cut]*9,SourceDeferred,ukmo.REQUEST_ATTEMPTS,None),
               ([slow]*9,SourceDeferred,ukmo.REQUEST_ATTEMPTS,None),([slow]*9,DiagnosticDeferred,1,1))
        for answers,expected,calls,deadline in cases:
            with self.subTest(calls=calls,expected=expected.__name__),tempfile.TemporaryDirectory() as root:
                reader=NativeReader(root,"2026111800",deadline=deadline,whole_file=True)
                clock=iter([0,0]+[2]*20)   # past the deadline when the second try would start
                with patch("requests.Session.request",side_effect=answers) as asked,patch("public_charts.ukmo.time.sleep"), \
                     patch("public_charts.ukmo.time.monotonic",side_effect=lambda:next(clock)), \
                     self.assertRaises(expected) as error:
                    reader.download(39,"snowfall_rate",())
                self.assertEqual(asked.call_count,calls)
                self.assertIs(type(error.exception),expected)

    def source_response(self,status):
        response=requests.Response()
        response.status_code,response._content,response.url=status,b"",source_url("2026111800",39,"snowfall_rate")
        response.raw=io.BytesIO(b"")
        return response

    def test_missing_upload_behind_fsspec_size_probe_stays_pending(self):
        # The real fsspec HTTP filesystem wraps our NotReady in FileNotFoundError.
        from public_charts.sources import NotReady
        with tempfile.TemporaryDirectory() as root:
            reader=NativeReader(root,"2026111800")
            with patch("requests.Session.request",return_value=self.source_response(404)),                  self.assertRaises(NotReady) as error:
                reader.download(39,"snowfall_rate",())
            self.assertNotIsInstance(error.exception,FileNotFoundError)
            self.assertNotIsInstance(error.exception,SourceDeferred)

    def test_transient_source_status_behind_fsspec_size_probe_keeps_its_reason(self):
        with tempfile.TemporaryDirectory() as root:
            reader=NativeReader(root,"2026111800")
            with patch("requests.Session.request",return_value=self.source_response(503)),                  self.assertRaises(SourceDeferred) as error:
                reader.download(39,"snowfall_rate",())
            self.assertEqual(error.exception.reason,"ukmo_source_transient")

    def test_unexplained_open_failure_is_pending_not_an_error(self):
        from public_charts.sources import NotReady
        from public_charts.ukmo import source_open_error
        self.assertIsInstance(source_open_error(FileNotFoundError("x")),NotReady)
        cancelled=KeyboardInterrupt()
        try:
            try:
                raise cancelled
            except KeyboardInterrupt as inner:
                raise FileNotFoundError("x") from inner
        except FileNotFoundError as wrapped:
            self.assertIs(source_open_error(wrapped),cancelled,"Cancellation must not be swallowed")

    def test_one_unphysical_rh_cell_is_masked_without_losing_valid_snow(self):
        with tempfile.TemporaryDirectory() as root:
            diag=WinterDiagnostics(root,"2026111800",base(),15)
            source=FakeNative()
            original=source.value
            def value(hour,token,unit,**kwargs):
                result=original(hour,token,unit,**kwargs)
                if token=="relative_humidity_at_screen_level":
                    result[0,0]=1.5341796875
                return result
            source.value=value
            diag.native=source
            step=diag.step(15)
            self.assertFalse(step["sr_valid"][0,0])
            self.assertTrue(step["sr_valid"][0,1])
            np.testing.assert_allclose(step["swe"],3.)

    def test_native_convective_swe_is_retained_independently_of_surface_occurrence(self):
        with tempfile.TemporaryDirectory() as root:
            diag=WinterDiagnostics(root,"2026111800",base(),6)
            source=FakeNative()
            original=source.value
            def value(hour,token,unit,**kwargs):
                if token=="temperature_at_screen_level":
                    return np.array([[-2.,4.],[0.,2.]])+273.15
                if token=="relative_humidity_at_screen_level":
                    return np.array([[.95,.95],[.5,.5]])
                if token=="snowfall_rate":
                    return np.zeros((2,2))
                if token.startswith("snowfall_rate_from_convection"):
                    return np.full((2,2),.001/3600)
                return original(hour,token,unit,**kwargs)
            source.value=value
            diag.native=source
            step=diag.step(3)
            np.testing.assert_allclose(step["swe"],3.)
            self.assertEqual(step["depth"][0,1],0.)

    def test_native_swe_accumulates_without_exp3_and_ignores_superseded_caches(self):
        with tempfile.TemporaryDirectory() as root:
            diag=WinterDiagnostics(root,"2026111800",base(),6)
            old={"rain":np.full((2,2),999.),"swe":np.full((2,2),999.),
                 "depth":np.full((2,2),999.),"sr_valid":np.ones((2,2),dtype=bool)}
            for version in ("ukmo-winter-v1","ukmo-winter-v2-exp3"):
                diag.save_checkpoint(f"{version}/steps/003.npz",old)
                diag.save_checkpoint(f"{version}/totals/006.npz",old)
            source=FakeNative()
            original=source.value
            def value(hour,token,unit,**kwargs):
                if token=="temperature_at_screen_level":
                    return np.full((2,2),277.15 if hour==3 else 268.)
                return original(hour,token,unit,**kwargs)
            source.value=value
            diag.native=source
            total=diag.prefix(6)
            np.testing.assert_allclose(total["rain"],6.)
            np.testing.assert_allclose(total["swe"],6.)
            np.testing.assert_allclose(diag.step(3)["swe"],3.)
            np.testing.assert_allclose(diag.step(6)["swe"],3.)

    def test_each_native_interval_is_bounded_before_accumulating(self):
        with tempfile.TemporaryDirectory() as root:
            diag=WinterDiagnostics(root,"2026111800",base(),6)
            diag.native=FakeNative()
            step=diag.step(3)
            np.testing.assert_allclose(step["swe"],3.)
            np.testing.assert_allclose(step["raw_swe"],6.)
            self.assertFalse(step["sr_valid"][1,1])
            result=diag.prefix(6)
            np.testing.assert_allclose(result["swe"],6.)
            diag.native.calls.clear()
            np.testing.assert_allclose(diag.prefix(6)["swe"],6.)
            self.assertEqual(diag.native.calls,[])

    def test_after_f54_uses_one_native_3h_window(self):
        with tempfile.TemporaryDirectory() as root:
            diag=WinterDiagnostics(root,"2026111800",base(),57)
            diag.native=FakeNative()
            result=diag.step(57)
            np.testing.assert_allclose(result["rain"],3.)
            np.testing.assert_allclose(result["swe"],3.)
            self.assertNotIn((56,"snowfall_rate"),diag.native.calls)

    def test_zero_hour_is_unshaded_without_precipitation_download(self):
        with tempfile.TemporaryDirectory() as root:
            diag=WinterDiagnostics(root,"2026111800",base(),0)
            diag.native=FakeNative()
            fields,total,masks=diag.fields(0,cumulative=True)
            self.assertEqual(diag.native.calls,[])
            self.assertFalse(total.any())
            self.assertFalse(fields["total_snowfall_water_equivalent"].any())

    def test_subfreezing_snowfall_is_precipitation_minus_large_scale_rain(self):
        from public_charts.ukmo import snowfall_amount
        precip = np.array([1.0, 1.0, 1.0, 0.3])
        large_scale_rain = np.array([0.1, 0.1, 0.0, 0.5])
        rate_based = np.array([0.6, 0.6, 2.0, 0.0])
        tmax = np.array([272.0, 275.0, 270.0, 271.0])
        np.testing.assert_allclose(snowfall_amount(rate_based, precip, large_scale_rain, tmax),
                                   [0.9, 0.6, 1.0, 0.0])

    def test_rain_split_starts_at_its_cutover_with_its_own_checkpoints(self):
        from public_charts import ukmo
        base = {"pressure_msl": np.zeros((2, 2)), "latitude": np.array([35., 36.]), "longitude": np.array([127., 128.])}
        with tempfile.TemporaryDirectory() as root:
            new = ukmo.WinterDiagnostics(root, policy.UKMO_SNOW_RAIN_SPLIT_CUTOVER, base, 3)
            old = ukmo.WinterDiagnostics(root, "2026120406", base, 3)
        self.assertEqual(new.version, ukmo.RAIN_SPLIT_DIAGNOSTIC_VERSION)
        self.assertEqual(old.version, ukmo.BELOW_GROUND_DIAGNOSTIC_VERSION)

    def test_invalid_amounts_are_not_silently_clipped(self):
        with self.assertRaises(ValueError): bounded_swe(np.array([-1.]),np.array([2.]))
        with self.assertRaises(ValueError): bounded_swe(np.array([1.]),np.array([np.nan]))

    def test_pressure_profile_extrapolation_and_native_url(self):
        z={f"value_{p}":np.full((2,2),8000*np.log(1020/p)) for p in PROFILE_LEVELS}
        terrain=np.array([[0.,400.],[1200.,2500.]])
        np.testing.assert_allclose(estimate_surface_pressure(z,terrain),102000*np.exp(-terrain/8000),rtol=1e-12)
        self.assertIn("20261120T0600Z-PT0054H00M",source_url("2026111800",54,"snowfall_rate"))
        with self.assertRaises(ValueError): source_url("2026111800",55,"snowfall_rate")


class GfsHourlyTests(unittest.TestCase):
    def test_phase_is_applied_to_each_hour_not_the_three_hour_total(self):
        grid=np.array([35.,36.]);lon=np.array([127.,128.]);one=np.ones((2,2))
        with tempfile.TemporaryDirectory() as root:
            extra=ExtraFields(root,"gfs","2026111800")
            def rainfall(provider,cycle,end,duration): return one*end,Decoded(one,grid,lon,{}),[]
            def phase(end,key): return Decoded(one*(end==1),grid,lon,{})
            with patch("public_charts.extended_sources.collect_rainfall",side_effect=rainfall) as collect,patch.object(extra,"get",side_effect=phase):
                result=gfs_sampled_snow(extra,3,3,grid,lon)
                np.testing.assert_allclose(result.values,1.)
                self.assertEqual([call.args[3] for call in collect.call_args_list],[1,1,1])
                gfs_sampled_snow(extra,3,3,grid,lon)
                self.assertEqual(collect.call_count,3)

    def test_native_cadence_after_f120_and_cache_isolation(self):
        grid=np.array([35.,36.]);lon=np.array([127.,128.]);one=np.ones((2,2))
        with tempfile.TemporaryDirectory() as root:
            extra=ExtraFields(root,"gfs","2026111800")
            with patch("public_charts.extended_sources.collect_rainfall",return_value=(one,Decoded(one,grid,lon,{}),[])) as collect,patch.object(extra,"get",return_value=Decoded(one,grid,lon,{})):
                gfs_sampled_snow(extra,123,6,grid,lon)
                self.assertEqual([c.args[3] for c in collect.call_args_list],[1,1,1,3])
            self.assertEqual(snow_checkpoint_name(extra,"snow/003.npz"),"gfs-hourly-v1/snow/003.npz")
            extra.cycle="2026111718"
            self.assertEqual(snow_checkpoint_name(extra,"snow/003.npz"),"snow/003.npz")

    def test_gapfill_keeps_gfs_types_and_fills_only_hours_without_a_type(self):
        from public_charts.extended_sources import gfs_snow_phase
        cold, warm = 272.15, 279.15
        q_cold = 0.003   # about 85 % at -1 C, 1000 hPa
        args = lambda csnow, crain, t: ([csnow], [crain], [0.], [0.], [t], [q_cold], [100000.])
        self.assertTrue(gfs_snow_phase(*args(1., 0., warm))[0], "a GFS snow type is kept")
        self.assertFalse(gfs_snow_phase(*args(0., 1., cold))[0], "a GFS rain type is kept")
        self.assertTrue(gfs_snow_phase(*args(0., 0., cold))[0], "no type at the instant: KMA rule, cold and moist")
        self.assertFalse(gfs_snow_phase(*args(0., 0., warm))[0], "no type at the instant: KMA rule, warm")

    def test_gapfill_starts_at_its_cutover_with_its_own_checkpoints(self):
        from public_charts.extended_sources import gfs_endpoint_phase
        grid=np.array([35.,36.]);lon=np.array([127.,128.])
        zero=np.zeros((2,2)); fields={"categorical_snow":zero,"categorical_rain":zero,"categorical_freezing_rain":zero,
                                     "categorical_ice_pellets":zero,"temperature_2m":np.full((2,2),272.15),
                                     "specific_humidity_2m":np.full((2,2),.003),"surface_pressure":np.full((2,2),1e5)}
        with tempfile.TemporaryDirectory() as root:
            extra=ExtraFields(root,"gfs",policy.GFS_SNOW_GAPFILL_CUTOVER)
            calls=[]
            def get(end,key,sflux=False):
                calls.append((key,sflux)); return Decoded(fields[key],grid,lon,{})
            with patch.object(extra,"get",side_effect=get),patch.object(extra,"prefetch") as prefetch:
                self.assertTrue(gfs_endpoint_phase(extra,7,grid,lon).all())
            self.assertIn(("surface_pressure",True),calls)
            self.assertEqual(prefetch.call_count,2)
            self.assertEqual(snow_checkpoint_name(extra,"snow/003.npz"),"gfs-hourly-v2/snow/003.npz")
            extra.cycle="2026120406"
            calls.clear()
            with patch.object(extra,"get",side_effect=get):
                self.assertFalse(gfs_endpoint_phase(extra,7,grid,lon).any(),"earlier cycles keep CSNOW alone")
            self.assertEqual(calls,[("categorical_snow",False)])
            self.assertEqual(snow_checkpoint_name(extra,"snow/003.npz"),"gfs-hourly-v1/snow/003.npz")
    def test_aigfs_winter_starts_at_its_cutover(self):
        before = "2026120406"
        self.assertFalse(policy.winter("aigfs", before))
        self.assertTrue(policy.winter("aigfs", policy.AIGFS_WINTER_CUTOVER))
        self.assertTrue(policy.winter_composite(policy.AIGFS_WINTER_CUTOVER, "aigfs", "acrain", "hkor"))
        self.assertFalse(policy.winter_composite(before, "aigfs", "acrain", "hkor"))
        self.assertEqual(policy.GFS_SNOW_GAPFILL_CUTOVER, policy.AIGFS_WINTER_CUTOVER)

    def test_aigfs_sea_correction_moistens_cold_air_over_warm_sea_only(self):
        from public_charts.extended_sources import aigfs_sea_rh_correction, aigfs_surface_fields
        # Cold air over a warm sea (T2m 4 C, 925 hPa -6 C, 850 hPa -14 C): the carried-down RH is too dry.
        self.assertGreater(float(aigfs_sea_rh_correction(np.array(70.),277.15,267.15,259.15)),0)
        self.assertLessEqual(float(aigfs_sea_rh_correction(np.array(0.),330.,200.,330.)),25)
        lat = np.array([36., 37.]); lon = np.array([125., 126.])
        fields = {"temperature_2m": np.full((2, 2), 277.15), "pressure_msl": np.full((2, 2), 102000.)}
        for level, t in ((1000, 275.), (925, 267.15), (850, 259.15)):
            fields[f"temperature_{level}"] = np.full((2, 2), t)
            fields[f"specific_humidity_{level}"] = np.full((2, 2), .002)
        def run(cycle):
            with tempfile.TemporaryDirectory() as root:
                extra = ExtraFields(root, "aigfs", cycle)
                extra.reference_terrain = Decoded(np.zeros((2, 2)), lat, lon, {})
                extra.reference_land = Decoded(np.array([[0., 0.], [1., 1.]]), lat, lon, {})   # first row sea
                with patch.object(extra, "prefetch"), patch.object(extra, "get",
                        side_effect=lambda hour, key, sflux=False: Decoded(fields[key], lat, lon, {})):
                    return aigfs_surface_fields(extra, 6)["relative_humidity_2m"]
        corrected, plain = run(policy.AIGFS_SEA_RH_CUTOVER), run("2026120406")
        self.assertTrue((corrected[0] > plain[0]).all(), "sea cells are moistened")
        np.testing.assert_allclose(corrected[1], plain[1], err_msg="land cells are unchanged")

    def test_aigfs_sea_correction_phases_in_with_the_air_sea_contrast(self):
        from public_charts.extended_sources import aigfs_surface_fields
        lat = np.array([36., 37.]); lon = np.array([125., 126.])
        def run(cycle, t850):
            fields = {"temperature_2m": np.full((2, 2), 277.15), "pressure_msl": np.full((2, 2), 102000.)}
            for level, t in ((1000, 275.), (925, 270.15), (850, t850)):
                fields[f"temperature_{level}"] = np.full((2, 2), t)
                fields[f"specific_humidity_{level}"] = np.full((2, 2), .002)
            with tempfile.TemporaryDirectory() as root:
                extra = ExtraFields(root, "aigfs", cycle)
                extra.reference_terrain = Decoded(np.zeros((2, 2)), lat, lon, {})
                extra.reference_land = Decoded(np.zeros((2, 2)), lat, lon, {})
                with patch.object(extra, "prefetch"), patch.object(extra, "get",
                        side_effect=lambda hour, key, sflux=False: Decoded(fields[key], lat, lon, {})):
                    return aigfs_surface_fields(extra, 6)["relative_humidity_2m"][0, 0]
        before = "2026120406"
        ramp = policy.AIGFS_SEA_RAMP_CUTOVER
        patcher = patch.object(policy, "AIGFS_SEA_FULL_CUTOVER", "9999999999")
        patcher.start(); self.addCleanup(patcher.stop)
        weak = 277.15-6        # T2m-T850 = 6 K: no correction with the ramp
        strong = 277.15-14     # 14 K: full correction, as before the ramp
        self.assertAlmostEqual(run(ramp, weak), run(before, weak), places=6)
        self.assertAlmostEqual(run(ramp, strong), run(policy.AIGFS_SEA_RH_CUTOVER, strong), places=6)
        self.assertGreater(run(ramp, strong), run(before, strong))
        self.assertEqual(snow_checkpoint_name(ExtraFields(".", "aigfs", ramp), "snow/006.npz"), "aigfs-sea-v2/snow/006.npz")

    def test_aigfs_sea_correction_reaches_coastal_land_but_not_inland(self):
        from public_charts.extended_sources import aigfs_surface_fields
        lat = np.array([35., 35.25, 35.5]); lon = np.array([125., 125.25, 125.5, 125.75])
        fields = {"temperature_2m": np.full((3, 4), 277.15), "pressure_msl": np.full((3, 4), 102000.)}
        for level, t in ((1000, 275.), (925, 270.15), (850, 263.15)):
            fields[f"temperature_{level}"] = np.full((3, 4), t)
            fields[f"specific_humidity_{level}"] = np.full((3, 4), .002)
        fields.update(temperature_700=np.full((3, 4), 253.15), wind_u_925=np.full((3, 4), 12.), wind_v_925=np.zeros((3, 4)))
        land = np.array([[0., 1., 1., 1.]]*3)          # sea in the first column
        def run(cycle):
            with tempfile.TemporaryDirectory() as root:
                extra = ExtraFields(root, "aigfs", cycle)
                extra.reference_terrain = Decoded(np.zeros((3, 4)), lat, lon, {})
                extra.reference_land = Decoded(land, lat, lon, {})
                with patch.object(extra, "prefetch"), patch.object(extra, "get",
                        side_effect=lambda hour, key, sflux=False: Decoded(fields[key], lat, lon, {})):
                    return aigfs_surface_fields(extra, 6)["relative_humidity_2m"]
        plain, ramp = run("2026120406"), run(policy.AIGFS_SEA_RAMP_CUTOVER)
        self.assertTrue((ramp[:, 0] > plain[:, 0]).all(), "sea")
        self.assertTrue((ramp[:, 1] > plain[:, 1]).all(), "coastal land touching the sea")
        np.testing.assert_allclose(ramp[:, 2:], plain[:, 2:], err_msg="inland unchanged")

    def test_aigfs_full_sea_correction_uses_700_hpa_level_rh_and_wind(self):
        from public_charts.extended_sources import aigfs_sea_rh_full_correction, AIGFS_SEA_RH_FULL_COEFFICIENTS, aigfs_surface_fields
        c = AIGFS_SEA_RH_FULL_COEFFICIENTS
        args = dict(rh=np.array(60.), temperature_2m=277.15, temperature_925=268.15, temperature_850=262.15,
                    temperature_700=252.15, rh_925=np.array(80.), rh_850=np.array(70.), wind_925=np.array(12.))
        expected = c[0]+c[1]*9+c[2]*15+c[3]*60+c[4]*25+c[5]*80+c[6]*70+c[7]*12
        self.assertAlmostEqual(float(aigfs_sea_rh_full_correction(**args)), float(np.clip(expected, -10, 25)), places=6)
        stronger_wind = aigfs_sea_rh_full_correction(**{**args, "wind_925": np.array(20.)})
        self.assertGreater(float(stronger_wind), float(aigfs_sea_rh_full_correction(**args)), "a longer, windier fetch moistens more")
        self.assertEqual(snow_checkpoint_name(ExtraFields(".", "aigfs", policy.AIGFS_SEA_FULL_CUTOVER), "snow/006.npz"),
                         "aigfs-sea-v3/snow/006.npz")

    def test_aigfs_2m_humidity_is_carried_down_from_the_lowest_levels(self):
        from public_charts.extended_sources import aigfs_surface_fields
        lat = np.array([36., 37.]); lon = np.array([127., 128.])
        def rh_q(rh, t, p):   # specific humidity giving rh % at t K and p Pa
            import metpy.calc as mpcalc
            from metpy.units import units
            return mpcalc.specific_humidity_from_dewpoint(p*units.Pa, mpcalc.dewpoint_from_relative_humidity(
                t*units.K, rh/100)).m
        fields = {"temperature_2m": np.full((2, 2), 271.15), "pressure_msl": np.full((2, 2), 102000.)}
        for level, rh in ((1000, 90.), (925, 70.), (850, 50.)):
            fields[f"temperature_{level}"] = np.full((2, 2), 270.)
            fields[f"specific_humidity_{level}"] = np.full((2, 2), rh_q(rh, 270., level*100.))
        with tempfile.TemporaryDirectory() as root:
            extra = ExtraFields(root, "aigfs", policy.AIGFS_WINTER_CUTOVER)
            # Sea level, and a station high enough for its surface to sit between 925 and 850 hPa.
            extra.reference_terrain = Decoded(np.array([[0., 0.], [0., 1200.]]), lat, lon, {})
            extra.reference_land = Decoded(np.ones((2, 2)), lat, lon, {})
            with patch.object(extra, "prefetch"), patch.object(extra, "get",
                    side_effect=lambda hour, key, sflux=False: Decoded(fields[key], lat, lon, {})):
                result = aigfs_surface_fields(extra, 6)
        np.testing.assert_allclose(result["surface_pressure"][0, 0], 102000., rtol=1e-6)
        np.testing.assert_allclose(result["relative_humidity_2m"][0, 0], 90., atol=.5, err_msg="above 1000 hPa: 1000 hPa RH")
        self.assertTrue(50. < result["relative_humidity_2m"][1, 1] < 70., "between 925 and 850 hPa: interpolated")

if __name__=="__main__": unittest.main()
