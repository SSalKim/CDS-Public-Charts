import io
import json
import re
import unittest
from unittest import mock
from datetime import datetime, timezone

import numpy as np
import zstandard

from public_charts import policy, producer, r2_keys, sources, weathernext_cloud as cloud, weathernext_upper as upper
from public_charts.meteogram.grid import BOX
from public_charts.meteogram.sources import UPPER_KEYS
from public_charts.r2 import R2Client
from public_charts.verify import upper as verify_upper

ROOT = "run/predictions.zarr/"


class FakeSource:
    """Each member's field is a constant plus the member number, so every mean is known."""
    BASE = {"geopotential": 50000., "temperature": 270., "u_component_of_wind": 3., "v_component_of_wind": -4.,
            "specific_humidity": .004}

    def __init__(self):
        self.names = []

    def read(self, name):
        self.names.append(name)
        field, member, lead, level, *_ = re.fullmatch(r"run/predictions.zarr/(\w+)/c/(\d+)/(\d+)/(\d+)/0/0", name).groups()
        scale = {"specific_humidity": 1e-5, "geopotential": 10.}.get(field, .1)
        value = np.full(upper.SHAPE, self.BASE[field] + scale * int(member), dtype="<f4")
        value[:, 0] = np.nan if member == "99" else value[0, 0]
        return zstandard.ZstdCompressor(level=1).compress(value.tobytes())


class UpperMeanTest(unittest.TestCase):
    def test_means_and_objects(self):
        source = FakeSource()
        totals, size, _ = upper.member_sums("project", ROOT, "2026120700", 12, [0, 2], source=source)
        self.assertEqual(len(source.names), 2 * sum(map(len, upper.FIELDS.values())))
        self.assertEqual(upper.wanted("2026120700", 12), upper.wanted("2026120700", 18))     # nothing extra for the verification
        for cycle in ("2026120700", "2026070700"):
            self.assertEqual(upper.top_level(cycle), policy.top_level(cycle))
            self.assertIn(("u_component_of_wind", policy.top_level(cycle)), upper.wanted(cycle, 12))
        self.assertIn(ROOT + "geopotential/c/2/1/12/0/0", source.names)     # +12 h is index 1, 1000 hPa index 12
        self.assertGreater(size, 0)
        self.assertAlmostEqual(totals["temperature_850"].mean() / 2, 270.1, places=4)
        # Not linear: averaged over the members, not computed from the averages.
        members = [upper.theta_e(850, 270 + .1 * m, .004 + 1e-5 * m) for m in (0, 2)]
        self.assertAlmostEqual(float(totals["theta_e_850"][0, 0]) / 2, float(np.mean(members)), places=4)
        self.assertAlmostEqual(float(totals["wind_speed_300"][5, 5]) / 2, (5 + np.hypot(3.2, -3.8)) / 2, places=5)

    def test_a_lead_without_charts_reads_the_guidance_fields_only(self):
        source = FakeSource()
        totals, _, _ = upper.member_sums("project", ROOT, "2026120700", 102, [0, 2], source=source)
        self.assertEqual(set(totals), set(UPPER_KEYS))
        self.assertEqual(len(source.names), 2 * 8)
        self.assertIn(ROOT + "temperature/c/2/16/10/0/0", source.names)
        _, _, latitude, longitude = upper.area(102)
        self.assertEqual(totals["temperature_850"].shape, (len(latitude), len(longitude)))
        self.assertTrue(latitude[0] < BOX["south"] and latitude[-1] > BOX["north"])
        self.assertTrue(longitude[0] < BOX["west"] and longitude[-1] > BOX["east"])
        self.assertAlmostEqual(totals["temperature_850"].mean() / 2, 270.1, places=4)
        self.assertEqual([lead for lead in range(6, 361, 6) if upper.charted(lead)], cloud.chart_leads())

    def test_the_verification_reads_its_fields_only_and_gets_the_same_means(self):
        for cycle in ("2026112000", "2026070700"):
            self.assertEqual({f"{upper.NAMES[name]}_{level}" for name, level in upper.wanted(cycle, 102, verify=True)}, set(verify_upper.source_keys(cycle)))
        source = FakeSource()
        own, _, _ = upper.member_sums("project", ROOT, "2026112000", 12, [0, 2], source=source, verify=True)
        self.assertEqual((set(own), len(source.names)), (set(verify_upper.source_keys("2026112000")), 2 * 8))
        charts, _, _ = upper.member_sums("project", ROOT, "2026112000", 12, [0, 2], source=FakeSource())
        cut = {}
        for kind, verify in (("own", True), ("charts", False)):
            _, _, latitude, longitude = upper.area(12, verify)
            cut[kind] = (latitude, longitude, verify_upper.box_slices(latitude, longitude, verify_upper.BOX))
        for part in (0, 1):
            np.testing.assert_array_equal(cut["own"][part][cut["own"][2][part]], cut["charts"][part][cut["charts"][2][part]])
        for name, value in own.items():
            np.testing.assert_array_equal(value[cut["own"][2]], charts[name][cut["charts"][2]], err_msg=name)

    def test_area_covers_the_map(self):
        rows, columns, latitude, longitude = upper.area()
        south, north, west, east = sources.BOUNDS
        self.assertEqual((latitude[0], latitude[-1], longitude[0], longitude[-1]), (south, north, west, east))
        self.assertEqual((rows.stop - rows.start, columns.stop - columns.start), (len(latitude), len(longitude)))

    def test_fields_cover_the_charts_of_every_month(self):
        for month in range(1, 13):
            cycle = f"2027{month:02}0100"
            self.assertEqual(upper.top_level(cycle), producer.upper_level(cycle))
            wanted = {f"{upper.NAMES[name]}_{level}" for name, level in upper.wanted(cycle, 12)}
            self.assertLessEqual(sources.required_fields(upper_level=upper.top_level(cycle)) - {"pressure_msl"}, wanted)
            self.assertEqual(len(wanted), 29)       # the same cost all year
        self.assertEqual(set(upper.FIELDS["specific_humidity"]), set(sources.PW_LEVELS))

    def test_theta_e_is_metpys(self):
        import metpy.calc as mpcalc
        from metpy.units import units
        temperature, humidity = np.array([250., 285., 300.]), np.array([.0005, .008, .017])
        dewpoint = mpcalc.dewpoint_from_specific_humidity(850 * units.hPa, humidity * units("kg/kg"))
        expected = mpcalc.equivalent_potential_temperature(850 * units.hPa, temperature * units.K, dewpoint).to("K").m
        np.testing.assert_allclose(upper.theta_e(850, temperature, humidity), expected, atol=1e-5)

    def test_pack_round_trip(self):
        latitude, longitude = np.arange(4.), np.arange(5.)
        fields = {"geopotential_500": np.linspace(48000, 58000, 20).reshape(4, 5), "wind_u_500": np.zeros((4, 5)),
                  "temperature_850": np.linspace(300, 230, 20).reshape(4, 5), "wind_v_300": np.linspace(-90, 90, 20).reshape(4, 5),
                  "specific_humidity_300": np.geomspace(1e-6, 5e-4, 20).reshape(4, 5), "theta_e_925": np.full((4, 5), 333.3)}
        back, info = upper.unpack(upper.pack(fields, latitude, longitude, {"lead": 6}))
        self.assertEqual(info, {"lead": 6})
        self.assertEqual(set(back), {*fields, "latitude", "longitude"})
        for name, value in fields.items():
            np.testing.assert_allclose(back[name], value, atol=upper.step_of(name) * .51 + 5e-3 * (name[0] == "g"), err_msg=name)
        np.testing.assert_array_equal(back["wind_u_500"], 0)

    def test_layout_is_checked(self):
        array = {"shape": [64, 60, 13, 721, 1440], "data_type": "float32", "codecs": [{"name": "bytes"}, {"name": "zstd"}],
                 "chunk_grid": {"configuration": {"chunk_shape": [1, 1, 1, 721, 1440]}}}
        meta = {name: dict(array) for name in upper.FIELDS}
        upper.check_layout(meta)
        meta["temperature"]["shape"] = [32, 60, 13, 721, 1440]
        with self.assertRaises(ValueError):
            upper.check_layout(meta)

    def test_errors_hide_the_address(self):
        class Http:
            def get(self, url, **options):
                raise OSError("https://storage/secret-project")
        with self.assertRaises(RuntimeError) as caught:
            upper.Source("secret-project", session=Http(), token="t", sleep=lambda _: None).read("x")
        self.assertNotIn("secret-project", str(caught.exception))


class Answer:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


class FakeCloud:
    """The few Cloud Run answers one execution needs."""

    def __init__(self, failed=0):
        self.calls, self.failed = [], failed

    def request(self, method, url, **options):
        path = url.split("/v2/")[1]
        self.calls.append((method, path, options))
        if method == "GET" and path.endswith("/jobs/weathernext-upper"):
            return Answer({"error": {"message": "Job in project 123456789012 not found", "details": []}}, 404)
        if path.endswith("/jobs"):
            return Answer({"name": "operations/1", "done": True})
        if path.endswith(":run"):
            return Answer({"metadata": {"name": "executions/e1"}})
        if path == "executions/e1/tasks":
            return Answer({"tasks": [{"startTime": "2026-12-22T00:00:00.123456789Z", "completionTime": "2026-12-22T00:01:40Z"}] * 2})
        return Answer({"completionTime": "x", "succeededCount": 2 - self.failed, "failedCount": self.failed})


class CloudRunTest(unittest.TestCase):
    def setUp(self):
        self.stored, self.reasons = {}, {}
        client = R2Client("a" * 32, "key", "secret", "private")
        test = self

        class Storage:
            signed_put = client.signed_put

            def delete(self, key):
                test.reasons.pop(key, None)

            def get(self, key, **options):
                if key.endswith(".txt"):
                    return test.reasons.get(key)
                lead = int(key[-7:-4])
                test.stored[key] = True
                return upper.pack({"wind_u_500": np.ones((2, 2))}, np.arange(2.), np.arange(2.),
                                  {"lead": lead, "seconds": 10, "objects": 1856, "gigabytes": 6.})
        self.storage, self.events = Storage(), []

    def cloud(self, http):
        return cloud.CloudRun(http, "my-project", "robot@my-project.iam", lambda text: text.replace("my-project", "***"),
                              sleep=lambda _: None)

    def test_run_and_cost(self):
        http = FakeCloud()
        total = cloud.run(self.cloud(http), self.storage, "2026120712", "abc123", [240, 252], self.events.append)
        self.assertEqual(sorted(self.stored), ["state/charts/weathernext/2026120712/f240.npz",
                                               "state/charts/weathernext/2026120712/f252.npz"])
        self.assertEqual((total["task_seconds"], total["share_to_240h"]), (200, .5))
        self.assertAlmostEqual(total["cpu"], 200 * cloud.CPUS * .000018, places=4)
        body = next(options["json"] for method, path, options in http.calls if path.endswith(":run"))
        env = {item["name"]: item["value"] for item in body["overrides"]["containerOverrides"][0]["env"]}
        self.assertEqual([lead for lead, _ in json.loads(env["TARGETS"])], [240, 252])
        self.assertEqual(len(json.loads(env["REPORTS"])), 2)
        self.assertNotIn("secret", json.dumps(body))
        self.assertNotIn("X-Amz", json.dumps(self.events))

    def test_the_verification_runs_in_a_prepared_job_under_its_own_keys(self):
        http = FakeCloud()
        cloud.run(self.cloud(http), self.storage, "2026112000", "abc", [12, 24], self.events.append, name="jobs/ready",
                  key=r2_keys.STATE_GUEST_FIELDS, verify=True)
        self.assertEqual(sorted(self.stored), [f"state/verify/upper/weathernext/2026112000/f{lead:03}.npz" for lead in (12, 24)])
        self.assertFalse([path for _, path, _ in http.calls if path.endswith("/jobs")])
        body = next(options["json"] for _, path, options in http.calls if path == "jobs/ready:run")
        self.assertIn({"name": "FIELDS_OF", "value": "verify"}, body["overrides"]["containerOverrides"][0]["env"])

    def test_all_leads_fit_one_variable(self):
        targets = [[lead, self.storage.signed_put(f"state/charts/weathernext/2026120712/f{lead:03}.npz", 3600)]
                   for lead in range(6, 361, 6)]
        self.assertLess(len(json.dumps(targets)), 32000)        # Cloud Run's limit for a variable

    def test_failure_stops_and_tells_why(self):
        http, test = FakeCloud(failed=1), self
        start = http.request

        def request(method, url, **options):
            if url.endswith(":run"):
                test.reasons["state/charts/weathernext/2026120712/error01.txt"] = b"BrokenProcessPool in my-project"
            return start(method, url, **options)
        http.request = request
        with self.assertRaises(SystemExit):
            cloud.run(self.cloud(http), self.storage, "2026120712", "abc", [240, 252], self.events.append)
        reason = next(event for event in self.events if event["event"] == "upper_task_reason")
        self.assertEqual((reason["task"], reason["error"]), (1, "BrokenProcessPool in ***"))
        self.assertEqual(self.reasons, {})

    def test_a_task_reports_its_error(self):
        env = {"REPORTS": json.dumps(["https://a", "https://b"]), "CLOUD_RUN_TASK_INDEX": "1"}
        with mock.patch("requests.put") as put:
            upper.report(RuntimeError("reading failed: 503"), env)
            upper.report(OSError("https://host/?token=1"), env)
        self.assertEqual([call.args[0] for call in put.call_args_list], ["https://b"] * 2)
        self.assertEqual([call.kwargs["data"] for call in put.call_args_list], [b"RuntimeError: reading failed: 503", b"OSError"])

    def test_project_number_is_hidden(self):
        _, _, error = self.cloud(FakeCloud()).ask("GET", "projects/my-project/locations/us-east1/jobs/weathernext-upper")
        self.assertEqual(error, "Job in project *** not found")

    def test_leads_are_those_of_the_six_hourly_models(self):
        self.assertEqual(cloud.chart_leads(), [hour for hour in sources.forecast_hours("aifs") if hour])

    def test_signed_address(self):
        # Checked against botocore's signer for the same request (12-23).
        url = R2Client("a" * 32, "AKID", "SECRET", "private").signed_put(
            "state/charts/weathernext/2026120712/f006.npz", 3600, now=datetime(2026, 12, 23, tzinfo=timezone.utc))
        self.assertTrue(url.endswith("X-Amz-Signature=83a7fab25fcf7a34addf020dcc4234092b76f5d2ac1708af9eb2025b06b00e76"), url)


if __name__ == "__main__":
    unittest.main()
