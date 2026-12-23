from datetime import datetime, timedelta, timezone
import json
import unittest

from public_charts import policy, r2
from public_charts.release_status import ReleaseStatus
from public_charts.schedule_history import DAYS, KEY, REFRESH_HOURS, ScheduleHistory, windows


class Store:
    def __init__(self):
        self.objects = {}

    def get(self, key):
        return self.objects.get(key)

    def put(self, key, body, **kwargs):
        self.objects[key] = body


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


class ScheduleHistoryTests(unittest.TestCase):
    def test_the_r2_client_accepts_the_history_key(self):
        # 12-22: the first live run failed every save with "Unexpected R2 object key".
        self.assertTrue(r2.KEY_PATTERN.fullmatch(KEY))

    def test_windows_are_medians_rounded_up_to_five_minutes_in_utc(self):
        runs = {}
        for day, (first, last) in enumerate((("07:11", "08:06"), ("07:31", "08:19"), ("07:03", "07:52"))):
            cycle = f"202612{19 + day}00"
            date = f"2026-12-{19 + day}"
            runs[f"ecmwf/{cycle}/252~360/self"] = {"first": f"{date}T{first}:00+00:00",
                                                   "last": f"{date}T{last}:00+00:00"}
        # A 12Z run that ends after midnight keeps its order.
        runs["gfs/2026122012/000~360/self"] = {"first": "2026-12-20T15:40:00+00:00",
                                               "last": "2026-12-21T00:10:00+00:00"}
        runs["gfs/2026122112/000~360/self"] = {"first": "2026-12-21T15:42:00+00:00"}   # unfinished: left out
        result = windows(runs)
        self.assertEqual(result["ecmwf|00|252~360|self"], {"start": "07:15", "end": "08:10", "samples": 3})
        self.assertEqual(result["gfs|12|000~360|self"], {"start": "15:40", "end": "00:10", "samples": 1})

    def test_self_charts_record_only_the_first_and_last_gph500_asia_lead(self):
        history = ScheduleHistory(Store(), emit=lambda item: None)
        moment = at("2026-12-21T08:03:10")
        history.note_published("ecmwf", "2026122100", 264, "gph500", "asia", moment)
        history.note_published("ecmwf", "2026122100", 252, "gph300", "asia", moment)
        self.assertEqual(history.runs, {})
        history.note_published("ecmwf", "2026122100", 252, "gph500", "asia", moment)
        history.note_published("ukmo", "2026122100", 168, "gph500", "asia", moment + timedelta(minutes=5))
        self.assertEqual(set(history.runs), {"ecmwf/2026122100/252~360/self", "ukmo/2026122100/156~168/self"})
        self.assertEqual(history.runs["ukmo/2026122100/156~168/self"], {"last": (moment + timedelta(minutes=5)).isoformat()})

    def test_overlapping_runs_merge_keeping_the_earliest_time_and_old_cycles_expire(self):
        store = Store()
        now = at("2026-12-22T00:00:00")
        old = (now - timedelta(days=DAYS, hours=1)).strftime("%Y%m%d%H")
        store.objects[KEY] = json.dumps({"schema": 1, "runs": {
            "gfs/2026122100/000~360/self": {"first": "2026-12-21T03:40:00+00:00"},
            f"gfs/{old}/000~360/self": {"first": "2026-12-17T03:40:00+00:00", "last": "2026-12-17T05:00:00+00:00"},
        }}).encode()
        one = ScheduleHistory(store, wall=lambda: now, emit=lambda item: None)
        one.note("gfs", "2026122100", 0, 360, "self", "first", "2026-12-21T03:45:00+00:00")
        one.note("gfs", "2026122100", 0, 360, "self", "last", "2026-12-21T05:05:00+00:00")
        one.save()
        stored = json.loads(store.objects[KEY])
        self.assertEqual(stored["runs"], {"gfs/2026122100/000~360/self": {"first": "2026-12-21T03:40:00+00:00",
                                                                           "last": "2026-12-21T05:05:00+00:00"}})
        self.assertEqual(stored["windows"]["gfs|00|000~360|self"], {"start": "03:40", "end": "05:05", "samples": 1})
        self.assertEqual(one.runs, {})       # complete runs are stored; nothing left to merge again

    def test_a_save_that_changes_nothing_writes_only_when_the_file_gets_old(self):
        store, events = Store(), []
        now = [at("2026-12-22T00:00:00")]
        history = ScheduleHistory(store, wall=lambda: now[0], emit=events.append)
        history.note("gfs", "2026122100", 0, 360, "self", "first", "2026-12-21T03:45:00+00:00")
        history.save()
        now[0] += timedelta(minutes=2)
        history.save()
        self.assertEqual(json.loads(store.objects[KEY])["generated_at"], "2026-12-22T00:00:00+00:00")
        self.assertEqual(len(events), 1)
        history.note("gfs", "2026122100", 0, 360, "self", "last", "2026-12-21T05:05:00+00:00")
        history.save()
        self.assertEqual(json.loads(store.objects[KEY])["generated_at"], "2026-12-22T00:02:00+00:00")
        now[0] += timedelta(hours=REFRESH_HOURS)
        history.save()
        self.assertEqual(len(events), 3)

    def test_a_save_with_nothing_new_writes_nothing(self):
        # 12-23: the release thread saves every 10 minutes; only new times cost an R2 write.
        store = Store()
        writes = []
        put = store.put
        store.put = lambda key, body, **kwargs: (writes.append(key), put(key, body, **kwargs))
        now = at("2026-12-22T06:00:00")
        history = ScheduleHistory(store, wall=lambda: now, emit=lambda item: None)
        history.note("gfs", "2026122200", 0, 360, "self", "first", "2026-12-22T03:35:00+00:00")
        history.save()
        history.save()
        history.note("gfs", "2026122200", 0, 360, "self", "first", "2026-12-22T03:40:00+00:00")   # later: no news
        history.save()
        self.assertEqual(len(writes), 1)
        history.note("gfs", "2026122200", 0, 360, "self", "last", "2026-12-22T05:10:00+00:00")
        history.save()
        self.assertEqual(len(writes), 2)
        self.assertEqual(history.runs, {})

    def test_charts_leaving_the_kma_gate_are_noted_whichever_run_uploaded_them(self):
        # 12-23: UKMO 156-168 h never had a record: uploaded in one run, released by KMA's 144 h in another.
        def row(model, cycle, hour, product="gph500", domain="asia", confirmed=None):
            return {"model": model, "cycle": cycle, "hour": hour, "product": product, "domain": domain,
                    **({"kma_confirmed_at": confirmed, "kma_reference_hour": 144} if confirmed else {})}
        rows = [row("ukmo", "2026122212", 156), row("ukmo", "2026122212", 168),
                row("ukmo", "2026122212", 156, product="acptot"), row("gfs", "2026122212", 0)]
        rows = {policy.row_key(item): item for item in rows}
        history = ScheduleHistory(Store(), emit=lambda item: None)
        waiting = history.gate_waiting(rows.values())
        self.assertEqual(waiting, {key for key, item in rows.items()
                                   if item["model"] == "ukmo" and item["product"] == "gph500"})
        for item in rows.values():
            if item["model"] == "ukmo":
                item.update(kma_confirmed_at="2026-12-22T19:15:00+00:00", kma_reference_hour=144)
        self.assertEqual(history.gate_waiting(rows.values()), set())
        moment = at("2026-12-22T19:16:00")
        history.note_released(rows, waiting, set(rows), moment)
        self.assertEqual(history.runs, {"ukmo/2026122212/156~168/self": {"first": moment.isoformat(),
                                                                         "last": moment.isoformat()}})

    def test_ecmwf_fine_korea_charts_have_their_own_stream_in_every_cycle(self):
        # 12-24: the viewer's 0.1 deg Korea row looks up ecmwf01|06|000~144|self and ecmwf01|00|000~360|self.
        store = Store()
        now = at("2026-12-24T12:00:00")
        history = ScheduleHistory(store, wall=lambda: now, emit=lambda item: None)
        for model, cycle, last, first_at, last_at in (
                ("ecmwf", "2026122300", 360, "2026-12-23T05:48:10", "2026-12-23T07:37:00"),
                ("ecmwf01", "2026122306", 144, "2026-12-23T14:29:05", "2026-12-23T14:33:20"),
                ("ecmwf", "2026122312", 360, "2026-12-23T18:06:00", "2026-12-23T19:36:00"),
                ("ecmwf01", "2026122318", 144, "2026-12-24T02:29:30", "2026-12-24T02:33:00")):
            history.note_published(model, cycle, 0, "gph500", "hkor", at(first_at))
            history.note_published(model, cycle, 84, "gph500", "hkor", at(last_at))
            history.note_published(model, cycle, last, "gph700", "hkor", at(first_at))
            history.note_published(model, cycle, last, "gph500", "hkor", at(last_at))
        history.save()
        self.assertEqual(json.loads(store.objects[KEY])["windows"], {
            "ecmwf01|00|000~360|self": {"start": "05:50", "end": "07:40", "samples": 1},
            "ecmwf01|06|000~144|self": {"start": "14:30", "end": "14:35", "samples": 1},
            "ecmwf01|12|000~360|self": {"start": "18:10", "end": "19:40", "samples": 1},
            "ecmwf01|18|000~144|self": {"start": "02:30", "end": "02:35", "samples": 1}})

    def test_other_korea_charts_have_no_stream_and_the_asia_streams_stay(self):
        history = ScheduleHistory(Store(), emit=lambda item: None)
        moment = at("2026-12-23T12:30:00")
        for model, cycle, hour in (("ecmwf", "2026122306", 0), ("ecmwf", "2026122306", 144), ("gfs", "2026122300", 0),
                                   ("ukmo", "2026122306", 0), ("ukmo", "2026122300", 168)):
            history.note_published(model, cycle, hour, "gph500", "hkor", moment)
        self.assertEqual(history.runs, {})
        history.note_published("ecmwf", "2026122306", 144, "gph500", "asia", moment)
        history.note_published("ecmwf", "2026122300", 252, "gph500", "asia", moment)
        self.assertEqual(history.runs, {"ecmwf/2026122306/000~144/self": {"last": moment.isoformat()},
                                        "ecmwf/2026122300/252~360/self": {"first": moment.isoformat()}})

    def test_the_last_fine_korea_lead_counts_from_when_it_leaves_the_kma_gate(self):
        rows = [{"model": "ecmwf", "cycle": "2026122300", "hour": hour, "product": "gph500", "domain": domain}
                for hour, domain in ((0, "hkor"), (240, "hkor"), (252, "asia"), (252, "hkor"), (360, "asia"), (360, "hkor"))]
        rows = {policy.row_key(row): row for row in rows}
        waiting = ScheduleHistory.gate_waiting(rows.values())
        self.assertEqual(waiting, {key for key, row in rows.items() if row["hour"] > 240})
        for row in rows.values():
            if row["hour"] > 240:
                row.update(kma_confirmed_at="2026-12-23T06:58:09+00:00", kma_reference_hour=240)
        self.assertEqual(ScheduleHistory.gate_waiting(rows.values()), set())
        history = ScheduleHistory(Store(), emit=lambda item: None)
        moment = at("2026-12-23T06:59:00")
        history.note_released(rows, waiting, set(rows), moment)
        self.assertEqual(history.runs, {
            "ecmwf/2026122300/252~360/self": {"first": moment.isoformat(), "last": moment.isoformat()},
            "ecmwf01/2026122300/000~360/self": {"last": moment.isoformat()}})

    def test_the_fine_korea_streams_add_at_most_two_writes_per_cycle(self):
        # Saves come every 10 minutes; only a new first or last time is written.
        store, writes = Store(), []
        put = store.put
        store.put = lambda key, body, **kwargs: (writes.append(key), put(key, body, **kwargs))
        now = [at("2026-12-23T14:20:00")]
        history = ScheduleHistory(store, wall=lambda: now[0], emit=lambda item: None)
        history.note("ecmwf", "2026122306", 0, 144, "self", "first", now[0])
        history.save()
        for hour in policy.hours("ecmwf01", "2026122306"):
            now[0] += timedelta(minutes=10)
            for product in ("gph500", "gph700", "surfce"):
                history.note_published("ecmwf01", "2026122306", hour, product, "hkor", now[0])
            history.save()
        fresh = 1 + 2     # the 06Z note above, the first lead, the last lead
        self.assertEqual(len(writes), fresh)

    def test_release_status_feeds_kma_runs_into_the_history(self):
        store = Store()
        now = at("2026-12-21T09:00:00")
        history = ScheduleHistory(store, wall=lambda: now, emit=lambda item: None)
        status = ReleaseStatus(store, wall=lambda: now, emit=lambda item: None, history=history)
        status.runs = {"ecmwf/2026122100": {"first": "2026-12-21T06:00:00+00:00",
                                            "last": "2026-12-21T06:58:00+00:00", "leads": [0, 240]},
                       "kim_gdps/2026122100": {"first": "2026-12-21T03:22:00+00:00", "leads": [0, 288]}}
        status.write()
        stored = json.loads(store.objects[KEY])
        self.assertEqual(stored["windows"], {"ecmwf|00|000~240|kma": {"start": "06:00", "end": "07:00", "samples": 1}})
        self.assertIn("kim_gdps/2026122100/000~288/kma", stored["runs"])


if __name__ == "__main__":
    unittest.main()
