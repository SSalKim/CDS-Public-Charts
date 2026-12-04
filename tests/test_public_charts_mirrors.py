from pathlib import Path
import re
import unittest
from unittest.mock import patch

import requests

from public_charts import sources
from public_charts.sources import NotReady, Provider

ROOT = Path(__file__).resolve().parents[1]


class MirrorTests(unittest.TestCase):
    def setUp(self):
        sources._demoted_mirrors.clear()
        self.addCleanup(sources._demoted_mirrors.clear)

    def test_unreachable_first_mirror_is_tried_last_for_later_files(self):
        calls = []
        def retrieve(url):
            calls.append(url)
            if "first.example" in url:
                raise requests.ConnectTimeout("no route")
            return url
        urls = ["https://first.example/a.grib2", "https://second.example/a.grib2"]
        with patch("builtins.print") as printed:
            self.assertEqual(Provider._mirrors(urls, retrieve), urls[1])
            self.assertEqual(Provider._mirrors(urls, retrieve), urls[1])
        self.assertEqual(calls, [urls[0], urls[1], urls[1]])
        self.assertEqual(printed.call_count, 1, "the demotion is reported once")
        with patch.object(sources.time, "monotonic", return_value=sources.time.monotonic()+601):
            self.assertEqual(sources.mirror_order(urls), urls)

    def test_missing_file_or_slow_body_does_not_demote_a_mirror(self):
        urls = ["https://first.example/a.grib2", "https://second.example/a.grib2"]
        for error in (NotReady("HTTP 404"), requests.ReadTimeout("slow")):
            def retrieve(url, error=error):
                if "first.example" in url:
                    raise error
                return url
            Provider._mirrors(urls, retrieve)
        self.assertEqual(sources.mirror_order(urls), urls)

    def test_a_single_source_is_never_demoted(self):
        def retrieve(url):
            raise requests.ConnectionError("down")
        with self.assertRaises(NotReady):
            Provider._mirrors(["https://only.example/a.grib2"], retrieve)
        self.assertFalse(sources._demoted_mirrors)


class HostedHelperCacheTests(unittest.TestCase):
    def test_hosted_helper_caches_live_at_the_coordinators_path(self):
        coordinator = (ROOT/".github/workflows/public_charts.yml").read_text(encoding="utf-8")
        helper = (ROOT/".github/workflows/public_charts_helper.yml").read_text(encoding="utf-8")
        work = re.search(r'"CHART_WORK=(\$RUNNER_TEMP/[^"]+)"', coordinator).group(1)
        self.assertIn(f'cache_work="{work}"', helper)
        for cache in ("raw-cache/checkpoints", "raw-cache/prepared"):
            self.assertIn("${{ env.CHART_WORK }}/"+cache, coordinator)
            self.assertIn("${{ env.CHART_CACHE_WORK }}/"+cache, helper)


if __name__ == "__main__":
    unittest.main()
