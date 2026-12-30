import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from public_charts.meteogram import collector
from public_charts.verify import job, obs, sonde_check, upper
from tests.test_public_charts_verify_backfill import flat_pack, sonde_days

UTC = timezone.utc


class FaultTest(unittest.TestCase):
    PACKS = [(flat_pack(model, "2026120100"), 24) for model in upper.MODELS]

    def ascent(self, **changes):
        """The packs' own values, with ``changes`` {"850_t": difference}."""
        read = lambda name: self.PACKS[0][0].at(name, 24, 37.0, 127.3)
        level = lambda **values: {"lat": 37.0, "lon": 127.3, **values}
        levels = {"850": level(t=read("t850"), td=-20.0, z=1500.0, u=read("u850"), v=read("v850")),
                  "700": level(t=read("t700"), td=-20.0, z=3000.0, u=99.0, v=99.0),
                  "500": level(t=-20.0, td=-30.0, z=read("z500")),
                  "300": level(t=-45.0, u=read("u_top"), v=read("v_top")), "200": level(t=-50.0, u=99.0, v=99.0)}
        for name, value in changes.items():
            pressure, field = name.lstrip("_").split("_")
            levels[pressure][field] += value
        return levels

    def test_usual_differences_pass(self):
        for changes in ({}, {"_850_t": 5.5, "_700_t": -5.5, "_500_z": 39.0}, {"_850_u": 14.0}, {"_300_v": -24.0}, {"_700_td": -40.0}):
            with self.subTest(changes=changes):
                self.assertEqual(sonde_check.faults(self.ascent(**changes), self.PACKS, 300), [])

    def test_a_wrong_temperature_or_height_takes_the_whole_mass_field_but_not_the_wind(self):
        for changes in ({"_850_t": 8.7}, {"_700_t": -6.5}, {"_500_z": 60.0}):
            with self.subTest(changes=changes):
                levels = self.ascent(**changes)
                found = sonde_check.faults(levels, self.PACKS, 300)
                self.assertEqual(found, ["mass"])
                clean = sonde_check.cleaned(levels, found)
                self.assertFalse({"t", "td", "z"} & {name for level in clean.values() for name in level})
                self.assertEqual(clean["850"]["u"], levels["850"]["u"])

    def test_a_wrong_wind_is_taken_at_its_level_only(self):
        levels = self.ascent(_850_u=12.0, _850_v=12.0)
        self.assertEqual(sonde_check.faults(levels, self.PACKS, 300), ["850"])
        clean = sonde_check.cleaned(levels, ["850"])
        self.assertNotIn("u", clean["850"])
        self.assertIn("t", clean["850"])
        self.assertIn("u", clean["300"])

    def test_too_few_forecasts_judge_nothing(self):
        self.assertEqual(sonde_check.faults(self.ascent(_850_t=30.0), self.PACKS[:4], 300), [])


class JobTest(unittest.TestCase):
    def test_only_regular_stations_and_the_verdict_of_a_complete_day_is_kept(self):
        day = sonde_days("20261202", 1)["20261202"]
        for rows in day["hours"].values():
            rows["138"] = {level: dict(values) for level, values in rows["102"].items()}
            rows["191"] = rows["3"] = rows["102"]
        packs, asked = {}, []
        base = flat_pack("gfs", "2026120100").at("t850", 24, 37.0, 127.3)
        height = flat_pack("gfs", "2026120100").at("z500", 24, 37.0, 127.3)
        for hour, rows in day["hours"].items():
            for stn, levels in rows.items():
                levels["850"]["t"], levels["500"]["z"] = base, height
                levels["700"]["t"] = flat_pack("gfs", "2026120100").at("t700", 24, 37.0, 127.3)
        day["hours"]["12"]["138"]["850"]["t"] = base + 12.0

        def past(model, cycle):
            asked.append((model, cycle))
            return flat_pack(model, cycle)
        with tempfile.TemporaryDirectory() as folder:
            verifier = job.Verifier(collector.LocalStorage(Path(folder)), now=datetime(2026, 12, 26, tzinfo=UTC), emit=lambda event: None)
            index = {"obs": {}, "upper": {}}
            verifier.add_sondes(index, {"20261202": day})
            found = verifier.sondes(index, ["20261201", "20261202"], past)
            self.assertEqual({stn for _, stn in found}, {102, 138})
            self.assertNotIn("t", found[datetime(2026, 12, 2, 12, tzinfo=UTC), 138]["850"])
            self.assertIn("t", found[datetime(2026, 12, 2, 0, tzinfo=UTC), 138]["850"])
            self.assertEqual(index["obs"]["sonde"]["20261202"]["faults"], {"12/138": ["mass"]})
            self.assertEqual({cycle for _, cycle in asked}, {"2026120100", "2026120112", "2026120200"})
            count = len(asked)
            self.assertEqual(verifier.sondes(index, ["20261202"], past), found)
            self.assertEqual(len(asked), count)

    def test_without_forecasts_nothing_is_dropped_and_no_verdict_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            verifier = job.Verifier(collector.LocalStorage(Path(folder)), now=datetime(2026, 12, 26, tzinfo=UTC), emit=lambda event: None)
            index = {"obs": {}, "upper": {}}
            verifier.add_sondes(index, sonde_days("20261202", 1))
            self.assertEqual(len(verifier.sondes(index, ["20261202"])), 2)
            self.assertNotIn("check", index["obs"]["sonde"]["20261202"])
            verifier.sondes(index, ["20261202"], lambda *_: self.fail("asked twice in a run"))

    def test_the_soundings_the_guidance_handed_over_are_taken_until_an_hour_is_late(self):
        day = {**sonde_days("20261202", 1)["20261202"], "from": "guidance"}
        del day["hours"]["12"]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(obs, "sonde_day", return_value="asked") as asked:
            storage = collector.LocalStorage(Path(folder))
            job.put_gz(storage, job.day_key("sonde", "20261202"), day)
            for hour, expected in ((13, day), (15, "asked")):
                verifier = job.Verifier(storage, now=datetime(2026, 12, 2, hour, 14, tzinfo=UTC), emit=lambda event: None)
                self.assertEqual(verifier.sonde_day(None, "k", "20261202"), expected)
            self.assertEqual(asked.call_count, 1)


if __name__ == "__main__":
    unittest.main()
