import json
import unittest
from pathlib import Path

from shapely.geometry import shape


MAPS = Path(__file__).resolve().parents[1] / "public_charts/maps"


class FormerGwangjuBoundaryTest(unittest.TestCase):
    def test_outline_sits_inside_merged_province(self):
        provinces = json.loads((MAPS / "korea_ctp_law.geojson").read_text(encoding="utf-8-sig"))
        merged = [shape(f["geometry"]) for f in provinces["features"] if f["properties"]["CTPRVN_CD"] == "12"]
        others = [shape(f["geometry"]) for f in provinces["features"] if f["properties"]["CTPRVN_CD"] != "12"]
        former = json.loads((MAPS / "gwangju_former_boundary.geojson").read_text(encoding="utf-8"))
        outline = [shape(f["geometry"]) for f in former["features"]]
        self.assertEqual(len(merged), 1)
        self.assertEqual(len(outline), 1)
        gwangju = outline[0]
        self.assertTrue(gwangju.is_valid)
        self.assertTrue(gwangju.within(merged[0]))
        self.assertFalse(any(gwangju.intersects(other) for other in others))
        # Five gu, about 501 km2 (deg2 scaled by ~111 km x ~91 km at 35.15N).
        self.assertAlmostEqual(gwangju.area * 111.0 * 91.0, 500, delta=15)
        self.assertAlmostEqual(gwangju.centroid.x, 126.84, delta=.05)
        self.assertAlmostEqual(gwangju.centroid.y, 35.16, delta=.05)


if __name__ == "__main__":
    unittest.main()
