import json
import unittest
from unittest import mock

import numpy as np

from public_charts.verify import backfill, om_archive, scores


class FakeArchive:
    """Files of one run whose values are ``value(name, latitude, longitude, lead)``; a session answers for meta.json."""
    STEPS = {"icon": [*range(79), *range(81, 181, 3)], "aigfs": list(range(6, 385, 6))}

    def __init__(self, model, cycle, value, cells=None):
        self.model, self.cycle, self.value, self.cells, self.leads, self.read = model, cycle, value, cells, self.STEPS[model], []

    def get(self, url, headers=None, timeout=None):
        start = scores.parse_cycle(self.cycle)
        times = [(start + om_archive.timedelta(hours=lead)).strftime("%Y-%m-%dT%H:%MZ") for lead in self.leads]
        body = {"reference_time": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "valid_times": times}
        return mock.Mock(status_code=200, content=json.dumps(body).encode())

    def read_box(self, session, path, box, sleep=None):
        name = path.rsplit("/", 1)[1][:-3]
        self.read.append(name)
        leads = self.leads[1:] if name == "precipitation" and self.model == "aigfs" else self.leads
        if self.model == "icon":
            lat, lon = (axis[box[1]][None, :] for axis in self.cells)
            shape = (1, self.cells[0].size, len(leads))
        else:
            lat, lon = np.meshgrid(np.arange(721)[box[0]] / 4 - 90, np.arange(1440)[box[1]] / 4 - 180, indexing="ij")
            shape = (721, 1440, len(leads))
        return shape, np.stack([np.broadcast_to(self.value(name, lat, lon, lead), lat.shape) for lead in leads], axis=-1).astype(float)

    def patch(self):
        return mock.patch.object(om_archive, "read_box", self.read_box)


class FileTest(unittest.TestCase):
    def test_a_file_is_read_in_blocks_and_each_once(self):
        body = bytes(np.random.default_rng(1).integers(0, 256, 5 * om_archive.BLOCK // 2, dtype=np.uint8))
        asked = []

        def get(url, headers, timeout):
            first, last = (int(part) for part in headers["Range"][6:].split("-"))
            asked.append((first, last))
            return mock.Mock(status_code=206, content=body[first:last + 1], headers={"Content-Range": f"bytes {first}-{last}/{len(body)}"})
        remote = om_archive.RemoteFile(mock.Mock(get=get))
        self.assertEqual(remote.size("x"), len(body))
        for first, last in ((len(body) - 24, len(body)), (10, 60), (om_archive.BLOCK - 5, om_archive.BLOCK + 5), (0, len(body))):
            self.assertEqual(remote.cat_file("x", first, last), body[first:last])
        self.assertEqual(len(asked), 3)
        self.assertEqual(max(last for _, last in asked), len(body) - 1)

    def test_a_refusal_is_asked_again_and_a_missing_run_is_not(self):
        for status, calls in ((503, om_archive.ATTEMPTS), (404, 1)):
            session = mock.Mock()
            session.get.return_value = mock.Mock(status_code=status)
            with self.assertRaisesRegex(om_archive.ArchiveError, str(status)):
                om_archive.download(session, om_archive.BASE + "x", sleep=lambda _: None)
            self.assertEqual(session.get.call_count, calls)


class HumidityTest(unittest.TestCase):
    def test_the_archive_s_humidity_is_read_over_ice_when_it_is_cold(self):
        found = om_archive.over_water(np.array([60.0, 60.0, 60.0, 100.0]), np.array([20.0, 0.0, -30.0, -11.5]))
        self.assertAlmostEqual(found[0], 60, 0)
        self.assertAlmostEqual(found[1], 60, 0)
        self.assertAlmostEqual(found[2] / 60, 0.3801 / 0.5088, 2)   # WMO tables, ice over water at -30 degC
        self.assertTrue(89 < found[3] < 100)   # the mixture

    def test_only_aigfs_humidity_is_changed(self):
        names = ["temperature_925hPa", "relative_humidity_925hPa", "relative_humidity_2m"]
        for model, cells, changed in (("aigfs", None, True), ("icon", FetchTest.CELLS, False)):
            archive = FakeArchive(model, FetchTest.CYCLE, lambda name, lat, lon, lead: -25.0 if name.startswith("t") else 50.0, cells)
            with archive.patch():
                found = om_archive.fetch(archive, model, FetchTest.CYCLE, [(37.5, 127.0)], names if model == "icon" else names[:2], cells=cells)
            self.assertEqual(found[37.5, 127.0]["relative_humidity_925hPa"][0] < 45, changed)


class FetchTest(unittest.TestCase):
    CYCLE = "2026120100"
    CELLS = np.array([10.0, 37.5, 37.55, 37.4, 37.5, 38.5]), np.array([0.0, 127.0, 127.1, 127.0, 126.8, 129.0])

    def test_icon_gives_the_cell_nearest_to_each_place(self):
        archive = FakeArchive("icon", self.CYCLE, lambda name, lat, lon, lead: lat + lead / 1000, self.CELLS)
        with archive.patch():
            found = om_archive.fetch(archive, "icon", self.CYCLE, [(37.54, 127.09), (37.5, 127.0)], ["temperature_2m"], cells=self.CELLS)
        first = found[37.54, 127.09]
        self.assertAlmostEqual(first["temperature_2m"][0], 37.55)
        self.assertEqual((first["time"][-1] - first["time"][0]) // 3600, 180)
        self.assertAlmostEqual(found[37.5, 127.0]["temperature_2m"][-1], 37.68)

    def test_aigfs_gives_the_grid_point_and_its_rain_starts_at_the_second_step(self):
        archive = FakeArchive("aigfs", self.CYCLE, lambda name, lat, lon, lead: lat * 1000 + lon + lead / 1000)
        with archive.patch():
            found = om_archive.fetch(archive, "aigfs", self.CYCLE, [(37.25, 127.5), (36.0, 126.0)], ["temperature_2m", "precipitation"])
            with self.assertRaisesRegex(om_archive.ArchiveError, "grid"):
                om_archive.fetch(archive, "aigfs", self.CYCLE, [(37.3, 127.5)], ["temperature_2m"])
        own = found[37.25, 127.5]
        self.assertAlmostEqual(own["temperature_2m"][0], 37377.506)
        self.assertTrue(np.isnan(own["precipitation"][0]))
        self.assertAlmostEqual(own["precipitation"][1], 37377.512)

    def test_another_run_under_the_name_is_refused(self):
        archive = FakeArchive("aigfs", "2026120112", None)
        with self.assertRaisesRegex(om_archive.ArchiveError, "run"):
            om_archive.fetch(archive, "aigfs", self.CYCLE, [(37.25, 127.5)], ["temperature_2m"])

    def test_icon_is_averaged_over_the_four_cells_of_our_own_field(self):
        mix = om_archive.icon_mix(self.CELLS, [(37.5, 127.0)])[37.5, 127.0]
        self.assertEqual({place for place, _ in mix}, {(37.5, 127.0), (37.55, 127.1), (37.4, 127.0), (37.5, 126.8)})
        self.assertAlmostEqual(sum(weight for _, weight in mix), 1.0)
        self.assertGreater(dict(mix)[37.5, 127.0], 0.999)   # a cell on the point itself


if __name__ == "__main__":
    unittest.main()
