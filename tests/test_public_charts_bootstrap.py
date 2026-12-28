"""Scripts that a workflow runs before its dependencies are installed must open without them."""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEAVY = ("numpy", "scipy", "matplotlib", "cartopy", "metpy", "eccodes", "pyproj")


class Bootstrap(unittest.TestCase):
    def test_entry_points_open_before_the_runtime_is_installed(self):
        # 12-28: a top-level numpy import in chart_style stopped every production run at its first step.
        for name in ("public_charts_runner", "public_charts_runtime", "public_charts_r2_compare", "public_charts.policy"):
            with self.subTest(name):
                code = f"import sys; sys.modules.update(dict.fromkeys({HEAVY!r})); import {name}"
                result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr[-800:])


if __name__ == "__main__":
    unittest.main()
