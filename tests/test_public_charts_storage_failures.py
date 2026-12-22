"""R2 refuses one model, one image or everything: who goes on, and who tries again when."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from public_charts import policy, r2, r2_refusals
from public_charts.parallel import execute_leads
from public_charts.storage_failures import StorageFailures
from public_charts_drive import ChartDriveError
from public_charts_run import run
from test_public_charts_parallel import FakeStore, sample_renderer

NOW = datetime(2026, 12, 22, 15, 10, tzinfo=timezone.utc)
HOURS = (0, 3, 6, 9, 12, 15)
# A cycle that is still kept, so the rows of one run are there in the next.
RECENT = datetime.now(timezone.utc) - timedelta(hours=8)
CYCLE = f"{RECENT:%Y%m%d}{RECENT.hour // 6 * 6:02}"


def two_products(model, cycle, hour):
    """What sample_renderer draws."""
    return {policy.key(model, cycle, hour, product, "hkor") for product in ("surfce", "acptot")}


class DetachedStore(FakeStore):
    detached = True

    def upload_image(self, path, key):
        raise ChartDriveError("Google Drive is detached; this operation requires R2.")


class Client:
    """``refuse(key)`` returns the error of a chart key, or None."""

    def __init__(self, refuse=lambda key: None):
        self.objects, self.refuse, self.tried, self.writes, self.reads = {}, refuse, [], 0, 0

    def put(self, key, body, **kwargs):
        if key.startswith("charts/"):
            self.tried.append(key)
            if error := self.refuse(key):
                r2_refusals.note(key, error)   # as R2Client.put does
                raise error
        self.objects[key] = body

    def get(self, key):
        return self.objects.get(key)


def rule(part):
    return lambda key: r2.R2Error("Unexpected R2 object key") if part in key else None


class StorageRunTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.store, self.runs = Path(folder.name), DetachedStore(), 0
        (self.root / "runner").mkdir()

    def produce(self, client, code="a", hours=HOURS):
        self.runs += 1
        args = argparse.Namespace(models=["gfs", "icon"], cycle=CYCLE, hours=list(hours), start_cycle=None, dry_run=False,
                                  workdir=self.root / f"work{self.runs}", local=False, max_leads=len(hours), force=False,
                                  workers=1, cache_root=None, max_bytes=1_000_000, manifest=self.root / "manifest.json",
                                  publish_incremental=True, fail_fast=False)
        r2_refusals.path({"RUNNER_TEMP": str(self.root / "runner")}).unlink(missing_ok=True)
        self.drawn = set()

        def execute(queue, work, workers, consume, **kwargs):
            def consumed(target, staged):
                self.drawn.add((target["model"], target["hour"]))
                return consume(target, staged)
            return execute_leads(queue, work, workers, consumed, **kwargs, renderer=sample_renderer)
        publisher = r2.R2Publisher(client, emit=lambda item: None)
        with patch("public_charts_run.execute_leads", side_effect=execute), patch("public_charts_run.verify_public_url"), \
                patch("public_charts_run.publish_manifest"), patch.object(policy, "KMA_GATED_MODELS", frozenset()), \
                patch.dict(policy.MODEL_START_CYCLE, {"icon": "2026010100"}), \
                patch.object(policy, "expected_keys", two_products), \
                patch("public_charts.r2.publisher_from_env", return_value=("required", publisher)), \
                patch("public_charts.r2.client_from_env", return_value=client), \
                patch("public_charts.release_status.ReleaseStatus.start", lambda self: self), \
                patch.dict(os.environ, {"PUBLIC_CHARTS_R2_IMAGES": "only", "GITHUB_SHA": code,
                                        "RUNNER_TEMP": str(self.root / "runner")}):
            status = run(args, self.store)
            self.refused = r2_refusals.summary()
        listed = json.loads(client.objects[r2.INDEX_KEY])["runs"] if r2.INDEX_KEY in client.objects else {}
        return status, {name: item["count"] for name, item in listed.items()}

    def test_a_refused_model_rests_and_the_others_go_on(self):
        client = Client(rule("charts/icon/"))
        status, listed = self.produce(client)
        self.assertEqual(status, 1, "The run still ends as failed")
        self.assertEqual(listed, {f"gfs/{CYCLE}": 2 * len(HOURS)}, "No picture that was not stored is listed")
        self.assertEqual(self.refused[0]["family"], "charts/icon", "The stall alert names the model")
        refused = [key for key in client.tried if "charts/icon/" in key]
        self.assertLessEqual(len(refused), 3)
        self.assertIn("icon", self.store.data["state.json"]["storage_failures"])

        # The next run leaves the model alone, ends well, and keeps the alert open.
        client.tried.clear()
        status, listed = self.produce(client)
        self.assertEqual((status, client.tried, self.drawn), (0, [], set()))
        self.assertEqual(self.refused[0]["family"], "charts/icon")

        # New code is tried at once and everything is there.
        client.refuse = lambda key: None
        status, listed = self.produce(client, code="b")
        self.assertEqual((status, listed), (0, {f"{model}/{CYCLE}": 2 * len(HOURS) for model in ("gfs", "icon")}))
        self.assertEqual(self.refused, [])
        self.assertNotIn("storage_failures", self.store.data["state.json"])

    def test_one_refused_image_leaves_only_its_lead_out(self):
        client = Client(rule("icon_hkor_surfce_s006_"))
        status, listed = self.produce(client)
        self.assertEqual((status, listed), (1, {f"gfs/{CYCLE}": 12, f"icon/{CYCLE}": 10}))
        self.assertEqual(list(self.store.data["state.json"]["storage_failures"]), [f"icon/{CYCLE}/006"])
        client.tried.clear()
        self.assertEqual(self.produce(client)[0], 0)
        self.assertEqual(client.tried, [], "It waits before the next try")

    def test_a_passing_fault_costs_one_image_and_the_next_run_makes_it(self):
        lost = []

        def refuse(key):
            if "_s003_" in key and "gfs" in key and not lost:
                lost.append(key)
                return r2.R2Error("R2 request failed", operation="put", http_status=503)
        client = Client(refuse)
        status, listed = self.produce(client)
        self.assertEqual((status, listed[f"gfs/{CYCLE}"], listed[f"icon/{CYCLE}"]), (1, 10, 12))
        status, listed = self.produce(client)
        self.assertEqual((status, listed[f"gfs/{CYCLE}"], self.drawn), (0, 12, {("gfs", 3)}))

    def test_wrong_credentials_and_an_outage_stop_the_run_at_once(self):
        for http_status, most in ((403, 1), (503, 5)):
            with self.subTest(http_status):
                client = Client(lambda key: r2.R2Error("R2 request failed", operation="put", http_status=http_status))
                with self.assertRaises(r2.ImageNotStored):
                    self.produce(client)
                self.assertLessEqual(len(client.tried), most)


class RefusalBeforeTheRequestTests(unittest.TestCase):
    def test_a_name_outside_the_rules_names_its_model_in_the_alert(self):
        """12-23: "Invalid chart image identity" was raised before any request, so no alert knew of it."""
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"RUNNER_TEMP": directory}):
            path = Path(directory) / "x.webp"
            path.write_bytes(b"RIFF....WEBPdata")
            mirror = r2.ImageMirror(Client, emit=lambda item: None)
            with patch.object(r2, "image_name", side_effect=ValueError("Invalid chart image identity")), \
                    self.assertRaises(r2.ImageNotStored) as caught:
                mirror.mirror(path, policy.key("gfs", CYCLE, 6, "acptot", "hkor"), "a" * 64, only=True)
            self.assertEqual(caught.exception.reason, "rule")
            self.assertEqual([(item["family"], item["reason"]) for item in r2_refusals.summary()], [("charts/gfs", "rule")])


class RestTests(unittest.TestCase):
    def test_the_wait_grows_to_an_hour_and_ends_with_success(self):
        now, saved, waits = NOW, {}, []
        for _ in range(6):
            failures = StorageFailures(saved, code="a", now=lambda: now)
            self.assertEqual([failures.failed("gfs", CYCLE, hour, "rule") for hour in (0, 3, 6, 9)],
                             ["image", "image", "model", "image"])
            waits.append(round(failures.waiting()["gfs"] / 60))
            saved = json.loads(json.dumps(failures.saved))
            now += timedelta(seconds=failures.waiting()["gfs"])
        self.assertEqual(waits, [10, 20, 40, 60, 60, 60])
        failures = StorageFailures(saved, code="a", now=lambda: now)
        self.assertEqual(failures.waiting(), {})
        for hour in (0, 3, 6, 9):
            failures.stored("gfs", CYCLE, hour)
        self.assertEqual(failures.saved, {})

    def test_new_code_or_a_damaged_record_starts_fresh(self):
        until = (NOW + timedelta(minutes=5)).isoformat()
        item = {"code": "a", "until": until, "count": 1, "reason": "rule"}
        self.assertEqual(StorageFailures({"gfs": item}, code="b", now=lambda: NOW).saved, {})
        self.assertEqual(StorageFailures({"gfs": {"code": "a"}, "icon": 3}, code="a", now=lambda: NOW).saved, {})
        self.assertEqual(round(StorageFailures({"gfs": item}, code="a", now=lambda: NOW).waiting()["gfs"]), 300)

    def test_an_image_stored_in_between_is_no_outage(self):
        failures = StorageFailures(code="a", now=lambda: NOW)
        for _ in range(4):
            self.assertEqual([failures.failed("gfs", CYCLE, 0, "http 503") for _ in range(4)], ["image"] * 4)
            failures.stored("icon", CYCLE, 0)
        self.assertEqual(failures.saved, {}, "Passing faults are tried again in the next run")


if __name__ == "__main__":
    unittest.main()
