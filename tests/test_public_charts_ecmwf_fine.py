"""ECMWF 06/18Z Korea charts from the 0.1 deg open data (policy.ECMWF_FINE)."""
import json
import unittest
from datetime import datetime, timezone
from unittest import mock

import numpy as np

from public_charts import grib_stage, monitor, policy, sources, watch_targets
from public_charts.meteogram import sources as mg

CYCLE = "2026122306"


def index(*items):
    return "\n".join(json.dumps({"param": param, "levtype": "pl" if level else "sfc", "levelist": level,
                                 "_offset": n * 100, "_length": 100})
                     for n, (param, level) in enumerate(items)).encode()


class PolicyTests(unittest.TestCase):
    def test_korea_only_on_06_and_18_utc_from_its_first_cycle(self):
        self.assertTrue(policy.supports_cycle("ecmwf01", CYCLE))
        self.assertFalse(policy.supports_cycle("ecmwf01", "2026122300"))
        self.assertEqual(policy.start_cycle("ecmwf01"), "2026122206")
        self.assertEqual(policy.hours("ecmwf01", CYCLE), policy.hours("ecmwf", CYCLE))
        fine, coarse = (policy.expected_keys(model, CYCLE, 24) for model in ("ecmwf01", "ecmwf"))
        self.assertEqual({key.split("/", 1)[1] for key in fine},
                         {key.split("/", 1)[1] for key in coarse if key.endswith("/hkor")})
        self.assertFalse(policy.korea_staged("ecmwf01", CYCLE, 24))

    def test_no_alert_for_the_first_cycle_drawn_late(self):
        runs = {item["run"] for item in watch_targets.due(datetime(2026, 12, 23, 7, tzinfo=timezone.utc))}
        self.assertTrue({"ecmwf01/2026122306", "ecmwf01/2026122218"} <= runs)
        self.assertNotIn("ecmwf01/2026122206", runs)

    def test_the_title_names_the_grid_that_was_drawn(self):
        fine, coarse = np.arange(28, 46.05, .1, dtype=np.float32), np.arange(-5, 85.1, .25)
        for model in ("ecmwf", "ecmwf01"):
            self.assertEqual(policy.chart_title(model, CYCLE, fine), "ECMWF IFS 0.1\u00b0 (TCo1279 L137)")
        for latitude in (coarse, coarse[::-1]):
            self.assertEqual(policy.chart_title("ecmwf", "2026122218", latitude), "ECMWF IFS 0.25\u00b0 (TCo1279 L137)")
        self.assertEqual(policy.chart_title("ecmwf01", "2026122206", fine), "ECMWF IFS 0.1\u00b0 (TCo1279 L137)")
        self.assertEqual(policy.chart_title("ecmwf", "2026122200", coarse), "ECMWF IFS (TCo1279 L137)")
        self.assertEqual(policy.chart_title("cmc", "2026122212", coarse), "CMC GDPS (GEM 0.135\u02da L84)")
        self.assertEqual(policy.chart_title("cmc", "2026122300", coarse), policy.TITLES["cmc"])
        for model in set(policy.TITLES) - {"ecmwf", "ecmwf01"}:
            self.assertEqual(policy.chart_title(model, CYCLE, coarse), policy.TITLES[model])
            self.assertEqual(policy.TITLES[model], sources.MODELS[model]["name"])


class SourceTests(unittest.TestCase):
    def test_two_files_cut_to_korea_and_the_smaller_height_field(self):
        lat, lon = np.arange(20, 60, .1), np.arange(100, 150, .1)
        decoded, asked = [], []

        def decode(client, url, span, cycle, hour, key):
            decoded.append((url.rsplit("-", 1)[1], span[0], key))
            return sources.Decoded(np.zeros((len(lat), len(lon)), np.float32), lat, lon, {})

        def inventory(self, url):
            asked.append(url)
            return index(("gh", "500"), ("z", "500"), ("t", "850")) if "-pl." in url else index(("msl", None), ("tp", None))

        with mock.patch.object(sources, "decode_message", decode), \
                mock.patch.object(sources.Provider, "_inventory", inventory):
            fields = sources.Provider("ecmwf01", mock.Mock()).fetch(CYCLE, 24, {"geopotential_500", "pressure_msl"})
        self.assertEqual({url.split("/forecasts")[-1].rsplit("/", 1)[1] for url in asked},
                         {f"{CYCLE}0000-24h-oper-fc-sfc.index", f"{CYCLE}0000-24h-oper-fc-pl.index"})
        self.assertIn(("pl.grib2", 0, "geopotential_500"), decoded)   # gh, not z
        for field in fields.values():
            self.assertEqual((field.latitude[0], field.latitude[-1], field.longitude[0], field.longitude[-1]),
                             (28., 46., 114., 139.))
            self.assertEqual(field.values.shape, (181, 251))

    def test_the_probe_reads_the_fine_index(self):
        urls = monitor.probe_sources({"model": "ecmwf01", "cycle": CYCLE, "hour": 24})
        self.assertTrue(all(url.endswith(f"/20261223/06z/ifs/0p1/oper/{CYCLE}0000-24h-oper-fc-pl.index") for url, _ in urls))


class SharedDownloadTests(unittest.TestCase):
    def test_the_meteogram_takes_the_charts_messages(self):
        fine = "/20261223/06z/ifs/0p1/oper/x-sfc.grib2"
        self.assertEqual(grib_stage.model_of(fine), "ecmwf")
        self.assertIsNone(grib_stage.model_of(fine.replace("0p1", "0p25")))
        self.assertTrue(mg.charts_stage("ecmwf", CYCLE))
        for cycle in ("2026122300", "2026122118"):
            self.assertFalse(mg.charts_stage("ecmwf", cycle))

    def test_it_waits_at_every_lead_while_the_charts_keep_up(self):
        reader = mock.Mock(staged=lambda model, cycle, lead: lead <= 84)
        now = datetime(2026, 12, 23, 14, 40, tzinfo=timezone.utc)
        with mock.patch.object(grib_stage, "READER", reader), mock.patch.object(mg, "_stage_waits", {}), \
                mock.patch.object(mg, "_stage_gave_up", set()):
            mg.wait_for_charts("ecmwf", CYCLE, 84, now=now)
            with self.assertRaises(sources.NotReady):
                mg.wait_for_charts("ecmwf", CYCLE, 87, now=now)   # between two chart leads
            mg.wait_for_charts("ecmwf", CYCLE, 93, now=now)       # the charts are not there yet: no wait


if __name__ == "__main__":
    unittest.main()
