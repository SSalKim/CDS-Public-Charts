from datetime import datetime, timezone
import json
import unittest
from urllib.parse import unquote

from public_charts import gcs
from public_charts.meteogram import weathernext_probe as wn

NOW = datetime(2026, 12, 23, tzinfo=timezone.utc)
INFO = {"project_id": "secret-project", "client_email": "bot@secret-project.iam.gserviceaccount.com"}


class Response:
    def __init__(self, status, body):
        self.status_code, self.content = status, body
        self.text = body.decode()

    def json(self):
        return json.loads(self.content)


class Google:
    """Two buckets with a past and a current run; only metadata, and no chunk objects."""

    def __init__(self, deny=()):
        self.deny, self.calls = deny, []
        self.known = "secret-project"
        array = {"node_type": "array", "shape": [361, 1801, 3600], "data_type": "float32",
                 "chunk_grid": {"configuration": {"chunk_shape": [24, 1801, 3600]}},
                 "codecs": [{"name": "sharding_indexed", "configuration": {"chunk_shape": [1, 100, 100],
                                                                           "codecs": [{"name": "zstd"}]}}]}
        self.root = json.dumps({"consolidated_metadata": {"metadata": {"temperature_2m_mean": array}}}).encode()

    def get(self, url, params, timeout=None):
        bucket, path = url[len(gcs.API):].split("/o", 1)
        self.calls.append((bucket, unquote(path), params))
        if bucket in self.deny:
            return Response(403, json.dumps({"error": {"message": INFO["client_email"] + " has no access"}}).encode())
        if params.get("userProject", self.known) != self.known:
            return Response(400, b'{"error": {"message": "User project specified in the request is invalid."}}')
        if path:
            return Response(200, self.root if params.get("alt") else json.dumps({"size": len(self.root)}).encode())
        prefix = params["prefix"]
        if prefix.endswith("2026_to_present/"):
            runs = [prefix + f"{run}_00_preds/" for run in ("20261130_00hr", "20261222_12hr", "20261222_13hr")]
            return Response(200, json.dumps({"prefixes": runs}).encode())
        if "/c/" in prefix:
            return Response(200, json.dumps({"items": [{"name": prefix, "size": "0", "updated": "t"},
                                                       {"name": prefix + "0/0/0", "size": "9", "updated": "t"}]}).encode())
        items = [{"name": prefix + "zarr.json", "size": "1", "updated": "t"}] if prefix.endswith(".zarr/") else []
        return Response(200, json.dumps({"items": items}).encode())


class WeatherNextProbe(unittest.TestCase):
    def run_probe(self, google, project="secret-project"):
        events = []
        count = wn.probe(json.dumps(INFO), project, events.append, now=NOW, session_for=lambda info: google)
        return count, events

    def test_only_the_paid_bucket_is_billed_and_values_come_from_a_past_run(self):
        google = Google()
        count, events = self.run_probe(google)
        self.assertEqual(count, 2)
        billed = {bucket: params.get("userProject") for bucket, _, params in google.calls}
        self.assertEqual(billed, {"weathernext3_statistics_spatial": None, "weathernext3_spatial": "secret-project"})
        chunks = [params["prefix"] for _, _, params in google.calls if "/c/" in params.get("prefix", "")]
        self.assertTrue(chunks)
        read = [path for _, path, params in google.calls if params.get("alt") and "/c/" in path]
        self.assertTrue(read)
        self.assertTrue(all("20261130_00hr" in path for path in read))
        array = next(event for event in events if event["event"] == "weathernext_array")
        self.assertEqual((array["inner"], array["codecs"]), ([1, 100, 100], ["sharding_indexed", "zstd"]))

    def test_a_refusal_is_reported_without_the_account_or_project(self):
        count, events = self.run_probe(Google(deny=("weathernext3_spatial",)))
        self.assertEqual(count, 1)
        self.assertIn("HTTP 403", events[-1]["error"])
        self.assertNotIn("secret-project", json.dumps(events))

    def test_a_project_name_in_place_of_the_id_falls_back_to_the_key_project(self):
        count, events = self.run_probe(Google(), project="My Project")
        self.assertEqual(count, 2)
        note = next(event for event in events if event["event"] == "weathernext_project")
        self.assertEqual((note["secret_is_key_project"], note["looks_like_id"]), (False, False))

    def test_paid_bucket_is_not_asked_without_a_project(self):
        google = Google()
        self.assertEqual(self.run_probe(google, project="")[0], 1)
        self.assertEqual({bucket for bucket, *_ in google.calls}, {"weathernext3_statistics_spatial"})


if __name__ == "__main__":
    unittest.main()
