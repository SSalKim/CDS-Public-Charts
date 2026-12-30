"""Radiosondes for the weekly guidance, as soon as KMA has them (12-31, user).

The guidance comes first and hands the verification its share of the same download (``verify/obs/sonde/{day}.json.gz``: 00
and 12 UTC at the scored levels). KMA offers only a day's archive of all ascents (4-7 MB); a station's file is added whole
after the balloon burst, 9 to 70 minutes after the synoptic hour and later when the launch was late (12-30 00 UTC: 269 at
00:11, 138 at 02:24). So ``Watch`` looks every few minutes beside the collection until the regular stations are in. In
weather that calls for it they also launch at 06 and 18 UTC.

``meteogram/sondes.json.gz`` holds the last ``KEEP_DAYS`` days in one file, small enough to be read whole:
  levels    hPa
  fields    of a level: temperature (degC), geopotential height (gpm), eastward and northward wind (m/s); null is missing
  stations  {number modulo 1000: {YYYYMMDDHH: {level: [values]}}}, the hour being the synoptic one of the launch
  faults    {YYYYMMDDHH: {station: found}} of ``verify.sonde_check``; a reader leaves those values out
  days      the days read once they were over
"""
from datetime import datetime, timedelta, timezone
import gzip
import json
import threading

import requests

from .. import r2_keys
from ..verify import obs, sonde_check

KEY = r2_keys.METEOGRAM_SONDES
LEVELS = (925, 850, 700, 500)
FIELDS = ("t", "z", "u", "v")
HOURS = (0, 6, 12, 18)
KEEP_DAYS = 18              # as ``station_obs``: 14 days of forecasts and the three days before one
HANDED_DAYS = 2             # older days of the verification are final
LATE = timedelta(hours=2)   # launches after the hour that still count for it; the scores take 30 minutes
MINUTE = timedelta(minutes=1)
FRESH = "no-cache"


def _pack(value):
    return gzip.compress(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(), compresslevel=6, mtime=0)


def _read(storage, key):
    body = storage.get(key)
    return json.loads(gzip.decompress(body)) if body else None


class Sondes:
    def __init__(self, storage, session, auth_key, *, now=None, emit=None):
        self.storage, self.session, self.auth_key = storage, session, auth_key
        self.fixed_now = now
        self.emit = emit or (lambda event: print(json.dumps(event, ensure_ascii=False), flush=True))
        self.record = _read(storage, KEY) or {"stations": {}, "faults": {}, "days": []}
        self.looked = {}    # {day: when} in this run

    @property
    def now(self):
        return self.fixed_now or datetime.now(timezone.utc)

    # --- when to look ------------------------------------------------------------------------
    def missing(self, when):
        """The stations still to come for a synoptic hour: all nine at 00 and 12 UTC, at 06 and 18 UTC those that
        launched at such an hour of the day before."""
        hours = {stn: set(rows) for stn, rows in self.record["stations"].items()}
        wanted = {str(stn) for stn in sonde_check.STATIONS}
        if when.hour not in obs.SONDE_HOURS:
            before = [f"{when - timedelta(hours=back):%Y%m%d%H}" for back in (12, 24)]
            wanted = {stn for stn in wanted if hours.get(stn, set()) & set(before)}
        return {stn for stn in wanted if f"{when:%Y%m%d%H}" not in hours.get(stn, ())}

    def due(self):
        """The day to read now, or None."""
        now = self.now
        last = now.replace(minute=0, second=0, microsecond=0)
        last -= timedelta(hours=last.hour % 6)
        age, day = now - last, f"{last:%Y%m%d}"
        special = last.hour not in obs.SONDE_HOURS
        if self.missing(last):
            gap = 3 if 5 * MINUTE <= age < 90 * MINUTE else 15 if 90 * MINUTE <= age < 240 * MINUTE else None
        else:       # a special ascent may come without one the day before
            gap = 10 if special and 15 * MINUTE <= age < 120 * MINUTE and f"{last:%Y%m%d%H}" not in self.hours() else None
        if gap and (day not in self.looked or now - self.looked[day] >= gap * MINUTE):
            return day
        # Days that were not read since they ended (yesterday, or all at first), newest first; one is tried once in a run.
        past = [f"{now - timedelta(days=back):%Y%m%d}" for back in range(1, KEEP_DAYS)]
        return next((day for day in past if day not in self.record["days"] and day not in self.looked), None)

    def hours(self):
        return {hour for rows in self.record["stations"].values() for hour in rows}

    # --- reading and writing -----------------------------------------------------------------
    def look(self, day):
        self.looked[day] = self.now
        ascents = obs.sonde_ascents(self.session, self.auth_key, day, emit=self.emit)
        if not ascents:
            return
        self.publish(day, obs.sonde_hours(ascents, day, synoptic=HOURS, wanted=LEVELS, late=LATE))
        if day >= f"{self.now - timedelta(days=HANDED_DAYS):%Y%m%d}":
            self.hand_over(day, obs.sonde_hours(ascents, day))

    def publish(self, day=None, hours=()):
        """Write the file when an ascent or a verdict of the verification is new."""
        old, hours = self.record, dict(hours)
        first = f"{self.now - timedelta(days=KEEP_DAYS - 1):%Y%m%d}"
        stations = {stn: {hour: levels for hour, levels in rows.items() if hour[:8] >= first} for stn, rows in old["stations"].items()}
        for hour, rows in hours.items():
            for stn, levels in rows.items():
                if int(stn) in sonde_check.STATIONS:
                    stations.setdefault(stn, {})[day + hour] = {level: [values.get(name) for name in FIELDS] for level, values in levels.items()}
        ordered = lambda rows: dict(sorted(rows.items()))
        new = {"stations": ordered({stn: ordered(rows) for stn, rows in stations.items() if rows}),
               "faults": self.faults(first), "days": sorted({name for name in (*old["days"], *([day] if day and day < f"{self.now:%Y%m%d}" else [])) if name >= first})}
        if all(new[name] == old.get(name) for name in new):
            return
        self.record = {"format": 1, "updated_at": self.now.isoformat(timespec="seconds"), "levels": list(LEVELS), "fields": list(FIELDS), **new}
        body = _pack(self.record)
        self.storage.put(KEY, body, cache_control=FRESH, content_type="application/gzip")
        newest = max(self.hours(), default=None)
        self.emit({"event": "guidance_sondes", "day": day, "newest": newest, "bytes": len(body),
                   "stations": sorted(stn for stn, rows in new["stations"].items() if newest in rows)})

    def faults(self, first):
        """What the verification found wrong, from its index (it judges an ascent against the forecasts)."""
        body = self.storage.get(r2_keys.VERIFY_INDEX)
        days = (json.loads(body) if body else {}).get("obs", {}).get("sonde", {})
        found = {}
        for day, entry in sorted(days.items()):
            for name, what in sorted((entry.get("faults") or {}).items()):
                hour, stn = name.split("/")
                if day >= first:
                    found.setdefault(day + hour, {})[stn] = what
        return found

    def hand_over(self, day, hours):
        key = r2_keys.VERIFY_OBS("sonde", day)
        old = _read(self.storage, key) or {}
        kept = old.get("hours", {})
        hours = {hour: {**kept.get(hour, {}), **hours.get(hour, {})} for hour in sorted({*kept, *hours})}
        if hours and (hours != kept or old.get("from") != "guidance"):
            value = {"format": 1, "date": day, "levels": list(obs.STANDARD_LEVELS), "from": "guidance", "hours": hours}
            self.storage.put(key, _pack(value), cache_control=FRESH, content_type="application/gzip")


class Watch:
    """``with Watch(...)``: looks for new ascents beside the work of the block and never costs it anything."""

    def __init__(self, storage, auth_key, *, emit=None, pause=30):
        self.storage, self.auth_key, self.pause = storage, auth_key, pause
        self.emit = emit or (lambda event: print(json.dumps(event, ensure_ascii=False), flush=True))
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name="sondes", daemon=True)

    def __enter__(self):
        if self.auth_key:
            self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(timeout=30)

    def run(self):
        sondes = None
        while True:
            try:
                sondes = sondes or Sondes(self.storage, requests.Session(), self.auth_key, emit=self.emit)
                day = sondes.due()
                if day:
                    sondes.look(day)
                elif not sondes.looked:
                    sondes.looked[""] = sondes.now
                    sondes.publish()    # only what the verification found since
            except Exception as error:
                self.emit({"event": "guidance_sondes_failed", "error": type(error).__name__, "detail": str(error)[:200]})
            if self.stop.wait(self.pause):
                return
