from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch, MagicMock

import numpy as np
from PIL import Image

from public_charts import policy
from public_charts import producer
from public_charts.extended_sources import ExtraFields, winter_fields
from public_charts.sources import Decoded, NotReady
from public_charts_runner import choose
from public_charts_run import (current_render_keys, finalize_cleanup, manifest_bytes, plan_cleanup, recover_rows, resolve_plan, verify_public_url)
from public_charts_runtime import prune_checkpoints
from public_charts.sources import Provider


def row(model="aifs", cycle="2026111500", hour=24, product="gph500", domain="asia", size=10, file_id=None):
    return {"model": model, "cycle": cycle, "hour": hour, "product": product, "domain": domain,
            "file_id": file_id or f"{model}-{cycle}-{product}", "size": size, "sha256": "a" * 64,
            "url": "https://drive.usercontent.google.com/download?id=example"}


class PolicyTests(unittest.TestCase):
    def test_anonymous_url_retries_short_public_permission_propagation(self):
        import requests
        denied=MagicMock()
        denied.__enter__.return_value=denied
        denied.status_code=403
        denied.raise_for_status.side_effect=requests.HTTPError(response=denied)
        ready=MagicMock()
        ready.__enter__.return_value=ready
        ready.iter_content.return_value=iter([b"RIFF0000WEBP0000"])
        with patch("requests.get",side_effect=[denied,ready]) as fetch, patch("public_charts_run.time.sleep"):
            verify_public_url("https://example.invalid/image.webp")
        self.assertEqual(fetch.call_count,2)
        self.assertNotIn("Authorization",fetch.call_args.kwargs["headers"])

    def test_anonymous_non_image_is_never_accepted_after_retries(self):
        response=MagicMock()
        response.__enter__.return_value=response
        response.iter_content.side_effect=lambda **kwargs:iter([b"<html>not image"])
        with patch("requests.get",return_value=response) as fetch, patch("public_charts_run.time.sleep"), \
             self.assertRaisesRegex(ValueError,"WebP"):
            verify_public_url("https://example.invalid/image.webp")
        self.assertEqual(fetch.call_count,3)

    def test_zero_and_native_timeline(self):
        for model in policy.RETENTION:
            timeline = policy.hours(model)
            self.assertEqual(timeline[0], 0)
            self.assertEqual(timeline[-1], 144 if model in {"ecmwf","ecmwf01"} else 168 if model=="ukmo" else 180 if model == "icon" else 240)
            self.assertEqual(len(timeline), 35 if model in {"ecmwf","ecmwf01"} else 37 if model=="ukmo" else 38 if model == "icon" else 29 if model in {"aifs", "aigfs"} else 43)
            self.assertTrue({84, 90, 96, 108, 120} <= set(timeline))
            keys = policy.expected_keys(model, "2026111606" if model in {"ecmwf","ecmwf01"} else "2026111500", 0)
            self.assertEqual(any("/surfce/" in key for key in keys),model!="ukmo")
            self.assertFalse(any("/acrain" in key for key in keys))

    def test_seasons_are_distinct(self):
        self.assertIn("gph200", policy.products("2026101500"))
        self.assertIn("gph300", policy.products("2026111500"))
        self.assertTrue(policy.winter("gfs", "2026101500"))
        self.assertFalse(policy.winter("aigfs", "2026111500"))

    def test_zero_total_accumulation_starts_at_twelve_utc_cutover(self):
        for model in policy.RETENTION:
            before, after = (("2026111606", "2026111618") if model in {"ecmwf","ecmwf01"} else
                             ("2026111600", "2026111612"))
            for cycle, expected in ((before, False), (after, True)):
                with self.subTest(model=model, cycle=cycle):
                    keys = policy.expected_keys(model, cycle, 0)
                    for product in ("acrain", "acrain1"):
                        self.assertEqual(policy.key(model, cycle, 0, product, "hkor") in keys, expected)
            self.assertEqual(policy.render_version(after), 3)
        self.assertFalse(policy.supports_acrain("2026111606", 0))
        self.assertTrue(policy.supports_acrain("2026111612", 0))
        self.assertTrue(policy.supports_acrain("2026111600", 24))

    def test_exact_model_names(self):
        self.assertEqual(policy.TITLES["aifs"], "ECMWF AIFS-Single (N320)")
        self.assertEqual(policy.TITLES["cmc"], "CMC GDPS (GEM 0.135\u00b0 L84)")
        self.assertEqual(policy.TITLES["ecmwf"], "ECMWF IFS (TCo1279 L137)")

    def test_common_six_utc_run_skips_cmc_instead_of_substituting_cycle(self):
        planned=resolve_plan(["gfs","cmc"],"2026111506",[0])
        self.assertEqual(planned,[{"model":"gfs","cycle":"2026111506","hour":0}])

    def test_cycle_selection_utc(self):
        now = datetime(2026, 11, 16, 8, 20, tzinfo=timezone.utc)
        self.assertEqual(policy.cycle_candidates("aifs", now), ["2026111606", "2026111600"])
        self.assertEqual(policy.cycle_candidates("cmc", now), ["2026111600", "2026111512"])
        self.assertEqual(policy.cycle_candidates("ecmwf", now), ["2026111606", "2026111518"])
        self.assertEqual(policy.cycle_candidates("ecmwf", now.replace(hour=2)), ["2026111518", "2026111506"])

    def test_automatic_checks_start_at_each_models_delay_in_kst(self):
        kst = timezone(timedelta(hours=9))
        for model in policy.RETENTION:
            for hour in (0, 6, 12, 18):
                cycle = f"20261117{hour:02}"
                if not policy.supports_cycle(model, cycle):
                    continue
                with self.subTest(model=model, cycle=cycle):
                    delay = policy.source_check_delay(model)
                    self.assertEqual(delay, timedelta(hours=2, minutes=30) if model == "icon" else
                                     timedelta(hours=8, minutes=15) if model == "ecmwf01" else timedelta(hours=3))
                    start = (datetime(2026, 11, 17, hour, tzinfo=timezone.utc) + delay).astimezone(kst)
                    before = start - timedelta(microseconds=1)
                    self.assertFalse(policy.source_check_due(cycle, before, model=model))
                    self.assertTrue(policy.source_check_due(cycle, start, model=model))
                    self.assertNotIn(cycle, {r["cycle"] for r in resolve_plan([model], requested_hours=[0], now=before)})
                    self.assertEqual(cycle in {r["cycle"] for r in resolve_plan([model], requested_hours=[0], now=start)},
                                     cycle>=policy.start_cycle(model))

    def test_previous_cycle_remains_eligible_while_new_cycle_waits(self):
        now = datetime(2026, 11, 16, 13, tzinfo=timezone.utc)
        planned = resolve_plan(["gfs", "cmc"], requested_hours=[0], now=now)
        self.assertNotIn("2026111612", {r["cycle"] for r in planned})
        self.assertIn({"model": "gfs", "cycle": "2026111606", "hour": 0}, planned)
        self.assertIn({"model": "cmc", "cycle": "2026111600", "hour": 0}, planned)

    def test_manual_cycle_is_an_explicit_early_check_override(self):
        now = datetime(2026, 11, 16, 12, tzinfo=timezone.utc)
        self.assertEqual(resolve_plan(["gfs"], "2026111612", [0], now=now),
                         [{"model": "gfs", "cycle": "2026111612", "hour": 0}])

    def test_source_check_gate_requires_an_aware_clock(self):
        with self.assertRaisesRegex(ValueError, "Timezone-aware"):
            policy.source_check_due("2026111600", datetime(2026, 11, 16, 3))

    def test_probes_slow_down_only_before_each_models_usual_first_input(self):
        cycle = datetime(2026, 11, 17, 0, tzinfo=timezone.utc)
        self.assertEqual(policy.source_probe_wait("ecmwf", "2026111700", cycle + timedelta(hours=3)), 600)
        self.assertEqual(policy.source_probe_wait("ecmwf", "2026111700", cycle + timedelta(hours=7, minutes=15)), 300)
        self.assertEqual(policy.source_probe_wait("ecmwf", "2026111700", cycle + timedelta(hours=7, minutes=20)), 0)
        self.assertEqual(policy.source_probe_wait("ecmwf", "2026111706", cycle + timedelta(hours=12, minutes=15)), 0)
        self.assertEqual(policy.source_probe_wait("icon", "2026111700", cycle + timedelta(hours=2, minutes=30)), 0)
        for model in policy.RETENTION:
            for hour in (0, 6, 12, 18):
                start = policy.FAST_PROBE_AFTER.get((model, hour))
                if start is not None:
                    with self.subTest(model=model, hour=hour):
                        self.assertGreaterEqual(start, policy.source_check_delay(model))
                        self.assertLessEqual(start, timedelta(hours=8, minutes=20) if model == "ecmwf01" else timedelta(hours=8))
        with self.assertRaisesRegex(ValueError, "Timezone-aware"):
            policy.source_probe_wait("gfs", "2026111600", datetime(2026, 11, 16, 3))

    def test_ecmwf_only_off_cycles_and_no_backfill_before_launch(self):
        now = datetime(2026, 11, 16, 21, tzinfo=timezone.utc)
        planned = resolve_plan(["ecmwf"], now=now, start_cycle="2026111512")
        self.assertEqual({item["cycle"] for item in planned}, {"2026111606", "2026111618"})
        self.assertEqual({item["hour"] for item in planned}, set(policy.hours("ecmwf")))
        self.assertEqual(resolve_plan(["ecmwf","gfs"],"2026111612",[0]),
                         [{"model":"gfs","cycle":"2026111612","hour":0}])
        for cycle, hour in (("2026111600",0),("2026111612",0),("2026111606",156)):
            with self.assertRaises(ValueError):
                policy.expected_keys("ecmwf", cycle, hour)

    def test_icon_plan_respects_launch_and_shorter_off_cycle_horizon(self):
        self.assertEqual(resolve_plan(["icon"], cycle="2026111618")[-1]["hour"], 120)
        self.assertEqual(resolve_plan(["icon"], cycle="2026111612")[-1]["hour"], 180)
        planned = resolve_plan(["icon"], now=datetime(2026,11,17,3,tzinfo=timezone.utc),
                               start_cycle="2026111512")
        self.assertTrue(all(item["cycle"] >= "2026111612" for item in planned))

    def test_automatic_plan_starts_at_the_configured_cycle_and_recovers_missed_cycles(self):
        now = datetime(2026, 11, 16, 3, tzinfo=timezone.utc)
        planned = resolve_plan(["aifs", "cmc"], requested_hours=[0, 24], now=now,
                               start_cycle="2026111512")
        self.assertTrue(all(item["cycle"] >= "2026111512" for item in planned))
        self.assertEqual({item["cycle"] for item in planned if item["model"] == "aifs"},
                         {"2026111512", "2026111518", "2026111600"})
        self.assertEqual({item["cycle"] for item in planned if item["model"] == "cmc"},
                         {"2026111512", "2026111600"})
        self.assertEqual([(item["cycle"],item["hour"]) for item in planned[:3]],
                         [("2026111600",0),("2026111600",24),("2026111518",0)])

    def test_explicit_cycle_cannot_bypass_the_start_floor(self):
        with self.assertRaises(ValueError):
            resolve_plan(["gfs"], cycle="2026111506", start_cycle="2026111512")
        with self.assertRaises(ValueError):
            resolve_plan(["gfs"], start_cycle="2026111513")

    def test_retired_private_cycles_do_not_reenter_automatic_or_refreshed_plans(self):
        now=datetime(2026,11,18,14,tzinfo=timezone.utc)
        known={(model,cycle) for model in ("gfs","cmc")
               for cycle in ("2026111512","2026111518","2026111600","2026111800")
               if policy.supports_cycle(model,cycle)}
        for tick in (now,now+timedelta(minutes=1)):
            plan=resolve_plan(["gfs","cmc"],now=tick,start_cycle="2026111512",known_cycles=known)
            for model in ("gfs","cmc"):
                cycles={item["cycle"] for item in plan if item["model"]==model}
                self.assertEqual(cycles,set(policy.cycle_candidates(model,tick-policy.source_check_delay(model),policy.RETENTION[model])))
                self.assertNotIn("2026111512",cycles)

    def test_recent_known_cycles_remain_repairable_without_expanding_retention(self):
        now=datetime(2026,11,18,14,tzinfo=timezone.utc)
        known={("gfs",cycle) for cycle in policy.cycle_candidates("gfs",now,15)}
        plan=resolve_plan(["gfs"],requested_hours=[0,24],now=now,known_cycles=known)
        self.assertEqual(len({item["cycle"] for item in plan}),policy.RETENTION["gfs"])
        self.assertEqual({item["hour"] for item in plan},{0,24})
        self.assertEqual(plan[0]["cycle"],"2026111806")
        self.assertNotIn("2026111812",{item["cycle"] for item in plan})

    def test_explicit_cycle_is_not_expanded_by_private_history(self):
        plan=resolve_plan(["gfs"],cycle="2026111700",requested_hours=[24],
                          known_cycles={("gfs","2026111806"),("gfs","2026111512")})
        self.assertEqual(plan,[{"model":"gfs","cycle":"2026111700","hour":24}])

    def test_old_render_versions_are_refreshed_without_losing_published_rows(self):
        previous=row()
        rows={policy.row_key(previous):previous}
        self.assertEqual(current_render_keys(rows),set())
        previous["render_version"]=policy.render_version(previous["cycle"])
        self.assertEqual(current_render_keys(rows),set(rows))
        self.assertEqual(policy.public_manifest(list(rows.values()))["charts"][0]["render_version"],policy.render_version(previous["cycle"]))

    def test_asia_layout_cutover_preserves_older_cycles(self):
        rows = {}
        for cycle in ("2026111512", "2026111518", "2026111600", "2026111606"):
            item = row(cycle=cycle)
            item["render_version"] = 2
            rows[policy.row_key(item)] = item
        self.assertEqual(len(current_render_keys(rows)), 3)
        self.assertEqual(policy.render_version("2026111600"), 2)
        self.assertEqual(policy.render_version("2026111606"), 3)

    def test_reject_invalid_model_cycle_product_or_hour(self):
        for args in (("cmc", "2026111506", 0, "surfce", "asia"),
                     ("aifs", "2026111500", 3, "gph500", "asia"),
                     ("gfs", "2026111500", 24, "thk500", "asia")):
            with self.assertRaises(ValueError):
                policy.key(*args)

    def test_retention_9_and_5_not_dates_only(self):
        rows = []
        expected = {}
        now = datetime(2026, 11, 18, tzinfo=timezone.utc)
        for model, count in policy.RETENTION.items():
            cycles = policy.cycle_candidates(model, now, count + 3)
            options = {"product":"acptot","domain":"hkor"} if model=="ukmo" else {}
            rows.extend(row(model=model, cycle=cycle, **options) for cycle in cycles)
            # UKMO/ECMWF also drop cycles older than 48 h (ECMWF was still 12-hourly on 11-18).
            expected[model] = min(count, sum(policy.retention_current(model, cycle, now) for cycle in cycles))
        kept, delete = policy.retain(rows, now=now)
        for model in policy.RETENTION:
            self.assertEqual(sum(r["model"] == model for r in kept), expected[model], model)
        self.assertEqual(expected["ecmwf"], 4)
        self.assertEqual(expected["ukmo"], policy.RETENTION["ukmo"])
        self.assertEqual(len(delete), len(rows) - len(kept))

    def test_aliases_share_bytes_and_do_not_delete_shared_id(self):
        rows = [row(product="surfce", file_id="same", size=100), row(product="acptot", file_id="same", size=100)]
        self.assertEqual(policy.unique_bytes(rows), 100)
        kept, delete = policy.retain(rows, 100)
        self.assertEqual(len(kept), 2)
        self.assertEqual(delete, [])

    def test_budget_evicts_whole_old_cycle_but_protects_latest(self):
        rows = [row(cycle="2026111500", size=70), row(cycle="2026111506", size=70)]
        kept, _ = policy.retain(rows, 100)
        self.assertEqual([r["cycle"] for r in kept], ["2026111506"])
        with self.assertRaises(ValueError):
            policy.retain(rows, 50)

    def test_default_budget_is_fourteen_decimal_gigabytes(self):
        self.assertEqual(policy.MAX_IMAGE_BYTES, 14_000_000_000)
        rows = [row(cycle="2026111500", size=7_000_000_000),
                row(cycle="2026111506", size=7_000_000_000)]
        kept, delete = policy.retain(rows)
        self.assertEqual(len(kept), 2)
        self.assertEqual(delete, [])
        rows[1]["size"] += 1
        kept, delete = policy.retain(rows)
        self.assertEqual([item["cycle"] for item in kept], ["2026111506"])
        self.assertEqual(delete, [rows[0]["file_id"]])

    def test_full_budget_reserves_space_for_first_new_image(self):
        rows=[row(cycle="2026111500",size=50),row(cycle="2026111506",size=50)]
        inventory=[{"id":r["file_id"],"appProperties":{"kind":"image"}} for r in rows]
        kept, delete=plan_cleanup(rows,inventory,100,reserve_bytes=1)
        self.assertEqual([r["cycle"] for r in kept],["2026111506"])
        self.assertEqual(delete,[rows[0]["file_id"]])


class RunnerTests(unittest.TestCase):
    def test_idle_laptop_only(self):
        good = {"status": "online", "busy": False, "labels": [{"name": "Linux"}, {"name": "cds-vtg"}]}
        self.assertEqual(choose({"runners": [good]}), ["self-hosted", "linux", "cds-vtg"])
        for changed in ({"busy": True}, {"status": "offline"}, {"labels": []}):
            self.assertEqual(choose({"runners": [{**good, **changed}]}), "ubuntu-24.04")
        self.assertEqual(choose({}), "ubuntu-24.04")

    def test_aigfs_uses_operational_nomads_prefix_not_legacy_graphcast(self):
        from unittest.mock import Mock
        client=Mock()
        client.get.side_effect=lambda url,*args,**kwargs: b"1:0:d=2026111500:PRMSL:mean sea level:anl:\n2:100:d=2026111500:TMP:surface:anl:\n" if url.endswith('.idx') else b'GRIB'
        expected=object()
        with patch("public_charts.sources.decode",return_value=expected):
            result=Provider("aigfs",client).noaa("2026111500",0,{"pressure_msl"})
        self.assertIs(result["pressure_msl"],expected)
        self.assertTrue(all("nomads.ncep.noaa.gov/pub/data/nccf/com/aigfs/prod/aigfs.20261115/" in call.args[0] for call in client.get.call_args_list))
        self.assertTrue(all("forecast_13_levels" not in call.args[0] for call in client.get.call_args_list))


class ProductionTests(unittest.TestCase):
    def test_rain_input_preparation_overlaps_upper_air_rendering(self):
        downloading, drawing = threading.Event(), threading.Event()
        emitted = []
        def prepare(model, cycle, hour, root, base, *args):
            downloading.set()
            if not drawing.wait(5):
                raise TimeoutError("Upper-air drawing waited for surface inputs")
            base = {**base, "precipitation": np.zeros((2,2))}
            return base, base, None
        def picture(*args, **kwargs):
            drawing.set()
            self.assertTrue(downloading.wait(5))
            return self.picture()
        with patch.object(producer,"collect",return_value=(self.base,{},{})), \
             patch.object(producer,"prepare_surface",side_effect=prepare), \
             patch.object(producer,"render",side_effect=picture):
            result=producer.produce_lead("aigfs","2026111606",0,self.root,set(),
                                        lambda *args,**kwargs:emitted.append(args))
        self.assertTrue(result["complete"])
        self.assertEqual(len(emitted),18)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.base = {"latitude": np.array([30., 40.]), "longitude": np.array([120., 130.]),
                     "terrain_height": np.zeros((2, 2)), "pressure_msl": np.full((2, 2), 101000.),
                     # anltpw/anlsfc inputs (policy.surface_products) of a native-PW model.
                     "precipitable_water": np.full((2, 2), 20.), "temperature_2m": np.full((2, 2), 290.),
                     "dewpoint_2m": np.full((2, 2), 285.), "surface_pressure": np.full((2, 2), 101000.)}

    @staticmethod
    def picture(*args, **kwargs):
        data = np.tile(np.array([0, 255], dtype=np.uint8), (16, 8))
        return Image.fromarray(data).convert("RGB")

    def test_zero_keeps_normal_titles_and_all_three_empty_winter_panels(self):
        entries = []
        with patch.object(producer, "collect", return_value=(self.base, {}, {})), \
                patch.object(producer,"winter_fields",side_effect=lambda extra,base,hour,interval,**kwargs:(base,{})), \
                patch.object(producer.gc, "collect") as collect_figures, \
                patch.object(producer, "render", side_effect=self.picture) as render:
            result = producer.produce_lead("aifs", "2026111500", 0, self.root, set(),
                                          lambda product, domain, path, alias_of=None: entries.append((product, domain, path, alias_of)))
        self.assertTrue(result["complete"])
        self.assertEqual(render.call_count, 18)
        self.assertEqual(collect_figures.call_count, render.call_count)
        self.assertEqual(len(entries), 18)
        self.assertFalse(any(item[0].startswith("acrain") for item in entries))
        self.assertFalse(any(call.kwargs["pressure_only"] for call in render.call_args_list))
        winter_calls=[call for call in render.call_args_list if call.args[3] in ("acptot","acptot_snow","acptot_snowdepth")]
        self.assertEqual(len(winter_calls),3)
        self.assertTrue(all(call.kwargs["precipitation_hours"]==0 for call in winter_calls))
        self.assertTrue(all(not np.any(call.args[0]["precipitation"]) for call in winter_calls))

    def test_zero_winter_fields_use_instantaneous_state_without_accumulation_queries(self):
        from unittest.mock import Mock
        base={**self.base,"precipitation":np.zeros((2,2))}
        for key in ("geopotential_925","geopotential_850","temperature_925","temperature_850","wind_u_925","wind_v_925"):
            base[key]=np.full((2,2),273.)
        extra=ExtraFields(self.root,"aifs","2026111500")
        extra.get=Mock(return_value=Decoded(np.full((2,2),100.),base["latitude"],base["longitude"],{}))
        surface={"latitude":base["latitude"],"longitude":base["longitude"],
                 "temperature_2m":np.full((2,2),273.),"relative_humidity_2m":np.full((2,2),80.),
                 "surface_pressure":np.full((2,2),101000.)}
        with patch("public_charts.extended_sources.near_surface_fields",return_value=surface), \
                patch("public_charts.extended_sources.collect_rainfall",side_effect=AssertionError("No accumulation at zero")):
            fields,metadata=winter_fields(extra,base,0,0)
        extra.get.assert_called_once_with(0,"geopotential_1000")
        self.assertTrue(np.isfinite(fields["wet_bulb_2m"]).all())
        self.assertFalse(np.any(fields["snowfall_water_equivalent"]))
        self.assertFalse(np.any(fields["snowfall_depth_diagnostic"]))
        self.assertIn("zero-length",metadata["snowfall_source"])

    def test_zero_total_winter_composites_are_empty_and_use_no_accumulation_requests(self):
        for model in ("aifs", "gfs", "cmc", "ecmwf"):
            cycle = "2026111618" if model == "ecmwf" else "2026111612"
            entries, sizes = [], {}
            def winter(extra, base, hour, interval, **kwargs):
                return {**base, "total_snowfall_water_equivalent": np.zeros((2, 2)),
                        "total_snowfall_depth_diagnostic": np.zeros((2, 2))}, {}
            def publish(product, domain, path, alias_of=None):
                entries.append((product, domain, alias_of))
                if path and product.startswith("acrain"):
                    with Image.open(path) as frame:
                        sizes[product] = frame.size
            with self.subTest(model=model), \
                    patch.object(producer, "collect", return_value=(self.base, {}, {})), \
                    patch.object(producer, "winter_fields", side_effect=winter), \
                    patch.object(ExtraFields, "total_rain", side_effect=AssertionError("No accumulation at zero")), \
                    patch.object(producer, "render", side_effect=self.picture) as render:
                result = producer.produce_lead(model, cycle, 0, self.root, set(), publish)
            self.assertTrue(result["complete"])
            self.assertEqual(len(entries), 20)
            self.assertEqual(sizes, {"acrain": (1750, 660), "acrain1": (600, 2000)})
            calls = [call for call in render.call_args_list if call.args[3].startswith("acrain")]
            self.assertEqual([call.args[3] for call in calls], ["acrain", "acrain_snow", "acrain_snowdepth"])
            self.assertFalse(np.any(calls[0].args[6]))
            self.assertTrue(all(call.args[6] is not None for call in calls))
            self.assertFalse(np.any(calls[1].args[0]["total_snowfall_water_equivalent"]))
            self.assertFalse(np.any(calls[2].args[0]["total_snowfall_depth_diagnostic"]))
            self.assertTrue(all(call.kwargs["precipitation_hours"] == 0 for call in calls))
            self.assertTrue(all(call.kwargs["diagnostic_label"]==("Diagnostic" if model=="gfs" else None) for call in calls))

    def test_vertical_composites_stop_at_the_cutover(self):
        for model in ("gfs", "cmc", "aifs", "aigfs", "icon", "ukmo"):
            before, after = (policy.expected_keys(model, cycle, 24) for cycle in ("2026122200", "2026122212"))
            names = lambda keys: {tuple(key.split("/")[3:]) for key in keys}
            with self.subTest(model=model):
                self.assertEqual(names(before) - names(after), {("acptot1", "hkor"), ("acrain1", "hkor")})
                self.assertFalse(names(after) - names(before))
        # Outside winter the ...1 names are aliases of the same file, so they cost nothing and stay.
        self.assertIn(policy.key("gfs", "2027070100", 24, "acrain1", "hkor"),
                      policy.expected_keys("gfs", "2027070100", 24))

    def test_only_the_horizontal_winter_composite_is_made_from_the_cutover(self):
        for existing_hour_done in (False, True):
            entries, sizes = [], {}
            def publish(product, domain, path, alias_of=None):
                entries.append((product, domain, alias_of))
                if path and product in ("acptot", "acrain"):
                    with Image.open(path) as frame:
                        sizes[product] = frame.size
            cycle = "2026122212"
            surface = {policy.key("aifs", cycle, 0, product, domain)
                       for product in policy.surface_products(cycle) for domain in ("asia", "hkor")}
            existing = policy.expected_keys("aifs", cycle, 0) if existing_hour_done else surface
            with self.subTest(done=existing_hour_done), \
                    patch.object(producer, "collect", return_value=(self.base, {}, {})), \
                    patch.object(producer, "draw_surface_products"), \
                    patch.object(producer, "winter_fields", side_effect=lambda extra,base,hour,interval,**kwargs:(base,{})), \
                    patch.object(ExtraFields, "total_rain", side_effect=AssertionError("No accumulation at zero")), \
                    patch.object(producer, "render", side_effect=self.picture):
                result = producer.produce_lead("aifs", cycle, 0, self.root, existing, publish)
            self.assertTrue(result["complete"])
            self.assertFalse([entry for entry in entries if entry[0] in ("acptot1", "acrain1")])
            if not existing_hour_done:
                self.assertEqual(set(sizes), {"acptot", "acrain"})
                self.assertTrue(all(width > height for width, height in sizes.values()))
                self.assertIn(("surfce", "hkor", ("acptot", "hkor")), entries)

    def test_zero_total_rain_only_and_summer_keep_single_frame_alias(self):
        for model, cycle in (("aigfs", "2026111612"), ("gfs", "2027070100")):
            entries = []
            with self.subTest(model=model, cycle=cycle), \
                    patch.object(producer, "collect", return_value=(self.base, {}, {})), \
                    patch.object(producer, "winter_fields", side_effect=AssertionError("Not a winter composite")), \
                    patch.object(producer, "gfs_product_fields", return_value=self.base), \
                    patch.object(ExtraFields, "total_rain", side_effect=AssertionError("No accumulation at zero")), \
                    patch.object(producer, "render", side_effect=self.picture) as render:
                result = producer.produce_lead(model, cycle, 0, self.root, set(),
                    lambda product, domain, path, alias_of=None: entries.append((product, domain, alias_of)))
            self.assertTrue(result["complete"])
            self.assertIn(("acrain1", "hkor", ("acrain", "hkor")), entries)
            calls = [call for call in render.call_args_list if call.args[3] == "acrain"]
            self.assertEqual(len(calls), 1)
            self.assertFalse(np.any(calls[0].args[6]))

    def test_zero_total_backfill_does_not_redraw_published_products(self):
        cycle = "2026111612"
        existing = {key for key in policy.expected_keys("aifs", cycle, 0) if "/acrain" not in key}
        entries = []
        with patch.object(producer, "collect", return_value=(self.base, {}, {})), \
                patch.object(producer, "winter_fields", side_effect=lambda extra,base,hour,interval,**kwargs:(base,{})), \
                patch.object(ExtraFields, "total_rain", side_effect=AssertionError("No accumulation at zero")), \
                patch.object(producer, "render", side_effect=self.picture) as render:
            result = producer.produce_lead("aifs", cycle, 0, self.root, existing,
                lambda product, domain, path, alias_of=None: entries.append(product))
        self.assertTrue(result["complete"])
        self.assertEqual(entries, ["acrain", "acrain1"])
        self.assertEqual([call.args[3] for call in render.call_args_list],
                         ["acrain", "acrain_snow", "acrain_snowdepth"])

    def test_zero_precipitation_title_uses_the_standard_empty_window(self):
        from public_charts.chart_titles import product_title
        for product in ("surfce","acptot","acptot_snow","acptot_snowdepth",
                        "acrain","acrain_snow","acrain_snowdepth"):
            self.assertTrue(product_title(product,"hkor",0,0).endswith("[000-000]"))

    def test_pending_rain_does_not_suppress_upper_and_streamline_charts(self):
        entries = []
        def collect(*args, **kwargs):
            if kwargs.get("include_precipitation") is False:
                return self.base, {}, {}
            raise NotReady("Rain not published yet")
        with patch.object(producer, "collect", side_effect=collect), patch.object(producer, "render", side_effect=self.picture):
            result = producer.produce_lead("gfs", "2026111500", 24, self.root, set(),
                                          lambda product, domain, path, alias_of=None: entries.append((product, domain)))
        self.assertFalse(result["complete"])
        self.assertEqual(len(entries), 14)
        self.assertIn(("wnd850", "asia"), entries)

    def test_upper_air_first_then_surface_publishes_the_same_images(self):
        """Drawing a lead in two passes (with_surface=False, then the rest) publishes the same
        products, byte for byte, as one pass; only the order and the timing change."""
        def picture(arrays, cycle, hour, product, domain, *args, **kwargs):
            data = np.tile(np.array([0, 255], dtype=np.uint8), (16, 8))
            data[0, :4] = sum(map(ord, product + domain)) % 256, len(arrays) % 256, hour % 256, \
                int(np.nansum(arrays.get("pressure_msl", 0))) % 256
            return Image.fromarray(data).convert("RGB")
        def winter(extra, base, hour, interval, **kwargs):
            return {**base, "total_snowfall_water_equivalent": np.ones((2, 2)),
                    "total_snowfall_depth_diagnostic": np.ones((2, 2))}, {}
        def run(passes):
            images = {}
            def publish(product, domain, path, alias_of=None):
                images[product, domain] = (Path(path).read_bytes() if path else None, alias_of)
            existing, results = set(), []
            for with_surface in passes:
                with patch.object(producer, "collect", return_value=(self.base, {}, {})), \
                        patch.object(producer, "winter_fields", side_effect=winter), \
                        patch.object(ExtraFields, "total_rain",
                                     return_value=Decoded(np.ones((2, 2)), self.base["latitude"],
                                                          self.base["longitude"], {})), \
                        patch.object(producer, "render", side_effect=picture):
                    results.append(producer.produce_lead("ecmwf", "2026122100", 252, self.root, existing,
                                                         publish, with_surface=with_surface))
                existing |= {policy.key("ecmwf", "2026122100", 252, product, domain) for product, domain in images}
            return images, results
        single, (one,) = run([True])
        split, (upper, rest) = run([False, True])
        self.assertTrue(one["complete"])
        self.assertEqual((upper["complete"], upper["pending_reason"]), (False, policy.SURFACE_LOADING))
        self.assertTrue(rest["complete"])
        self.assertEqual(split, single)
        upper_keys = {(product, domain) for product in policy.products("2026122100") for domain in ("asia", "hkor")}
        self.assertLess(upper_keys, set(single))

    def test_lossless_encoder_preserves_pixels(self):
        original = self.picture()
        path = self.root / "chart.webp"
        producer.encode(original, path)
        with Image.open(path) as decoded:
            self.assertEqual(decoded.format, "WEBP")
            np.testing.assert_array_equal(np.asarray(original), np.asarray(decoded.convert("RGB")))

    def test_winter_composites_match_the_operational_comparison_size(self):
        panels=[self.picture() for _ in range(3)]
        self.assertEqual(producer.compose(panels,False,"2026120512").size,(1750,660))
        self.assertEqual(producer.compose(panels,True,"2026120512").size,(600,2000))

    def test_winter_composites_from_the_kim_cutover_match_kmas_three_panel_size(self):
        panels=[Image.new("RGB",(584,666),"white") for _ in range(3)]
        self.assertEqual(producer.compose(panels,False,"2026120518").size,(1752,666))
        self.assertEqual(producer.compose(panels,True,"2026120518").size,(584,1998))

    def test_rain_prefix_reuses_previous_native_intervals(self):
        extra = ExtraFields(self.root, "gfs", "2026111500")
        field = Decoded(np.ones((2, 2)), self.base["latitude"], self.base["longitude"], {})
        with patch("public_charts.extended_sources.collect_rainfall", return_value=(field.values, field, [])) as collect:
            first = extra.total_rain(6)
            second = extra.total_rain(12)
            self.assertEqual(collect.call_count, 4)
            np.testing.assert_array_equal(first.values, np.full((2, 2), 2.))
            np.testing.assert_array_equal(second.values, np.full((2, 2), 4.))
            again = extra.total_rain(12)
            self.assertEqual(collect.call_count, 4)
            np.testing.assert_array_equal(second.values, again.values)

    def test_surface_prefetch_batches_inventory_and_reuses_verified_fields(self):
        extra = ExtraFields(self.root,"gfs","2026111606")
        keys={"temperature_2m","specific_humidity_2m","surface_pressure"}
        fields={key:Decoded(np.ones((2,2)),self.base["latitude"],self.base["longitude"],{"endStep":6}) for key in keys}
        with patch.object(extra.provider,"sflux_surface",return_value=fields) as fetch:
            extra.prefetch(6,keys,sflux=True)
            extra.prefetch(6,keys,sflux=True)
            for key in keys:
                np.testing.assert_array_equal(extra.get(6,key,sflux=True).values,fields[key].values)
        fetch.assert_called_once_with("2026111606",6,keys)

    def test_checksum_corruption_rejects_checkpoint(self):
        extra = ExtraFields(self.root, "gfs", "2026111500")
        extra.save_checkpoint("rain/003.npz", {"values": np.array([1.])})
        (extra.checkpoints / "rain/003.npz").write_bytes(b"corrupt")
        self.assertIsNone(extra.checkpoint("rain/003.npz"))

    def test_prune_derived_checkpoints_only(self):
        root = self.root / "checkpoints"
        cycles = policy.cycle_candidates("cmc", datetime(2026, 11, 16, tzinfo=timezone.utc), 8)
        for cycle in cycles:
            (root / cycle / "cmc").mkdir(parents=True)
        outside = self.root / "personal.txt"
        outside.write_text("untouched")
        prune_checkpoints(root)
        self.assertEqual(len(list(root.iterdir())), 6)
        self.assertEqual(outside.read_text(encoding="utf-8"), "untouched")

    def test_prune_keeps_each_models_newest_cycles_and_reports_bytes(self):
        root = self.root / "checkpoints"
        now = datetime(2026, 11, 16, tzinfo=timezone.utc)
        for model in ("gfs", "cmc"):
            for cycle in policy.cycle_candidates(model, now, 5):
                (root / cycle / model).mkdir(parents=True, exist_ok=True)
                (root / cycle / model / "total.npz").write_bytes(b"x" * 10)
        events = []
        prune_checkpoints(root, keep_cycles=3, emit=events.append)
        for model in ("gfs", "cmc"):
            kept = sorted(path.parent.name for path in root.glob(f"*/{model}"))
            self.assertEqual(kept, sorted(policy.cycle_candidates(model, now, 5))[-3:])
        self.assertEqual(events, [{"event": "checkpoints_pruned", "bytes_before": 100, "bytes_after": 60,
                                   "removed": 4, "keep_cycles": 3, "max_bytes": None}])
        with self.assertRaises(ValueError):
            prune_checkpoints(root, keep_cycles=0)

    def test_coordinator_prunes_checkpoints_and_superseded_caches_after_saving(self):
        workflow = (Path(__file__).resolve().parents[1]/".github/workflows/public_charts.yml").read_text(encoding="utf-8")
        steps = workflow.split("\n      - ")
        def step(name):
            return next(index for index, item in enumerate(steps) if item.startswith(f"name: {name}"))
        prune, save = step("Limit derived checkpoint cache"), step("Save verified checkpoints")
        delete = step("Delete superseded checkpoint and input caches")
        self.assertIn("--checkpoint-cycles 3", steps[prune])
        self.assertIn("id: prefix-save", steps[save])
        input_save = next(index for index, item in enumerate(steps) if "id: input-save" in item)
        self.assertLess(save, delete)
        self.assertLess(input_save, delete)
        body = steps[delete]
        self.assertIn("steps.prefix-save.outcome == 'success' && steps.prefix-cache.outputs.cache-primary-key", body)
        self.assertIn("steps.input-save.outcome == 'success' && steps.input-cache.outputs.cache-primary-key", body)
        self.assertIn("entries.some(entry => entry.key === current)", body, "a save that did not land deletes nothing")
        self.assertIn("continue-on-error: true", body)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.manifest = policy.public_manifest([row(file_id="keep")])
        self.plan = {"namespace": "cds-public-charts-v1", "folder_id": "folder",
                     "manifest_sha256": hashlib.sha256(manifest_bytes(self.manifest)).hexdigest(),
                     "delete_ids": ["expired"]}
        self.deleted = []
        from unittest.mock import Mock
        self.store = Mock(folder_id="folder")
        self.store.new_upload_worker.return_value = self.store
        self.store.read_json.side_effect = lambda name, default: self.manifest if name == "manifest.json" else {}
        self.store.inventory.return_value = [{"id": "expired", "appProperties": {"kind": "image"}}]
        self.store.delete_managed.side_effect = self.deleted.append

    def test_only_after_exact_publication(self):
        with self.assertRaises(ValueError):
            finalize_cleanup(self.store, self.manifest, self.plan, {})
        self.assertEqual(self.deleted, [])
        self.assertEqual(finalize_cleanup(self.store, self.manifest, self.plan, self.manifest, grace_seconds=0), 1)
        self.assertEqual(self.deleted, ["expired"])

    def test_publication_grace_period_preserves_cached_links(self):
        state={}
        self.store.read_json.side_effect=lambda name, default: self.manifest if name=="manifest.json" else state
        self.store.write_json.side_effect=lambda name, payload: state.update(payload)
        self.assertEqual(finalize_cleanup(self.store,self.manifest,self.plan,self.manifest,now=1000),0)
        self.assertEqual(self.deleted,[])
        self.assertEqual(state["pending_delete_after"],{"expired":1600})
        self.assertEqual(finalize_cleanup(self.store,self.manifest,self.plan,self.manifest,now=1601),1)
        self.assertEqual(self.deleted,["expired"])

    def test_retained_files_and_private_json_are_never_deleted(self):
        for file_id in ("keep", "state"):
            self.plan["delete_ids"] = [file_id]
            self.store.inventory.return_value = [{"id": "state", "appProperties": {"kind": "json"}}]
            with self.assertRaises(ValueError):
                finalize_cleanup(self.store, self.manifest, self.plan, self.manifest)
        self.assertEqual(self.deleted, [])

    def test_wrong_folder_or_changed_manifest_blocks_cleanup(self):
        self.plan["folder_id"] = "vtg-folder"
        with self.assertRaises(ValueError):
            finalize_cleanup(self.store, self.manifest, self.plan, self.manifest)
        self.assertEqual(self.deleted, [])

    def test_cleanup_budget_keeps_unattempted_ids_and_original_deadlines(self):
        state={"pending_delete_after":{"expired":10}}
        self.store.read_json.side_effect=lambda name,default:self.manifest if name=="manifest.json" else state
        self.assertEqual(finalize_cleanup(self.store,self.manifest,self.plan,self.manifest,
                                         now=1000,max_seconds=0),0)
        self.assertEqual(state["pending_delete_after"],{"expired":10})
        self.assertFalse(self.deleted)

    def test_failed_delete_is_preserved_for_retry_before_error_is_raised(self):
        state={"pending_delete_after":{"expired":10}}
        self.store.read_json.side_effect=lambda name,default:self.manifest if name=="manifest.json" else state
        self.store.delete_managed.side_effect=RuntimeError("retry")
        with self.assertRaisesRegex(RuntimeError,"retry"):
            finalize_cleanup(self.store,self.manifest,self.plan,self.manifest,now=1000)
        self.assertEqual(state["pending_delete_after"],{"expired":10})

    def test_independent_deletes_overlap_with_bounded_threads(self):
        import threading
        gate=threading.Barrier(3)
        ids=["old1","old2","old3"]
        self.plan["delete_ids"]=ids
        self.store.inventory.return_value=[{"id":value,"appProperties":{"kind":"image"}} for value in ids]
        def remove(value):
            gate.wait(timeout=5)
            self.deleted.append(value)
        self.store.delete_managed.side_effect=remove
        self.assertEqual(finalize_cleanup(self.store,self.manifest,self.plan,self.manifest,grace_seconds=0),3)
        self.assertCountEqual(self.deleted,ids)

    def test_cleanup_recovers_largest_files_first_within_the_same_budget(self):
        state={"pending_delete_after":{"small":20,"large":30,"medium":10}}
        self.store.read_json.side_effect=lambda name,default:self.manifest if name=="manifest.json" else state
        self.plan["delete_ids"]=["small","large","medium"]
        self.store.inventory.return_value=[{"id":key,"size":size,"appProperties":{"kind":"image"}}
                                           for key,size in [("small","100"),("large","900"),("medium","500")]]
        self.assertEqual(finalize_cleanup(self.store,self.manifest,self.plan,self.manifest,
                                         workers=1,max_files=1,now=1000),1)
        self.assertEqual(self.deleted,["large"])
        self.assertEqual(state["pending_delete_after"],{"small":20,"medium":10})

    def test_twelve_cleanup_io_workers_remain_bounded_and_keep_unattempted_files(self):
        gate=threading.Barrier(12)
        ids=[f"old{i:02}" for i in range(13)]
        self.plan["delete_ids"]=ids
        self.store.inventory.return_value=[{"id":key,"appProperties":{"kind":"image"}} for key in ids]
        def remove(key):
            gate.wait(timeout=5)
            self.deleted.append(key)
        self.store.delete_managed.side_effect=remove
        self.assertEqual(finalize_cleanup(self.store,self.manifest,self.plan,self.manifest,
                                         grace_seconds=0,max_files=12),12)
        self.assertEqual(len(self.deleted),12)
        self.assertNotIn(ids[-1],self.deleted)
        for count in (0,13):
            with self.assertRaisesRegex(ValueError,"limits"):
                finalize_cleanup(self.store,self.manifest,self.plan,self.manifest,workers=count)


if __name__ == "__main__":
    unittest.main()
