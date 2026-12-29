"""AIFS-ENS charts: which are drawn, what is stored and listed, and how a broken run is continued."""
from concurrent.futures import Future
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from public_charts import r2_keys
from public_charts.ensemble import daily, fetch

CYCLE = "2026122900"


class Now:
    """Runs each job at once."""

    def submit(self, job, *arguments):
        future = Future()
        try:
            future.set_result(job(*arguments))
        except Exception as error:
            future.set_exception(error)
        return future


def fake_draw(kind, argument, charts, cycle, folder):
    done = []
    for product, variant, place in charts:
        path = Path(folder)/f"{product}_{variant}_{place}.webp"
        path.write_bytes(f"{product} {variant} {place} {cycle}".encode())
        done.append(((product, variant, place), str(path)))
    return done


class EnsembleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.events, self.fetched = Path(folder.name), [], []
        self.storage = daily.Folder(self.root/"bucket")
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)

    def run_daily(self, *, bad=(), now=datetime(2026, 12, 29, 7, tzinfo=timezone.utc), **options):
        def fetch_one(cycle, lead, between=False):
            if lead in bad:
                raise RuntimeError("no answer")
            self.fetched.append(lead)
            return 1000
        with patch.object(daily, "fetch_one", fetch_one), patch.object(daily, "draw", fake_draw), \
                patch.object(daily, "station_series", lambda cycle: None), \
                patch.object(fetch, "complete", options.pop("complete", lambda cycle: None)):
            return daily.run(self.storage, self.root/"work", self.events.append, now=now, pool=Now(), **options)

    def index(self):
        return json.loads(self.storage.get(r2_keys.ENSEMBLE_INDEX))["cycles"]

    def listed(self, cycle=CYCLE):
        return json.loads(self.storage.get(r2_keys.ENSEMBLE_RUN(daily.MODEL, cycle, self.index()[cycle]["rev"])))["charts"]

    def test_a_run_is_stored_whole_and_every_row_finds_its_own_image(self):
        self.assertEqual(self.run_daily(), 0)
        rows = self.listed()
        # 61 leads of 15 maps, 60 of 4 probabilities, 20 rain sheets, 58 stations x 3
        self.assertEqual(len(rows), 61*15 + 60*4 + 20 + 58*3)
        self.assertTrue(self.index()[CYCLE]["complete"])
        for product, variant, place, where in rows:
            day, digest, span = where.split("/")
            start, size = map(int, span.split("-"))
            body = self.storage.get(r2_keys.CHART_PACK(day, digest))[start:start+size]
            self.assertEqual(body.decode(), f"{product} {variant} {place} {CYCLE}")
        self.assertEqual(list((self.root/"work").glob("**/*.webp")), [])

    def test_a_failed_lead_is_drawn_by_the_next_start_and_nothing_twice(self):
        self.assertEqual(self.run_daily(bad=(120,)), 1)
        self.assertFalse(self.index()[CYCLE]["complete"])
        before = {tuple(row[:3]): row[3] for row in self.listed()}
        self.assertFalse(any(place == 120 for _, _, place in before))
        self.assertTrue(any(place == 114 for _, _, place in before))
        self.assertEqual(self.run_daily(), 0)
        after = {tuple(row[:3]): row[3] for row in self.listed()}
        self.assertTrue(self.index()[CYCLE]["complete"])
        self.assertEqual({chart: after[chart] for chart in before}, before)
        self.assertEqual(len(list((self.root/"bucket/ensemble/aifsens").glob("*.json"))), 1)     # the old list is gone
        self.fetched.clear()
        self.assertEqual(self.run_daily(), 0)
        self.assertEqual(self.fetched, [])

    def test_time_is_up(self):
        self.assertEqual(self.run_daily(minutes=-1), 1)
        self.assertEqual(self.events[-1]["charts"], 0)

    def test_the_run_before_is_drawn_while_the_newest_is_not_published(self):
        def complete(cycle):
            if cycle == "2026122912":
                raise fetch.NotReady("missing")
        self.run_daily(now=datetime(2026, 12, 29, 14, tzinfo=timezone.utc), complete=complete, leads=[6])
        self.assertEqual(list(self.index()), [CYCLE])
        self.assertFalse(self.index()[CYCLE]["complete"])       # some leads only

    def test_old_runs_leave_the_index(self):
        self.run_daily(leads=[6])
        self.run_daily(leads=[6], now=datetime(2027, 1, 2, 7, tzinfo=timezone.utc))
        self.assertEqual(list(self.index()), ["2027010200"])
        self.assertEqual(len(list((self.root/"bucket/ensemble/aifsens").glob("*.json"))), 1)

    def test_only_00_and_12_utc(self):
        now = datetime(2026, 12, 29, 19, tzinfo=timezone.utc)
        self.assertEqual(daily.candidate_cycles(now), ["2026122912", "2026122900"])

    def test_reduced_fields(self):
        tp = np.zeros((52, 721, 1440), "f4")
        tp[3, 210, 508] = .0125                                # m, at 37.5N 127E
        kept = fetch.reduce("tp", tp, "m")["tp"]
        self.assertEqual((kept.shape, kept.dtype), ((52, 321, 721), np.dtype("u2")))
        self.assertEqual(kept[3, 150, 388], 250)
        height = np.full((52, 721, 1440), 5500*9.80665, "f4")
        height[51] = 0                                          # AIFS-Single is no member
        kept = fetch.reduce("z500", height, "m**2 s**-2")
        self.assertAlmostEqual(float(kept["z500_mean"][100, 100]), 5500, delta=.01)
        self.assertAlmostEqual(float(kept["z500_sd"].max()), 0, delta=.01)

    def test_a_missing_member_is_not_drawn(self):
        def index(name, wanted):
            members = range(1, 50) if name.endswith("pf") else (0,)
            return {(field, member): (0, 1) for field in wanted for member in members}
        with patch.object(fetch, "index", index), patch.object(fetch, "get", lambda *_: b"x"):
            with self.assertRaisesRegex(fetch.NotReady, "1 of 52"):
                fetch.fetch(CYCLE, 6, self.root/"raw/006.npz")
        self.assertFalse((self.root/"raw/006.npz").exists())

    def test_three_hourly_charts_need_every_interpolated_lead(self):
        from public_charts.ensemble import maps
        daily.start(self.root)
        (self.root/"mid").mkdir()
        for lead in range(3, 136, 6):
            self.assertFalse(maps.three_hourly())
            (self.root/f"mid/{lead:03}.npz").write_bytes(b"")
        self.assertTrue(maps.three_hourly())
        self.assertFalse(maps.three_hourly(147))

    def test_rain_periods_are_those_of_the_kma_charts(self):
        from public_charts.ensemble import maps
        daily.start(self.root)

        def periods(kind, cycle):
            found = []
            with patch.object(maps, "panel", lambda canvas, frame, first, last, *_: found.append((first, last))), \
                    patch.object(maps.Canvas, "save", lambda canvas, path: maps.plt.close(canvas.fig)):
                maps.rain(kind, "no5", cycle, "unused")
            return found
        self.assertEqual(periods("mp06", CYCLE)[0], (0, 6))                 # raw leads only
        self.assertEqual(periods("days", CYCLE)[:2], [(6, 18), (18, 42)])
        (self.root/"mid").mkdir()
        for lead in range(3, 148, 6):
            (self.root/f"mid/{lead:03}.npz").write_bytes(b"")
        for cycle, first_midnight, medium in ((CYCLE, 15, 60), ("2026122912", 27, 72)):
            self.assertEqual(periods("mp06", cycle), [(lead, lead+6) for lead in range(3, 147, 6)])
            days = [(9, first_midnight), *((first_midnight+24*day, first_midnight+24*day+24) for day in range(4))]
            self.assertEqual(periods("days", cycle)[:5], days)
            self.assertEqual(periods("days", cycle)[-1], (9, first_midnight+96))
            self.assertEqual(periods("mpda", cycle)[0], (medium, medium+12))


if __name__ == "__main__":
    unittest.main()
