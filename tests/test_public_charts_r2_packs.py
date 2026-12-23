"""Several chart images stored as one R2 object (12-23): fewer billed writes, the same pictures."""
import hashlib
from pathlib import Path
import tempfile
import unittest

from public_charts import policy, r2, r2_keys
from public_charts.uploads import (PACK_BYTES, PACK_IMAGES, PACK_LEAD_SECONDS, PackedUploads, UploadBudgetExceeded,
                                   UploadPool)
from test_public_charts_parallel import CYCLE
from test_public_charts_r2_only import Client, DriveStore, produce

INTERVAL = 20


def packed_bytes(objects, place):
    day, digest, span = place.split("/")
    offset, length = map(int, span.split("-"))
    return objects[r2_keys.CHART_PACK(day, digest)][offset:offset + length]


class R2:
    """The bucket; ``refuse(key)`` names the error of a write that R2 does not take."""

    def __init__(self, refuse=lambda key: None):
        self.objects, self.refuse = {}, refuse

    def put(self, key, body, *, cache_control, content_type, **options):
        if self.refuse(key):
            raise r2.R2Error("R2 request failed", operation="put", http_status=self.refuse(key))
        self.objects[r2_keys.check(key, "put")] = body

    @property
    def packs(self):
        return [key for key in self.objects if key.startswith("charts/pack/")]


class DetachedStore:
    detached = True

    def new_upload_worker(self):
        return self


class PackedUploadsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.now, self.published, self.recorded, self.events = 1000.0, 990.0, {}, []
        self.reserved = 0

    def stream(self, bucket, *, singles=False, workers=1, budget=10 ** 9, skip=None):
        def reserve(item):
            if self.reserved + item["size"] > budget:
                raise UploadBudgetExceeded(item["size"])
            self.reserved += item["size"]

        def release(item):
            self.reserved -= item["size"]
        self.mirror = r2.ImageMirror(lambda: bucket, emit=self.events.append)
        self.pool = UploadPool(DetachedStore(), workers, mirror=self.mirror, r2_only=True)
        self.addCleanup(self.pool.close)
        stream = PackedUploads(self.pool, reserve, release, lambda item, info: self.recorded.__setitem__(item["key"], info),
                               skip, interval=INTERVAL, published_at=lambda: self.published, singles=singles,
                               clock=lambda: self.now)
        self.addCleanup(stream.close)
        return stream

    def images(self, hours, size=None):
        items = []
        for hour in hours:
            path = self.folder / f"{hour}.webp"
            path.write_bytes(b"RIFF....WEBP" + f"lead {hour}".encode() + b"x" * (hour + 1))
            items.append({"key": policy.key("gfs", CYCLE, hour, "acptot", "hkor"), "path": path,
                          "size": size or path.stat().st_size})
        return items

    def assert_readable(self, bucket, items):
        for item in items:
            info = self.recorded[item["key"]]
            image = item["path"].read_bytes()
            self.assertEqual(packed_bytes(bucket.objects, info["pack"]), image)
            self.assertEqual((info["size"], info["sha256"]), (len(image), hashlib.sha256(image).hexdigest()))

    def test_the_images_of_one_interval_leave_together_shortly_before_the_list_is_written(self):
        bucket = R2()
        stream = self.stream(bucket)
        items = self.images((0, 3, 6))
        for item in items:
            stream.enqueue([item])
            stream.poll()
        self.assertEqual((bucket.objects, self.recorded), ({}, {}), "Nobody can see them before the next list anyway")
        self.now = self.published + INTERVAL - PACK_LEAD_SECONDS
        stream.poll()
        self.assertEqual((len(bucket.objects), len(bucket.packs)), (1, 1), "One billed write for three images")
        self.assert_readable(bucket, items)
        info = self.recorded[items[1]["key"]]
        self.assertNotIn("r2", info, "There is no object of the image's own name")
        self.assertEqual(info["url"], r2.PUBLIC_BASE + bucket.packs[0])
        self.assertRegex(info["file_id"], rf"^r2_gfs_hkor_acptot_s003_{CYCLE}_[a-f0-9]{{16}}$")
        self.assertEqual((self.reserved, bool(stream)), (0, False))
        # Images that come after this wait for the next publication, not for one small pack each.
        late = self.images((9, 12))
        for item in late:
            stream.enqueue([item])
            stream.poll()
        self.assertEqual(len(bucket.packs), 1)
        self.published = self.now + PACK_LEAD_SECONDS
        self.now = self.published + INTERVAL - PACK_LEAD_SECONDS
        stream.poll()
        self.assertEqual(len(bucket.packs), 2)
        self.assert_readable(bucket, late)

    def test_the_first_image_after_a_quiet_time_leaves_at_once(self):
        bucket = R2()
        stream = self.stream(bucket)
        self.published = self.now - 600
        items = self.images((0,))
        stream.enqueue(items)
        stream.poll()
        self.assert_readable(bucket, items)
        # Nothing was published after it: the next images still leave within an interval.
        more = self.images((3,))
        stream.enqueue(more)
        stream.poll()
        self.assertEqual(len(bucket.packs), 1)
        self.now += INTERVAL
        stream.poll()
        self.assert_readable(bucket, more)

    def test_a_full_pack_does_not_wait(self):
        bucket = R2()
        stream = self.stream(bucket)
        hours = policy.hours("gfs", CYCLE)[:PACK_IMAGES + 2]
        items = self.images(hours)
        stream.enqueue(items)
        stream.poll()
        self.assertEqual((len(bucket.packs), len(self.recorded), len(stream.waiting)), (1, PACK_IMAGES, 2))
        self.assertEqual(stream.backlog, 0, "Images that wait for their pack do not hold the renderers back")
        stream.finish()
        stream.poll()
        self.assertEqual(len(bucket.packs), 2)
        self.assert_readable(bucket, items)

    def test_a_pack_keeps_within_the_largest_object(self):
        bucket = R2()
        stream = self.stream(bucket)
        stream.enqueue(self.images((0, 3, 6), size=PACK_BYTES // 2))
        stream.poll()
        self.assertEqual((len(bucket.packs), len(self.recorded), len(stream.waiting)), (1, 2, 1))

    def test_pack_threads_record_on_the_coordinator(self):
        bucket = R2()
        stream = self.stream(bucket, workers=3)
        items = self.images((0, 3, 6, 9))
        stream.enqueue(items)
        stream.drain()
        self.assertEqual(len(bucket.objects), 1)
        self.assert_readable(bucket, items)
        self.assertEqual((self.mirror.packs, self.mirror.packed, self.mirror.pack_failures), (1, 4, 0))
        self.assertEqual([event["event"] for event in self.events], ["r2_pack_stored"])

    def test_images_of_a_refused_pack_are_stored_one_by_one_and_two_refusals_end_packing(self):
        bucket = R2(lambda key: 503 if key.startswith("charts/pack/") else None)
        stream = self.stream(bucket, workers=3)
        items = self.images((0, 3, 6))
        stream.finish()
        stream.enqueue(items)
        stream.drain()
        self.assertEqual({info["r2"] for info in self.recorded.values()},
                         {key.rsplit("/", 1)[1] for key in bucket.objects})
        self.assertFalse([info for info in self.recorded.values() if "pack" in info])
        for hour in (9, 12, 15):
            stream.enqueue(self.images((hour,)))
            stream.drain()
        self.assertEqual((len(self.recorded), self.mirror.pack_failures), (6, 2))
        self.assertEqual(self.reserved, 0)

    def test_dual_keeps_the_single_object_and_names_both(self):
        bucket = R2()
        stream = self.stream(bucket, singles=True, workers=3)
        items = self.images((0, 3, 6))
        stream.enqueue(items)
        stream.drain()
        self.assertEqual((len(bucket.objects), len(bucket.packs)), (4, 1))
        self.assert_readable(bucket, items)
        for info in self.recorded.values():
            self.assertEqual(info["url"], r2.public_url("gfs", CYCLE, info["r2"]))
            self.assertIn(r2.image_key("gfs", CYCLE, info["r2"]), bucket.objects)

    def test_dual_goes_on_with_the_single_object_when_the_pack_is_refused(self):
        bucket = R2(lambda key: 403 if key.startswith("charts/pack/") else None)
        stream = self.stream(bucket, singles=True, workers=3)
        for hour in (0, 3, 6):
            stream.enqueue(self.images((hour,)))
            stream.drain()
        self.assertEqual((len(self.recorded), len(bucket.objects), self.mirror.pack_failures), (3, 3, 2))
        self.assertFalse([info for info in self.recorded.values() if "pack" in info])

    def test_the_storage_budget_keeps_the_images_before_it(self):
        items = self.images((0, 3, 6))
        bucket = R2()
        stream = self.stream(bucket, budget=items[0]["size"] + items[1]["size"])
        stream.enqueue(items)
        with self.assertRaises(UploadBudgetExceeded):
            stream.drain()
        self.assertEqual(set(self.recorded), {item["key"] for item in items[:2]})
        self.assertEqual((self.reserved, bool(stream)), (0, False))

    def test_an_image_r2_takes_neither_way_is_skipped_or_ends_the_run(self):
        items = self.images((0, 3))
        refuse = lambda key: 403 if key.startswith("charts/pack/") or "_s003_" in key else None
        skipped = []
        stream = self.stream(R2(refuse), skip=lambda item, error: skipped.append((item["key"], error.reason)) or True)
        stream.enqueue(items)
        stream.drain()
        self.assertEqual((set(self.recorded), skipped), ({items[0]["key"]}, [(items[1]["key"], "http 403")]))
        stream = self.stream(R2(refuse))
        stream.enqueue(items)
        with self.assertRaises(r2.ImageNotStored):
            stream.drain()

    def test_a_model_that_rests_takes_its_waiting_images_out(self):
        stream = self.stream(R2())
        items = self.images((0, 3))
        stream.enqueue(items)
        stream.discard(lambda item: item is items[0])
        self.assertEqual(stream.waiting, [items[1]])


class ManifestTests(unittest.TestCase):
    NAME = f"gfs_hkor_acptot_s042_{CYCLE}_{'a' * 16}.webp"
    PLACE = f"20261223/{'b' * 16}/1200-10"

    def row(self, **changes):
        row = {"model": "gfs", "cycle": CYCLE, "hour": 42, "product": "acptot", "domain": "hkor", "size": 10,
               "sha256": "a" * 64, "file_id": r2.r2_file_id(self.NAME), "url": r2.pack_address(self.PLACE)[0],
               "render_version": 7, "pack": self.PLACE, **changes}
        return {name: value for name, value in row.items() if value is not None}

    def fragment(self, row):
        return r2.split_manifest(policy.public_manifest([row]))[1][f"gfs/{CYCLE}"]["charts"][0]

    def test_the_page_learns_where_the_image_lies(self):
        self.assertEqual(self.fragment(self.row()), [42, "hkor", "acptot", r2.r2_file_id(self.NAME), {"pack": self.PLACE}])
        both = self.row(r2=self.NAME, url=r2.public_url("gfs", CYCLE, self.NAME))
        self.assertEqual(self.fragment(both)[4], {"pack": self.PLACE, "r2": self.NAME})

    def test_inconsistent_rows_are_refused(self):
        for changes in ({"pack": "20261223/short/0-10"}, {"pack": f"20261223/{'b' * 16}/0-0"}, {"pack": None},
                        {"url": r2.public_url("gfs", CYCLE, self.NAME)}, {"r2": self.NAME},
                        {"file_id": f"r2_icon_hkor_acptot_s042_{CYCLE}_{'a' * 16}"}, {"file_id": "drive"}):
            with self.subTest(changes), self.assertRaises(ValueError):
                self.fragment(self.row(**changes))

    def test_mode(self):
        self.assertEqual(r2.packs_mode({}), "off")
        self.assertEqual(r2.packs_mode({"PUBLIC_CHARTS_R2_PACKS": " Dual "}), "dual")
        with self.assertRaises(ValueError):
            r2.packs_mode({"PUBLIC_CHARTS_R2_PACKS": "on"})


class RunTests(unittest.TestCase):
    HOURS = (0, 3, 6, 9)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root, self.store = Path(directory.name), DriveStore()

    def produce(self, client, packs, hours=HOURS):
        status, manifest = produce(self.root, self.store, client, hours, leads=len(hours), packs=packs)
        self.assertEqual((status, self.store.uploads), (0, []))
        r2.split_manifest(manifest)
        return manifest["charts"]

    def test_a_run_stores_packs_and_later_runs_keep_them(self):
        client = Client()
        rows = self.produce(client, "only")
        self.assertEqual({row["product"] for row in rows}, {"surfce", "acptot"}, "An alias shares its source's image")
        self.assertEqual(len(rows), 2 * len(self.HOURS))
        images = [key for key in client.objects if key.startswith("charts/")]
        self.assertTrue(images and all(key.startswith("charts/pack/") for key in images), images)
        self.assertLess(len(images), len(self.HOURS))
        for row in rows:
            self.assertEqual(hashlib.sha256(packed_bytes(client.objects, row["pack"])).hexdigest(), row["sha256"])
            self.assertNotIn("r2", row)
        # Switched back, new images are single objects again and the packed ones stay listed.
        again = self.produce(client, "off", (12,))
        self.assertEqual([row["hour"] for row in again if "pack" not in row], [12, 12])
        self.assertEqual([row for row in again if "pack" in row], rows)

    def test_dual_lists_both_places(self):
        client = Client()
        for row in self.produce(client, "dual"):
            self.assertIn(r2.image_key(row["model"], row["cycle"], row["r2"]), client.objects)
            self.assertEqual(hashlib.sha256(packed_bytes(client.objects, row["pack"])).hexdigest(), row["sha256"])

    def test_a_misspelt_mode_leaves_packs_off(self):
        self.assertTrue(all("pack" not in row and row["r2"] for row in self.produce(Client(), "on")))


if __name__ == "__main__":
    unittest.main()
