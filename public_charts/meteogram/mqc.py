"""KMA's manual quality control (MQC) of the station reports: which element of which station is withheld at a minute.

The hourly report (``awsh.php``) leaves most withheld values out (-99) but not all, and the snow depth
(``kma_snow1.php``) sends a withheld gauge as 0.0, the same as no snow. Only the list (``aws_mqc_list.php``) tells them
apart (12-30, user). The reading of a record follows the user's station viewer (its docs/mqc.md):

- only confirmed records count, for the minutes of their period, both ends included;
- a flag of 1 withholds that element, unless the reason is nothing but "MQC 해제";
- all flags 0: the reason decides. "MQC 해제" releases; a word of an error or of work on the instrument withholds the
  **daily rain**, for which the operators often set no flag; a word of release releases; the rest says nothing;
- in order of confirmation; a release ends everything before it, and of the same second a release comes first.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import re

LIST_URL = "https://apihub-pub.kma.go.kr/api/typ01/url/aws_mqc_list.php"
# The order of FLAG.
ELEMENTS = ("ta", "wd", "ws", "gust_wd", "gust_ws", "rain_sensor", "rnd", "hm", "pa", "solar", "sunshine", "sd", "visibility")
RAIN = "rnd"
EXPLICIT_RELEASE = re.compile(r"MQC\s*해제")
ERROR_WORDS = ("오자료", "오류값", "오류", "오탐지", "미탐지", "장비관리", "장비점검", "장애관리", "MQC 재처리")
RELEASE_WORDS = ("해제", "정상", "복구", "완료")
KST = timezone(timedelta(hours=9))
# The list is asked by the time of registration; a long fault is registered once and stays for weeks.
LOOKBACK_DAYS = 31
# This list alone has no "#7777END" line: a whole answer ends with a whole record.
END = ",="


class MqcError(ValueError):
    """The answer is not a whole list."""


def _time(text, pattern):
    return datetime.strptime(text, pattern).replace(tzinfo=KST).astimezone(timezone.utc)


def parse(text):
    """[{station, start, end, requested, confirmed, flag, reason}], times in UTC. A list cut short raises, for a missing
    record would show a wrong value."""
    if "#START7777" not in text or not text.rstrip().endswith(END):
        raise MqcError("MQC list incomplete")
    records, pending = [], []
    for line in map(str.strip, text.splitlines()):
        if pending:   # the reason is free text and may hold line breaks
            if line.startswith("#7777END") or re.match(r"\d+\s*,\s*\d{12}\s*,", line):
                raise MqcError("MQC record cut short")
        elif not line or line.startswith("#"):
            continue
        pending.append(line)
        if line.endswith(",="):
            records.append("\n".join(pending))
            pending = []
    if pending:
        raise MqcError("MQC record cut short")
    rows = []
    for record in dict.fromkeys(records):
        fields = [field.strip() for field in record.split(",", 9)]
        if len(fields) != 10 or not fields[0].isdigit() or not re.fullmatch(r"[01]{13}", fields[8]):
            raise MqcError("MQC record layout changed")
        try:
            start, end = (_time(value, "%Y%m%d%H%M") for value in fields[1:3])
            requested = _time(fields[3], "%Y%m%d%H%M%S")
            confirmed = None if fields[4] in ("", "0", "0" * 14, "-999") else _time(fields[4], "%Y%m%d%H%M%S")
        except ValueError:
            raise MqcError("MQC record time not readable") from None
        rows.append({"station": int(fields[0]), "start": start, "end": end, "requested": requested, "confirmed": confirmed,
                     "flag": fields[8], "reason": re.sub(r",=\s*$", "", fields[9]).strip()})
    return rows


def classify(record):
    """("apply", elements), ("release", ()) or ("ignore", ())."""
    flagged = tuple(name for name, bit in zip(ELEMENTS, record["flag"]) if bit == "1")
    reason = record["reason"]
    if flagged:
        return ("ignore", ()) if re.fullmatch(r"MQC\s*해제", reason) else ("apply", flagged)
    if EXPLICIT_RELEASE.search(reason):
        return "release", ()
    if any(word in reason for word in ERROR_WORDS):
        return "apply", (RAIN,)
    if any(word in reason for word in RELEASE_WORDS):
        return "release", ()
    return "ignore", ()


def withheld(records, hours):
    """{(station, hour): {elements}} at the times ``hours`` (UTC datetimes)."""
    by_station = defaultdict(list)
    for record in records:
        if record["confirmed"] is not None:
            by_station[record["station"]].append((record, *classify(record)))
    result = {}
    for station, events in by_station.items():
        # Of the same second: releases first, then by request.
        events.sort(key=lambda event: (event[0]["confirmed"], event[1] != "release", event[0]["requested"]))
        for hour in hours:
            elements = set()
            for record, kind, names in events:
                if not record["start"] <= hour <= record["end"]:
                    continue
                if kind == "release":
                    elements.clear()
                elements.update(names)
            if elements:
                result[station, hour] = elements
    return result
