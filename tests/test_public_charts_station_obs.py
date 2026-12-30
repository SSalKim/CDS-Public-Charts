"""Every station's hourly observations for the weekly guidance, and KMA's quality control on them."""
from datetime import datetime, timedelta, timezone
import json
import unittest

import numpy as np

from public_charts import apihub_aux
from public_charts.meteogram import mqc, station_obs

NOW = datetime(2026, 12, 30, 3, 15, tzinfo=timezone.utc)      # 12:15 KST
HOUR = timedelta(hours=1)
STATIONS = """#START7777
# STN_ID LON LAT STN_SP HT HT_WD LAU_ID STN_AD STN_KO STN_EN STN_CD FCT_ID LAW_ID BASIN LAW_ADDR
 419 126.98736000 37.55236000 01111000 267.05 7.00 4108 109 중구 * ---- 11B10101 1114014200 101 서울특별시 중구 예장동
#7777END
"""


def flag(*names):
    return "".join("1" if name in names else "0" for name in mqc.ELEMENTS)


def record(station, start, end, confirmed, bits, reason, requested="20261230000000"):
    return f"{station:>5},{start},{end},{requested},{confirmed},  109,  A,  B,{bits},{reason},="


def listing(*records):
    return "#START7777\n# AWS, TM_ST\n" + "\n".join(records) + "\n"


# The real list is never empty.
ELSEWHERE = record(90, "202612010000", "202612010100", "20261201020000", flag("ta"), "오자료")


def kst(hour):
    return datetime(2026, 12, 30, tzinfo=timezone.utc) + timedelta(hours=hour - 9)


class MqcTest(unittest.TestCase):
    def held(self, *records, hours=(kst(1), kst(5))):
        return mqc.withheld(mqc.parse(listing(*records)), hours)

    def test_what_a_record_does(self):
        def of(bits, reason):
            return mqc.classify({"flag": bits, "reason": reason})
        self.assertEqual(of(flag("ta", "hm"), "오자료"), ("apply", ("ta", "hm")))
        self.assertEqual(of(flag("ta"), "MQC 해제"), ("ignore", ()))
        self.assertEqual(of(flag(), "MQC 해제"), ("release", ()))
        self.assertEqual(of(flag(), "MQC해제(장비점검 완료)"), ("release", ()))
        # The daily rain is withheld without a flag: an error or work on the instrument is enough.
        for reason in ("오탐지", "미탐지", "장비점검", "오류값(급격한 변화 등)", "MQC 재처리", "장비점검 완료"):
            self.assertEqual(of(flag(), reason), ("apply", ("rnd",)), reason)
        self.assertEqual(of(flag(), "정상 자료 복구"), ("release", ()))
        self.assertEqual(of(flag(), "강수 확인"), ("ignore", ()))

    def test_the_order_of_confirmation_decides_and_both_ends_count(self):
        rain = record(108, "202612300100", "202612300500", "20261230060000", flag(), "오탐지")
        self.assertEqual(self.held(rain, hours=[kst(0), kst(1), kst(5), kst(6)]), {(108, kst(1)): {"rnd"}, (108, kst(5)): {"rnd"}})
        released = record(108, "202612300400", "202612300600", "20261230070000", flag(), "MQC 해제")
        self.assertEqual(self.held(rain, released), {(108, kst(1)): {"rnd"}})
        self.assertEqual(self.held(released, rain), {(108, kst(1)): {"rnd"}})
        again = record(108, "202612300400", "202612300600", "20261230070000", flag("sd"), "오탐지")
        self.assertEqual(self.held(again, rain, released)[108, kst(5)], {"sd"})   # of one second: the release first

    def test_only_confirmed_records_count(self):
        for never in ("0", "", "-999"):
            self.assertEqual(self.held(record(108, "202612300100", "202612300500", never, flag("ta"), "오자료")), {})

    def test_line_breaks_in_the_reason_and_answers_cut_short(self):
        text = listing(record(108, "202612300100", "202612300500", "20261230060000", flag("ta"), "오자료\n점검, 교체"))
        self.assertEqual(mqc.parse(text)[0]["reason"], "오자료\n점검, 교체")
        for cut in (text[:-8], text.replace("#START7777", ""), text.replace(flag("ta"), "0101")):
            with self.assertRaises(mqc.MqcError):
                mqc.parse(cut)


class Store:
    def __init__(self):
        self.objects, self.deleted = {}, []

    def get(self, key):
        return self.objects.get(key)

    def put(self, key, body, **headers):
        self.objects[key] = body

    def delete(self, key):
        self.deleted.append(key)
        self.objects.pop(key, None)


class Hub:
    """KMA's four answers. ``depth`` and ``rain``: value at a UTC hour."""

    def __init__(self, records=(), depth=lambda when: 12.0, rain=lambda when: 1.5, down=()):
        self.records, self.depth, self.rain, self.down, self.asked = records, depth, rain, down, []

    def get(self, url, params=None, timeout=None):
        name = url.rsplit("/", 1)[1]
        self.asked.append((name, params))
        if name in self.down:
            return Answer(500, "")
        if name == "awsh.php":
            first = datetime.strptime(params["tm1"][:10], "%Y%m%d%H").replace(tzinfo=timezone.utc) - 9 * HOUR
            lines = ["#START7777", "# YYMMDDHHMI   STN     TA      WD      WS  RN_DAY  RN_HR1      HM      PA      PS"]
            while first <= NOW:
                lines.append(f"{station_obs._kst(first)} 419 -3.5 270.0 2.1 {self.rain(first)} 0.0 55.0 990.0 1021.3")
                lines.append(f"{station_obs._kst(first)} 108 -99.0 0.0 0.1 0.0 0.0 -99.0 -99.0 -99.0")
                first += HOUR
            return Answer(200, "\n".join([*lines, "#7777END"]))
        if name == "kma_snow1.php":
            when = datetime.strptime(params["tm"], "%Y%m%d%H%M").replace(tzinfo=timezone.utc) - 9 * HOUR
            return Answer(200, f"{params['tm']}, 419, 중구, 126.9, 37.5, 101-----, {self.depth(when)},=\n"
                               f"{params['tm']}, 5343, 적설, 126.9, 37.5, 101-----, 3.0,=\n#7777END")
        return Answer(200, STATIONS if name == "stn_inf.php" else listing(ELSEWHERE, *self.records))


class Answer:
    def __init__(self, status, text):
        self.status_code, self.content = status, text.encode("euc-kr")


class StationObsTest(unittest.TestCase):
    def setUp(self):
        apihub_aux._spent.clear()
        self.store, self.events = Store(), []

    def run_with(self, hub, now=NOW):
        station_obs.StationObs(self.store, hub, "key", now=now, emit=self.events.append, sleep=lambda seconds: None).run()
        self.index = json.loads(self.store.objects["meteogram/obs.json"])
        return station_obs.Table.decode(self.store.objects[self.index["key"]])

    def at(self, table, name, hour, station=419):
        return int(table.values[table.rows[station], station_obs.NAMES.index(name), round((kst(hour) - table.start) / HOUR)])

    def test_the_file_holds_every_station_and_the_index_names_it(self):
        hub = Hub()
        table = self.run_with(hub)
        self.assertEqual(table.numbers, [108, 419])     # 5343 measures snow alone
        self.assertEqual([self.at(table, name, 12) for name in station_obs.NAMES], [-35, 550, 10213, 21, 2700, 15, 120])
        self.assertEqual(self.at(table, "ta", 12, 108), station_obs.MISSING)
        self.assertEqual((self.index["newest"], self.index["mqc"]), ("2026123003", True))
        self.assertEqual(table.hours, station_obs.KEEP_DAYS * 24)
        self.assertEqual(int(table.snow.sum()), station_obs.SNOW_CALLS)     # the days before follow in later runs
        listed = json.loads(self.store.objects[self.index["stations"]])["stations"]
        self.assertEqual(listed, [{"id": "419", "stn": 419, "name": "중구", "group": "47108", "lat": 37.55236,
                                   "lon": 126.98736, "elevation_m": 267.05, "address": "서울특별시 중구 예장동"}])

    def test_an_hour_later_only_the_last_day_is_asked_and_old_files_go(self):
        self.run_with(Hub())
        first = self.index["key"]
        hub = Hub(rain=lambda when: 2.0)
        table = self.run_with(hub, NOW + HOUR)
        names = [name for name, params in hub.asked]
        self.assertEqual(names.count("awsh.php"), 1)
        self.assertNotIn("stn_inf.php", names)      # once a day
        asked = next(params for name, params in hub.asked if name == "awsh.php")
        self.assertEqual(asked["tm1"], "202612291300")
        self.assertEqual((self.at(table, "rnd", 12), self.at(table, "rnd", -24)), (20, 15))
        self.assertEqual((self.index["previous"], self.store.deleted), (first, []))
        self.run_with(Hub(rain=lambda when: 3.0), NOW + 2 * HOUR)
        self.assertEqual(self.store.deleted, [first])

    def test_withheld_values_are_hidden_and_come_back(self):
        zero = Hub([record(419, "202612300900", "202612301100", "20261230120000", flag("sd", "ta"), "오탐지")],
                   depth=lambda when: 0.0 if kst(9) <= when <= kst(11) else 12.0)
        table = self.run_with(zero)
        below = station_obs.WITHHELD_BELOW
        for hour in (9, 10, 11):
            self.assertLess(self.at(table, "sd", hour), below)
            self.assertLess(self.at(table, "ta", hour), below)
            self.assertEqual(self.at(table, "ws", hour), 21)
        self.assertEqual(self.at(table, "sd", 12), 120)
        table = self.run_with(Hub([], depth=zero.depth), NOW + 30 * HOUR)    # those hours are not read again
        self.assertEqual(self.at(table, "ta", 10), -35)

    def test_a_depth_that_drops_out_is_no_melting(self):
        table = self.run_with(Hub(depth=lambda when: 0.0 if when in (kst(8), kst(9)) else 12.0))
        self.assertLess(self.at(table, "sd", 8), station_obs.WITHHELD_BELOW)

    def test_how_long_a_depth_may_drop_out(self):
        def hidden(before, zeros, after):
            depth = np.array([[before, *[0] * zeros, *after]], dtype=np.int16)
            return int(station_obs.dropouts(depth).sum())
        self.assertEqual(hidden(224, 23, [220, 220]), 23)
        self.assertEqual(hidden(224, 37, [220]), 0)
        self.assertEqual([hidden(30, 6, [29]), hidden(30, 7, [29])], [6, 0])
        self.assertEqual(hidden(224, 5, [40]), 0)                    # new snow after the old was gone
        self.assertEqual([hidden(224, 5, []), hidden(30, 5, [])], [5, 0])    # not back yet

    def test_each_failure_leaves_what_is_stored(self):
        records = [record(419, "202612300900", "202612301100", "20261230120000", flag(), "오탐지")]
        self.run_with(Hub(records))
        table = self.run_with(Hub(down=("awsh.php", "kma_snow1.php", "aws_mqc_list.php")), NOW + HOUR)
        self.assertLess(self.at(table, "rnd", 10), station_obs.WITHHELD_BELOW)
        self.assertEqual((self.at(table, "rnd", 12), self.at(table, "sd", 12)), (15, 120))
        self.assertFalse(self.index["mqc"])
        self.assertTrue(all("key" not in failure for failure in self.events[-1]["failures"]))

    def test_nothing_is_written_when_the_first_answer_fails(self):
        station_obs.StationObs(self.store, Hub(down=("awsh.php",)), "key", now=NOW, emit=self.events.append,
                               sleep=lambda seconds: None).run()
        self.assertEqual(self.store.objects, {})


if __name__ == "__main__":
    unittest.main()
