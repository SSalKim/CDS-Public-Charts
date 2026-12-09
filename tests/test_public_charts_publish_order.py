import unittest

from public_charts import policy
from public_charts.publish_order import PublishOrder

CYCLE = "2026120412"


def row(model, hour, product="gph500", domain="asia"):
    return {"model": model, "cycle": CYCLE, "hour": hour, "product": product, "domain": domain}


def keyed(*items):
    return {policy.row_key(item): item for item in items}


class Clock:
    def __init__(self):
        self.now = 0.

    def __call__(self):
        return self.now


class PublishOrderTests(unittest.TestCase):
    def setUp(self):
        self.clock, self.events = Clock(), []
        self.order = PublishOrder(hold_seconds=600, clock=self.clock, report=self.events.append)

    def unfinished(self, model, *hours):
        return {(model, CYCLE): {hour: policy.expected_keys(model, CYCLE, hour) for hour in hours}}

    def test_a_later_lead_waits_for_an_earlier_lead_in_progress(self):
        rows = keyed(row("cmc", 81))
        self.assertEqual(self.order.held(rows, set(rows), self.unfinished("cmc", 54, 81)), set(rows))
        self.assertEqual(self.events, [{"event": "publication_held", "model": "cmc", "cycle": CYCLE,
                                        "hour": 81, "behind_hour": 54}])
        self.clock.now = 120
        rows.update(keyed(row("cmc", 54)))
        self.assertEqual(self.order.held(rows, set(rows), self.unfinished("cmc", 54, 81)), set())
        self.assertEqual(self.order.held_seconds(row("cmc", 81)), 120)

    def test_only_products_the_earlier_lead_still_lacks_wait(self):
        done, missing = row("gfs", 39, "gph500"), row("gfs", 39, "acptot", "hkor")
        rows = keyed(row("gfs", 36, "gph500"), done, missing)
        waiting = {policy.row_key(done), policy.row_key(missing)}
        self.assertEqual(self.order.held(rows, waiting, self.unfinished("gfs", 36, 39)), {policy.row_key(missing)})

    def test_finished_or_unrelated_leads_do_not_hold(self):
        rows = keyed(row("aifs", 66))
        self.assertEqual(self.order.held(rows, set(rows), {}), set())
        self.assertEqual(self.order.held(rows, set(rows), self.unfinished("aifs", 72)), set())
        self.assertEqual(self.order.held(rows, set(rows), self.unfinished("gfs", 6)), set())
        self.assertEqual(self.events, [])

    def test_a_stuck_earlier_lead_holds_a_later_one_for_at_most_the_limit(self):
        rows = keyed(row("ukmo", 9, "acptot", "hkor"), row("ukmo", 9, "acrain", "hkor"))
        unfinished = self.unfinished("ukmo", 6)
        self.assertEqual(len(self.order.held(rows, set(rows), unfinished)), 2)
        self.clock.now = 599
        self.assertEqual(len(self.order.held(rows, set(rows), unfinished)), 2)
        self.clock.now = 600
        self.assertEqual(self.order.held(rows, set(rows), unfinished), set())
        self.assertEqual(self.order.held(rows, set(rows), unfinished), set())
        self.assertEqual([event["event"] for event in self.events], ["publication_held", "publication_hold_expired"])
        self.assertEqual(self.events[-1]["held_seconds"], 600)

    def test_an_earlier_image_still_uploading_holds_the_same_product(self):
        later = row("aifs", 12)
        rows = keyed(later)
        uploading = {policy.row_key(row("aifs", 6)), policy.row_key(row("aifs", 6, "acptot", "hkor"))}
        self.assertEqual(self.order.held(rows, set(rows), {}, uploading), set(rows))
        self.assertEqual(self.order.held(rows, set(rows), {}, {policy.row_key(row("aifs", 6, "acptot", "hkor"))}), set())

    def test_an_earlier_lead_without_the_product_does_not_hold_or_fail(self):
        # UKMO 00/12Z: hour 156 is a full-catalog lead, hour 144 only has Korea precipitation.
        upper = row("ukmo", 156, "gph500", "asia")
        precipitation = row("ukmo", 156, "acptot", "hkor")
        rows = keyed(upper, precipitation)
        held = self.order.held(rows, set(rows), self.unfinished("ukmo", 144))
        self.assertEqual(held, {policy.row_key(precipitation)})

    def test_tracking_ends_when_the_lead_is_public(self):
        rows = keyed(row("cmc", 81))
        self.order.held(rows, set(rows), self.unfinished("cmc", 54))
        self.order.held(rows, set(), self.unfinished("cmc", 54))
        self.assertIsNone(self.order.held_seconds(row("cmc", 81)))


if __name__ == "__main__":
    unittest.main()
