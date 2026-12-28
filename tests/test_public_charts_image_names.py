"""File names of the charts from policy.IMAGE_PREFIX_CUTOVER: ecmw1 (0.1 deg), ecmw2 (0.25 deg), wn3.

UKMO charts are ukum from policy.UKUM_PREFIX_CUTOVER."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import numpy as np
from PIL import Image

from public_charts import policy, producer, r2, r2_keys, weathernext_daily as daily
from public_charts.uploads import UploadPool

OLD, OFF, MAIN = "2026122400", "2026122406", "2026122412"
SHA = "a" * 64


def name(model, cycle, domain, **options):
    return r2.image_name(model, cycle, 24, "gph500", domain, SHA, **options)


class EcmwfNameTests(unittest.TestCase):
    def test_the_prefix_names_the_grid(self):
        for model, cycle, domain, prefix in (("ecmwf", MAIN, "hkor", "ecmw1"), ("ecmwf", MAIN, "asia", "ecmw2"),
                                             ("ecmwf01", OFF, "hkor", "ecmw1"), ("ecmwf", OFF, "hkor", "ecmw2"),
                                             ("ecmwf", OFF, "asia", "ecmw2"), ("gfs", MAIN, "hkor", "gfs"),
                                             ("ecmwf", OLD, "hkor", "ecmwf"), ("ecmwf01", "2026122318", "hkor", "ecmwf01")):
            with self.subTest(model=model, cycle=cycle, domain=domain):
                self.assertEqual(name(model, cycle, domain), f"{prefix}_{domain}_gph500_s024_{cycle}_{SHA[:16]}.webp")
        self.assertTrue(name("ecmwf", MAIN, "hkor", coarse=True).startswith("ecmw2_hkor_"))
        self.assertTrue(name("ecmwf", OLD, "hkor", coarse=True).startswith("ecmwf_hkor_"))

    def manifest(self, model, cycle, stored):
        row = {"model": model, "cycle": cycle, "hour": 24, "product": "gph500", "domain": "hkor", "size": 1, "sha256": SHA,
               "file_id": r2.r2_file_id(stored), "r2": stored, "url": r2.public_url(model, cycle, stored)}
        return {"models": {}, "charts": [row]}

    def test_the_manifest_takes_new_and_earlier_names_of_the_same_model_only(self):
        for model, cycle, stored in (("ecmwf", MAIN, name("ecmwf", MAIN, "hkor")), ("ecmwf01", OFF, name("ecmwf01", OFF, "hkor")),
                                     ("ecmwf", OFF, name("ecmwf", OFF, "hkor")), ("ecmwf", OLD, name("ecmwf", OLD, "hkor"))):
            self.assertEqual(r2.split_manifest(self.manifest(model, cycle, stored))[1][f"{model}/{cycle}"]["charts"][0][4], {"r2": stored})
        for model, cycle, stored in (("gfs", MAIN, name("ecmwf", MAIN, "hkor")), ("ecmwf01", OFF, name("ecmwf", OFF, "hkor")),
                                     ("ecmwf", MAIN, name("ecmwf01", OFF, "hkor"))):
            with self.assertRaises(ValueError):
                r2.split_manifest(self.manifest(model, cycle, stored))

    def test_the_isentropic_charts_are_named_by_their_surface(self):
        stored = r2.image_name("ecmwf", MAIN, 24, "isen300", "hkor", SHA)
        self.assertEqual(stored, f"ecmw1_korea_isen_300K_s024_{MAIN}_{SHA[:16]}.webp")
        self.assertTrue(r2_keys.PATTERN.fullmatch(r2.image_key("ecmwf", MAIN, stored)))
        manifest = self.manifest("ecmwf", MAIN, stored)
        manifest["charts"][0]["product"] = "isen300"
        self.assertEqual(r2.split_manifest(manifest)[1][f"ecmwf/{MAIN}"]["charts"][0][1:3], ["hkor", "isen300"])

    def test_single_and_packed_uploads_name_a_coarse_map_alike(self):
        client = mock.Mock()
        mirror = r2.ImageMirror(lambda: client, emit=lambda item: None)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "x.webp"
            path.write_bytes(b"image")
            item = {"key": policy.key("ecmwf", MAIN, 252, "gph500", "hkor"), "path": path, "size": 5}
            for extra, prefix in (({}, "ecmw1"), ({"coarse": True}, "ecmw2")):
                single = UploadPool(mock.Mock(), 1, mirror=mirror, r2_only=True).upload({**item, **extra})
                packed = mirror.pack([({**item, **extra}, None)])[0]
                self.assertTrue(single["r2"].startswith(prefix + "_hkor_gph500_s252_"))
                self.assertEqual(single["file_id"], packed["file_id"])

    def test_the_producer_marks_korea_maps_drawn_from_the_coarse_fields(self):
        picture = Image.fromarray(np.tile(np.array([0, 255], dtype=np.uint8), (16, 8))).convert("RGB")
        for step, coarse in ((.1, set()), (.25, {"hkor"})):
            axis = lambda start: start + step * np.arange(4)
            base = {"latitude": axis(35.), "longitude": axis(127.), "pressure_msl": np.full((4, 4), 101000.),
                    "precipitation": np.ones((4, 4))}
            marked, stored = set(), []

            def publish(product, domain, path, alias_of=None, coarse=False):
                stored.append(domain)
                if coarse:
                    marked.add(domain)
            with tempfile.TemporaryDirectory() as folder, \
                    mock.patch.object(producer, "korea_grid", return_value=None), \
                    mock.patch.object(producer, "collect", return_value=(base, {}, {})), \
                    mock.patch.object(producer, "crop", side_effect=lambda fields, domain: fields), \
                    mock.patch.object(producer, "render", return_value=picture):
                producer.produce_lead("ecmwf", MAIN, 252, folder, set(), publish, with_surface=False)
            self.assertEqual(set(stored), {"asia", "hkor"})
            self.assertEqual(marked, coarse)


class UkmoNameTests(unittest.TestCase):
    BEFORE, FROM = "2026122806", "2026122812"

    def test_ukmo_charts_are_named_ukum_from_the_cutover(self):
        for cycle, prefix in ((self.BEFORE, "ukmo"), (self.FROM, "ukum"), ("2026122818", "ukum")):
            for domain in ("asia", "hkor"):
                self.assertEqual(name("ukmo", cycle, domain), f"{prefix}_{domain}_gph500_s024_{cycle}_{SHA[:16]}.webp")

    def test_the_folder_and_the_manifest_row_stay_ukmo(self):
        manifest = EcmwfNameTests().manifest
        for cycle in (self.BEFORE, self.FROM):
            stored = name("ukmo", cycle, "hkor")
            self.assertEqual(r2.image_key("ukmo", cycle, stored), f"charts/ukmo/{cycle}/{stored}")
            rows = r2.split_manifest(manifest("ukmo", cycle, stored))[1][f"ukmo/{cycle}"]["charts"]
            self.assertEqual(rows[0][4], {"r2": stored})
        with self.assertRaises(ValueError):
            r2.split_manifest(manifest("gfs", self.FROM, name("ukmo", self.FROM, "hkor")))


class WeatherNextNameTests(unittest.TestCase):
    def test_a_chart_is_named_like_the_other_models_from_the_cutover(self):
        digest = hashlib.sha256(b"x").hexdigest()[:16]
        for cycle, stored, listed in ((MAIN, f"wn3_asia_gph500_s006_{MAIN}_{digest}", f"wn3_asia_gph500_s006_{MAIN}_{digest}"),
                                      (OLD, "006_gph500_asia", "gph500_asia")):
            self.assertEqual(daily.image_name(cycle, 6, "gph500_asia", b"x"), stored)
            self.assertEqual(daily.listed_name(stored), listed)
            self.assertEqual(daily.stored_name("6", listed), stored)
            self.assertEqual(r2_keys.STATE_CHART_IMAGE("weathernext", cycle, stored), f"state/charts/weathernext/{cycle}/{stored}.webp")


if __name__ == "__main__":
    unittest.main()
