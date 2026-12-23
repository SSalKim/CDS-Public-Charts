"""Measured publication windows for the viewer's model timetable (12-21, user).

The viewer's timetable (CDS ``model-schedule.js``) said "last 4 days measured" but its windows were
fixed numbers from 2026-11-20..23, so they no longer matched production (ECMWF 00/12Z 252-360 h,
now made from KMA APIHUB, was shown at 16:40-16:45 KST; it published 17:01-17:19 KST on 12-20/21).

This keeps ``status/schedule.json`` on R2: for every run of the last ``DAYS`` days (2, user 12-21), when the first
and the last lead of each timetable stream appeared, and per stream the window the viewer draws:
the median start and the median end over those runs, as UTC minutes of the day rounded up to
``STEP_MINUTES``. Streams are the viewer's rows:

* ``self``: our own charts. The first and last lead of a model cycle's ``gph500`` / ``asia`` chart
  (the product the viewer checks), recorded when the coordinator publishes them. The viewer's row for the
  ECMWF 0.1 deg Korea charts has a stream of its own, named ``ecmwf01`` in every cycle (12-24) and
  taken from ``gph500`` / ``hkor``: 06/18Z are that model's charts, 00/12Z are ``ecmwf``'s (000-360 h).
* ``kma``: the charts the viewer shows straight from KMA, from ``release_status`` (their
  Last-Modified times).

A gated chart (UKMO 00/12Z 156/168 h, ECMWF 00/12Z 252-360 h) becomes public when KMA's lead it continues
is confirmed, often in a later coordinator run than the one that uploaded it: the coordinator notes it when
it leaves the gate (12-23; such runs had no record at all). The coordinator also saves once more after its
final publication, because the release thread stops before it (12-23: most missing ``last`` times).

Several coordinator runs overlap, so every save reads the file, keeps the earliest time known for
each run and writes it back: a run's own records are merged again at its next save. A save that would
only move the file's clock is skipped (104 of 134 saves, 12-22/23) until the file is ``REFRESH_HOURS`` old:
the viewer drops a file older than two days.
"""
from datetime import datetime, timedelta, timezone
import json
import statistics
import threading

from .r2_keys import STATUS_SCHEDULE

KEY = STATUS_SCHEDULE
CACHE = "public, max-age=60"
SCHEMA = 1
DAYS = 2   # user 12-21: the last 2 days (was 4)
STEP_MINUTES = 5
DAY_MINUTES = 1440
REFRESH_HOURS = 6


def utcnow():
    return datetime.now(timezone.utc)


def run_key(name, cycle, first, last, source):
    return f"{name}/{cycle}/{first:03}~{last:03}/{source}"


def stream_key(name, cycle_hour, first, last, source):
    """The viewer's row: status or model id, cycle hour, lead range as it prints it, source."""
    return f"{name}|{int(cycle_hour):02}|{first:03}~{last:03}|{source}"


def _parse(value):
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment.astimezone(timezone.utc) if moment.tzinfo else None


def _earliest(a, b):
    times = [moment for moment in (_parse(a), _parse(b)) if moment is not None]
    return min(times).isoformat() if times else None


def _round_up(minutes):
    return -(-minutes // STEP_MINUTES) * STEP_MINUTES


def windows(runs):
    """{stream key: {"start": "HH:MM", "end": "HH:MM", "samples": n}} from complete runs."""
    offsets = {}
    for key, entry in runs.items():
        name, cycle, leads, source = key.split("/")
        first_at, last_at = _parse(entry.get("first")), _parse(entry.get("last"))
        if first_at is None or last_at is None:
            continue
        start = datetime.strptime(cycle, "%Y%m%d%H").replace(tzinfo=timezone.utc)
        first, last = (int(value) for value in leads.split("~"))
        group = offsets.setdefault(stream_key(name, cycle[8:], first, last, source), ([], []))
        # Minutes after the cycle time, so a window that crosses midnight keeps its order.
        group[0].append((first_at - start).total_seconds() / 60)
        group[1].append((max(last_at, first_at) - start).total_seconds() / 60)
    result = {}
    for key, (starts, ends) in sorted(offsets.items()):
        hour = int(key.split("|")[1])
        begin = _round_up(int(statistics.median(starts)))
        finish = max(begin, _round_up(int(statistics.median(ends))))
        clock = lambda minutes: "%02d:%02d" % divmod((hour * 60 + minutes) % DAY_MINUTES, 60)
        result[key] = {"start": clock(begin), "end": clock(finish), "samples": len(starts)}
    return result


class ScheduleHistory:
    def __init__(self, client, *, wall=utcnow, emit=None):
        self.client, self.wall = client, wall
        self.emit = emit or (lambda item: print(json.dumps(item), flush=True))
        self.runs = {}
        self._hours = {}
        self.lock = threading.Lock()

    def note(self, name, cycle, first, last, source, kind, moment):
        """Record that the ``kind`` ("first" or "last") lead of a stream's run appeared at ``moment``."""
        if kind not in ("first", "last"):
            raise ValueError("kind is first or last")
        value = moment.isoformat() if isinstance(moment, datetime) else str(moment)
        with self.lock:
            entry = self.runs.setdefault(run_key(name, cycle, first, last, source), {})
            entry[kind] = _earliest(entry.get(kind), value)

    def note_published(self, model, cycle, hour, product, domain, moment):
        """A chart of ours was published: keep it when it is the first or last gph500 lead of its stream."""
        name = self.stream_name(model, cycle, domain) if product == "gph500" else None
        hours = self._stream_hours(model, cycle, domain) if name else None
        if not hours:
            return
        for kind, lead in (("first", hours[0]), ("last", hours[-1])):
            if hour == lead:
                self.note(name, cycle, hours[0], hours[-1], "self", kind, moment)

    @staticmethod
    def stream_name(model, cycle, domain):
        """Name of the stream a gph500 chart belongs to, or None. ECMWF's 06/18Z Korea charts are 0.25 deg
        and come with the Asia ones; only the 0.1 deg ones have a stream."""
        from . import policy
        if domain == "asia":
            return model
        fine = model == policy.ECMWF_FINE or model == "ecmwf" and cycle[8:] in ("00", "12")
        return policy.ECMWF_FINE if domain == "hkor" and fine else None

    @classmethod
    def gate_waiting(cls, rows):
        """Keys of the streams' gph500 charts the KMA gate still hides (``rows``: chart rows)."""
        from . import policy
        return {policy.row_key(row) for row in rows if row.get("product") == "gph500"
                and cls.stream_name(row["model"], row["cycle"], row.get("domain")) and not policy.kma_public(row)}

    def note_released(self, rows, waiting, public, moment):
        """Note the charts of ``waiting`` (keys) that are now ``public``: they left the KMA gate."""
        for key in set(waiting) & set(public):
            row = rows.get(key)
            if row:
                self.note_published(row["model"], row["cycle"], row["hour"], row["product"], row["domain"], moment)

    def _stream_hours(self, model, cycle, domain):
        """Leads of a model cycle that carry the domain's gph500 chart (UKMO 00/12Z asia: 156 and 168 h)."""
        from . import policy
        cached = self._hours.get((model, cycle, domain))
        if cached is None:
            cached = self._hours[model, cycle, domain] = [
                hour for hour in policy.hours(model, cycle)
                if any(key.split("/")[3:5] == ["gph500", domain] for key in policy.expected_keys(model, cycle, hour))]
        return cached

    def _prune(self, runs, now):
        limit = now - timedelta(days=DAYS)
        kept = {}
        for key, entry in runs.items():
            try:
                cycle = datetime.strptime(key.split("/")[1], "%Y%m%d%H").replace(tzinfo=timezone.utc)
            except (IndexError, ValueError):
                continue
            if cycle >= limit and isinstance(entry, dict):
                kept[key] = {kind: entry[kind] for kind in ("first", "last") if entry.get(kind)}
        return kept

    def save(self):
        """Merge this process's times into the file; the file is written when that adds something or it is old."""
        now = self.wall()
        try:
            payload = self.client.get(KEY)
            stored = json.loads(payload) if payload else {}
        except ValueError:
            stored = {}
        merged = dict(stored.get("runs", {})) if stored.get("schema") == SCHEMA else {}
        with self.lock:
            mine = {key: dict(entry) for key, entry in self.runs.items()}
        for key, entry in mine.items():
            known = merged.get(key) if isinstance(merged.get(key), dict) else {}
            merged[key] = {kind: _earliest(known.get(kind), entry.get(kind)) for kind in ("first", "last")
                           if known.get(kind) or entry.get(kind)}
        runs = self._prune(merged, now)
        content = {"schema": SCHEMA, "days": DAYS, "windows": windows(runs), "runs": dict(sorted(runs.items()))}
        written = _parse(stored.get("generated_at"))
        fresh = written is not None and timedelta(0) <= now - written < timedelta(hours=REFRESH_HOURS)
        unchanged = fresh and {**content, "generated_at": stored["generated_at"]} == stored
        if not unchanged:
            body = json.dumps({**content, "generated_at": now.isoformat()}, separators=(",", ":"), sort_keys=True).encode()
            self.client.put(KEY, body, cache_control=CACHE)
        with self.lock:   # forget what is now stored, except runs still unfinished
            for key, entry in mine.items():
                if entry.get("first") and entry.get("last") and self.runs.get(key) == entry:
                    self.runs.pop(key, None)
        if not unchanged:
            self.emit({"event": "schedule_history_published", "runs": len(runs), "bytes": len(body)})
        return runs
