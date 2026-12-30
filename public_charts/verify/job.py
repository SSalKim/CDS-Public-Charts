"""One verification pass: cut new upper-air packs, fetch observations, score init dates, summarize.

``verify/index.json`` is the only state. Each step is incremental and bounded by the time budget,
so a scheduled run can stop anywhere and the next one continues.
"""
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
from pathlib import Path
import shutil
import time

import numpy as np

from .. import policy, r2_keys, r2_refusals, sources as base
from ..meteogram import collector as mg, station_obs
from ..r2 import R2Error
from ..meteogram.sources import FIRST_FILE_DELAY_HOURS, MODELS as SURFACE_MODELS
from . import archive, obs, openmeteo, scores, sonde_check, station_scores, upper

INDEX_KEY = r2_keys.VERIFY_INDEX
SUMMARY_KEY = r2_keys.VERIFY_SUMMARY
STATIONS_KEY = r2_keys.VERIFY_STATIONS
stations_with_key = r2_keys.VERIFY_STATIONS_WITH   # (guest)
station_key = r2_keys.VERIFY_STATION               # (station)
sonde_key = r2_keys.VERIFY_SONDE                   # (station)
station_daily_key = r2_keys.VERIFY_STATION_DAILY   # (part, day)
day_key = r2_keys.VERIFY_OBS       # (kind, day)
daily_key = r2_keys.VERIFY_DAILY   # (day)
forecast_key = r2_keys.VERIFY_FORECAST   # (day)
dewpoint_key = r2_keys.VERIFY_DEWPOINT   # (model, cycle)
upper_key = r2_keys.VERIFY_UPPER   # (model, cycle, rev)
guest_key = r2_keys.STATE_GUEST_FORECAST   # (model, cycle); private bucket
guest_upper_key = r2_keys.STATE_GUEST_UPPER   # the same, written by weathernext_daily.py
KEEP_UPPER_DAYS = 14
UPPER_LOOKBACK_HOURS = 36
OBS_RECENT_DAYS = 2
SCORE_DAYS = 12  # 240 h leads end on day 11
SUMMARY_DAYS = 120
LEAD_WINDOW_DAYS = 30
# Models whose upper-air packs the meteogram collector cuts from its own downloads (12-21, user: no
# page fetches the same data twice). This job fills a cycle itself only when the meteogram has not
# covered it this many hours after the cycle (ICON and CMC files leave their servers within about a day).
METEOGRAM_UPPER = ("ecmwf", "gfs", "aifs", "aigfs", "cmc", "icon", "ukmo", "kim")
FALLBACK_HOURS = 24
FALLBACK_HOURS_BY_MODEL = {"icon": 14, "cmc": 18}
UPPER_RESERVE_S = 360
GUEST_SOURCE = "gcs"                 # meteogram/weathernext.py
GUEST_FIRST = timedelta(hours=6)     # no run is there earlier
FRESH = "no-cache"
IMMUTABLE = mg.IMMUTABLE


class ReadThroughStorage:
    """Dry run: writes and deletes stay local; reads fall back to ``remote`` (read-only) when the
    object was not written locally."""

    def __init__(self, local, remote=None):
        self.local, self.remote = local, remote
        self.deleted = set()

    @property
    def writes(self):
        return self.local.writes

    def put(self, key, body, *, cache_control, content_type):
        self.deleted.discard(key)
        self.local.put(key, body, cache_control=cache_control, content_type=content_type)

    def get(self, key):
        body = self.local.get(key)
        if body is None and self.remote is not None and key not in self.deleted:
            body = self.remote.get(key)
        return body

    def delete(self, key):
        self.deleted.add(key)
        self.local.delete(key)


class ReadOnlyStorage:
    """A dry run's view of the private bucket: reads it, writes nothing anywhere."""

    def __init__(self, remote):
        self.remote = remote

    def get(self, key):
        return self.remote.get(key)

    def put(self, key, body, *, cache_control, content_type):
        pass


def put_gz(storage, key, value, cache_control=FRESH):
    body = gzip.compress(obs.dumps(value).encode("utf-8"), compresslevel=6, mtime=0)
    storage.put(key, body, cache_control=cache_control, content_type="application/gzip")
    return hashlib.sha256(body).hexdigest()[:12]


def get_gz(storage, key):
    body = storage.get(key)
    return None if body is None else json.loads(gzip.decompress(body).decode("utf-8"))


class Verifier:
    def __init__(self, storage, *, session=None, auth_key="", work="/tmp/verify-work", now=None, deadline=None,
                 clock=time.monotonic, emit=None, upper_factory=None, max_dz=scores.MAX_DZ_M, private=None):
        """``private``: storage without a public address, for the guests' forecasts (None: they are not kept)."""
        self.storage, self.session, self.auth_key = storage, session, auth_key
        self.private = private
        self.work = Path(work)
        self.now = now or datetime.now(timezone.utc)
        self.deadline, self.clock = deadline, clock
        self.emit = emit or (lambda event: print(json.dumps(event, ensure_ascii=False), flush=True))
        self.upper_factory = upper_factory or self.http_upper
        self.max_dz = max_dz
        self.summary = {"upper_leads": 0, "obs_days": [], "scored": [], "errors": []}
        self.unreachable = False  # no hour of a day came back, so the other KMA calls are skipped (fetch_obs)
        self.no_answer = False    # ... because no request got an HTTP answer; another runner may get through
        self._json_cache = {}
        self._sonde_faults = {}   # of this run, for days whose verdict is not final yet
        self.past_packs = None   # (model, cycle) -> UpperPack or None, for the check of past soundings (``backfill``)

    def expired(self):
        return self.deadline is not None and self.clock() >= self.deadline

    def run(self, steps=("upper", "obs", "score", "summary"), upper_models=upper.MODELS, before=None):
        """``before(index)`` is called with the loaded index ahead of the steps (``backfill``)."""
        try:
            return self._run(steps, upper_models, before)
        except R2Error:
            # The index below is not reached (12-21 13:14Z, tastat): still publish what was refused,
            # on the stored index, for the stall alert.
            stored = mg.load_json(self.storage, INDEX_KEY)
            if stored and r2_refusals.mark(stored).get("refused"):
                mg.put_json(self.storage, INDEX_KEY, stored, FRESH)
            raise

    def _run(self, steps, upper_models, before=None):
        index = mg.load_json(self.storage, INDEX_KEY) or {"format": 1}
        for name in ("upper", "obs", "daily", "forecast"):
            index.setdefault(name, {})
        if before is not None:
            before(index)
        # Obs first (a few calls) and upper cutting with UPPER_RESERVE_S left for scoring: the first
        # dry run (12-18) spent the whole budget on upper packs and never scored.
        if "obs" in steps and not self.expired():
            self.fetch_obs(index)
            try:
                if not self.unreachable:
                    self.fetch_ta_stats(index)
            except Exception as error:  # the daily statistics must never cost the hourly ASOS index
                self.failed("obs", error, kind="tastat")
            self.fetch_station_obs()
        if "guests" in steps and not self.expired():
            try:
                self.fetch_guests(index)
            except Exception as error:  # a guest must never cost the others anything
                self.failed("guests", error)
        if "upper" in steps:
            deadline = self.deadline
            if deadline is not None:
                self.deadline = deadline - UPPER_RESERVE_S
            try:
                self.cut_upper(index, upper_models)
            finally:
                self.deadline = deadline
        if "score" in steps and not self.expired():
            self.score(index)
        if "summary" in steps:
            self.write_summary(index)
            try:
                self.write_stations(index)
            except Exception as error:  # the guidance's station note must not cost the index below
                self.failed("stations", error)
            try:
                self.write_station_summaries(index)
            except Exception as error:  # nor must the page's single stations
                self.failed("station_summaries", error)
        index.update(format=1, updated_at=self.now.isoformat(timespec="seconds"))
        mg.put_json(self.storage, INDEX_KEY, r2_refusals.mark(index), FRESH)
        self.summary["writes"] = self.storage.writes
        self.emit({"event": "verify_summary", **self.summary})
        return index

    def failed(self, step, error, **where):
        record = {"step": step, **where, "error": type(error).__name__, "detail": str(error)[:200]}
        self.summary["errors"].append(record)
        self.emit({"event": "verify_failed", **record})

    # --- guests ------------------------------------------------------------------------------
    def adopt_guests(self, index, cycles=None):
        """Note the runs meteogram/weathernext.py stored from Google's own bucket since (12-23, user). They replace
        an Open-Meteo pack of the same run; the days they belong to are scored again anyway. ``cycles``: other
        ones than the days the job scores (``backfill``)."""
        if self.private is None:
            return
        known = index.setdefault("guests", {}).setdefault(openmeteo.MODEL, {})
        today = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        if cycles is None:
            cycles = [(today - timedelta(days=back)).strftime("%Y%m%d") + hour
                      for back in range(SCORE_DAYS + 1) for hour in openmeteo.CYCLES]
        for cycle in cycles:
            if (known.get(cycle) or {}).get("source") == GUEST_SOURCE or self.now < datetime.strptime(
                    cycle, "%Y%m%d%H").replace(tzinfo=timezone.utc) + GUEST_FIRST:
                continue
            pack = get_gz(self.private, guest_key(openmeteo.MODEL, cycle))
            if pack and pack.get("source") == GUEST_SOURCE:
                known[cycle] = {"stations": len(pack["stations"]), "source": GUEST_SOURCE,
                                "fetched_at": self.now.isoformat(timespec="seconds")}

    def fetch_guests(self, index):
        """WeatherNext 3's newest 00/12 UTC run from Open-Meteo, once, unless Google's own bucket gave it earlier
        (``adopt_guests``). ``index["guests"]`` lists the stored cycles, no values.
        A dry run reads whichever run is the newest, to check the API and the private bucket."""
        self.adopt_guests(index)
        if self.session is None:
            return
        start, available = openmeteo.latest_run(self.session)
        cycle, known = start.strftime("%Y%m%d%H"), index.setdefault("guests", {}).setdefault(openmeteo.MODEL, {})
        dry = isinstance(self.private, ReadOnlyStorage)
        if not dry and (cycle[8:] not in openmeteo.CYCLES or cycle in known or self.now < available + openmeteo.SETTLED):
            return
        if self.private is not None and (pack := get_gz(self.private, guest_key(openmeteo.MODEL, cycle))):
            # Stored by a run that ended before it wrote the index.
            known[cycle] = {"stations": len(pack["stations"]), "fetched_at": self.now.isoformat(timespec="seconds")}
            return
        stations = self.stations()
        if not stations:
            return
        pack = openmeteo.fetch(self.session, stations, start)
        event = {"event": "verify_guest", "model": openmeteo.MODEL, "cycle": cycle, "stations": len(pack["stations"]),
                 "leads": len(pack["leads"]), "stored": self.private is not None and not dry}
        if self.private is not None:
            put_gz(self.private, guest_key(openmeteo.MODEL, cycle), pack, "private, no-store")
            known[cycle] = {"stations": len(pack["stations"]), "fetched_at": self.now.isoformat(timespec="seconds")}
        self.emit(event)

    def guest_packs(self, index, day):
        packs = {}
        for model, cycles in index.get("guests", {}).items():
            for hour in scores.CYCLES:
                if self.private is not None and day + hour in cycles:
                    try:
                        pack = get_gz(self.private, guest_key(model, day + hour))
                    except Exception as error:
                        self.failed("guests", error, day=day)
                        continue
                    if pack:
                        packs[model, day + hour] = pack
        return packs

    def guest_uppers(self, day):
        """{(guest, cycle): UpperPack} of the runs whose charts were drawn (00/12 UTC since 12-23)."""
        packs = {}
        for model in scores.GUESTS if self.private is not None else ():
            for hour in scores.CYCLES:
                try:
                    if blob := self.private.get(guest_upper_key(model, day + hour)):
                        packs[model, day + hour] = upper.UpperPack.decode(blob)
                except Exception as error:
                    self.failed("guests", error, day=day)
        return packs

    # --- upper-air packs ---------------------------------------------------------------------
    def http_upper(self, model):
        root = self.work / f"upper-{model}-{time.monotonic_ns()}"
        source = upper.UpperSource(model, base.HttpCache(root))
        source.cleanup = lambda: shutil.rmtree(root, ignore_errors=True)
        return source

    def upper_cycles(self, model):
        latest = self.now - timedelta(hours=FIRST_FILE_DELAY_HOURS.get(model, 4.0))
        current = latest.replace(minute=0, second=0, microsecond=0)
        result = []
        while current >= self.now - timedelta(hours=UPPER_LOOKBACK_HOURS):
            if current.hour in (0, 12):
                result.append(current.strftime("%Y%m%d%H"))
            current -= timedelta(hours=1)
        return result

    def meteogram_upper(self, model, cycle):
        """The upper-air pack the meteogram collector cut from the same downloads."""
        meteogram = self._meteogram_index()
        return ((meteogram.get("models", {}).get(model) or {}).get("cycles", {}).get(cycle) or {}).get("upper")

    def _meteogram_index(self):
        if "meteogram_index" not in self._json_cache:
            self._json_cache["meteogram_index"] = mg.load_json(self.storage, mg.INDEX_KEY) or {"models": {}}
        return self._json_cache["meteogram_index"]

    def cut_upper(self, index, models):
        for model in models:
            for cycle in self.upper_cycles(model):
                if self.expired():
                    return
                entry = index["upper"].setdefault(model, {}).get(cycle)
                if entry and entry.get("complete"):
                    continue
                # Upper air comes with the meteogram's downloads (ECMWF 00/12 UTC APIHUB gb1 since 12-18,
                # every model since 12-21); this job only fills a cycle the meteogram has not covered.
                wait = FALLBACK_HOURS_BY_MODEL.get(model, FALLBACK_HOURS)
                if model in METEOGRAM_UPPER and (self.meteogram_upper(model, cycle) or
                                                 self.now - scores.parse_cycle(cycle) < timedelta(hours=wait)):
                    continue
                self.upper_cycle(index, model, cycle, entry)
        limit = self.now - timedelta(days=KEEP_UPPER_DAYS)
        for model, cycles in index["upper"].items():
            for cycle in [cycle for cycle in cycles if scores.parse_cycle(cycle) < limit]:
                self.drop(cycles.pop(cycle).get("key"))

    def upper_cycle(self, index, model, cycle, entry):
        source = self.upper_factory(model)
        try:
            pack = None
            if entry and entry.get("key"):
                blob = self.storage.get(entry["key"])
                pack = upper.UpperPack.decode(blob) if blob else None
            added = []
            for lead in upper.leads(model):
                if pack is not None and lead in pack.filled():
                    continue
                if self.expired():
                    break
                try:
                    lat, lon, fields = source.lead(cycle, lead)
                except base.NotReady as error:
                    self.emit({"event": "verify_upper_waiting", "model": model, "cycle": cycle, "lead": lead,
                               "reason": str(error)[:120]})
                    break
                if pack is None:
                    pack = upper.UpperPack(model, cycle, lat, lon, upper.leads(model),
                                           meta={"attribution": mg.ATTRIBUTION.get(model)})
                pack.set_lead(lead, fields)
                added.append(lead)
        except Exception as error:  # one model's failure must not stop the others
            self.failed("upper", error, model=model, cycle=cycle)
            added = []
        finally:
            cleanup = getattr(source, "cleanup", None)
            if cleanup:
                cleanup()
        if not added:
            return
        blob = pack.encode()
        rev = hashlib.sha256(blob).hexdigest()[:12]
        key = upper_key(model, cycle, rev)
        self.storage.put(key, blob, cache_control=IMMUTABLE, content_type="application/gzip")
        filled = pack.filled()
        index["upper"][model][cycle] = {"key": key, "filled": len(filled), "leads": len(pack.leads),
                                        "complete": len(filled) == len(pack.leads), "bytes": len(blob)}
        if entry and entry.get("key") != key:
            self.drop(entry.get("key"))
        self.summary["upper_leads"] += len(added)
        self.emit({"event": "verify_upper", "model": model, "cycle": cycle, "added": added, "bytes": len(blob)})

    def drop(self, key):
        if key:
            try:
                self.storage.delete(key)
            except Exception as error:
                self.emit({"event": "verify_delete_failed", "key": key, "error": type(error).__name__})

    # --- observations ------------------------------------------------------------------------
    def fetch_obs(self, index):
        if not self.auth_key or self.session is None:
            self.emit({"event": "verify_obs_skipped", "reason": "no KMA_APIHUB_AUTH_KEY"})
            return
        today = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        recent = [(today - timedelta(days=back)).strftime("%Y%m%d") for back in range(OBS_RECENT_DAYS, -1, -1)]
        revs = {"asos": obs.ASOS_REV, "sonde": obs.SONDE_REV}
        outdated = {kind: {day for day, record in index["obs"].get(kind, {}).items() if record.get("rev") != rev}
                    for kind, rev in revs.items()}
        outdated["sonde"] &= set(recent)  # no older day has a forecast of the new levels
        past = self.past_asos(sorted(outdated["asos"] - set(recent)))
        for day in sorted({*recent, *(outdated["asos"] if past is None else past)}):
            back = (today - datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc)).days
            settled = self.now >= today - timedelta(days=back - 1) + timedelta(hours=3)
            for kind, fetch in (("asos", obs.asos_day), ("sonde", self.sonde_day)):
                record = index["obs"].setdefault(kind, {}).get(day)
                again = day in outdated[kind]
                if (record and record.get("complete") and not again) or (day not in recent and not again) or self.expired():
                    continue
                if kind == "sonde" and back == 0 and self.now.hour < 3:
                    continue
                try:
                    value = past[day] if kind == "asos" and past and day in past else \
                        fetch(self.session, self.auth_key, day, emit=self.emit)
                except obs.ObsError as error:
                    self.failed("obs", error, kind=kind, day=day)
                    continue
                count = len(value["hours"])
                if kind == "asos" and value.get("failed_hours"):
                    self.emit({"event": "verify_obs_incomplete", "kind": kind, "day": day,
                               "failed_hours": len(value["failed_hours"])})
                    if not count:
                        # Nothing came back at all: the host is unreachable from here, so the sonde and daily
                        # statistics calls and older days would only repeat the timeouts. The next run tries again.
                        self.unreachable = True
                        self.no_answer = bool(value.get("no_answer"))
                        self.emit({"event": "verify_obs_unreachable", "day": day})
                        return
                if kind == "asos" and not count:
                    continue
                if again and (value.get("failed_hours") or count < record.get("hours", 0)):
                    continue  # no hour of an outdated day may be kept or lost: the next run asks for the whole day again
                if value.get("failed_hours") and record:
                    # An hour that did not answer now keeps the values an earlier run stored (12-22 17:15 UTC: a
                    # run with timeouts dropped the 00 UTC hour). It stays in failed_hours and is asked again.
                    stored = (get_gz(self.storage, record["key"]) or {}).get("hours", {})
                    kept = {f"{hour:02}": stored[f"{hour:02}"] for hour in value["failed_hours"] if f"{hour:02}" in stored}
                    value["hours"] = dict(sorted({**value["hours"], **kept}.items()))
                    count = len(value["hours"])
                complete = settled and (kind == "sonde" or (count >= 24 and not value.get("failed_hours")))
                if value.get("from") != "guidance":   # else it is the stored file
                    put_gz(self.storage, day_key(kind, day), value)
                found = {"faults": record["faults"]} if kind == "sonde" and record and record.get("faults") else {}
                index["obs"][kind][day] = {**found, "key": day_key(kind, day), "hours": count, "complete": complete,
                                           "fetched_at": self.now.isoformat(timespec="seconds"),
                                           "rev": revs[kind]}
                self._json_cache.pop(day_key(kind, day), None)
                self.summary["obs_days"].append({"kind": kind, "day": day, "hours": count})

    def sonde_day(self, session, auth_key, day, *, emit=None):
        """The soundings the weekly guidance handed over (12-31, user: it reads them first, ``meteogram/sondes.py``);
        asked for here only when an hour is still not there three hours later."""
        value = get_gz(self.storage, day_key("sonde", day))
        if value and value.get("from") == "guidance":
            start = datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc)
            if all(f"{hour:02}" in value["hours"] for hour in obs.SONDE_HOURS if self.now >= start + timedelta(hours=hour + 3)):
                return value
        return obs.sonde_day(session, auth_key, day, emit=emit)

    def fetch_station_obs(self):
        """Every station's hourly reports for the weekly guidance (12-30, user). It has an index of its own, and nothing
        in it may cost this job anything."""
        if not self.auth_key or self.session is None or self.unreachable or self.expired():
            return
        try:
            station_obs.StationObs(self.storage, self.session, self.auth_key, now=self.now, emit=self.emit).run()
        except Exception as error:
            self.failed("obs", error, kind="stations")

    def past_asos(self, days):
        """{day: record} of outdated days, a week in one call (12-26, user: do not ask day by day); None for a single
        day, which the caller asks for itself. The days of a call that failed wait for the next run."""
        if len(days) < 2:
            return None
        chunks, found = [], {}
        for day in days:
            if not chunks or datetime.strptime(day, "%Y%m%d") - datetime.strptime(chunks[-1][0], "%Y%m%d") >= timedelta(
                    days=obs.ASOS_CHUNK_DAYS):
                chunks.append([])
            chunks[-1].append(day)
        for chunk in chunks:
            if self.expired():
                break
            try:
                records = obs.asos_days(self.session, self.auth_key, chunk[0], chunk[-1], emit=self.emit)
            except obs.ObsError as error:
                self.emit({"event": "verify_obs_past_failed", "from": chunk[0], "to": chunk[-1], "error": str(error)})
                break
            found.update({day: records[day] for day in chunk if day in records})
        return found

    def add_sondes(self, index, days):
        self.add_observations(index, "sonde", days)

    def add_observations(self, index, kind, days):
        """Store past days of observations ({day: value}, ``backfill``); a complete day of the same revision is kept."""
        rev = {"asos": obs.ASOS_REV, "sonde": obs.SONDE_REV}[kind]
        for day, value in days.items():
            record = index["obs"].setdefault(kind, {}).get(day)
            if record and record.get("rev") == rev and (kind == "sonde" or record.get("complete")):
                continue
            put_gz(self.storage, day_key(kind, day), value)
            index["obs"][kind][day] = {"key": day_key(kind, day), "hours": len(value["hours"]),
                                       "complete": kind == "sonde" or len(value["hours"]) == 24,
                                       "fetched_at": self.now.isoformat(timespec="seconds"), "rev": rev}
            self._json_cache.pop(day_key(kind, day), None)

    def add_upper(self, index, model, cycle, blob):
        """Store a past upper-air pack (``backfill``) unless this job has one of the cycle."""
        cycles = index["upper"].setdefault(model, {})
        if cycle in cycles:
            return
        pack = upper.UpperPack.decode(blob)
        key = upper_key(model, cycle, hashlib.sha256(blob).hexdigest()[:12])
        self.storage.put(key, blob, cache_control=IMMUTABLE, content_type="application/gzip")
        cycles[cycle] = {"key": key, "filled": len(pack.filled()), "leads": len(pack.leads), "complete": True, "bytes": len(blob)}

    def fetch_ta_stats(self, index):
        """Observed morning minimum / daytime maximum (sts_ta, 12-21 user) for the weekly guidance: one call
        for every recent KST day not yet settled; a day is settled 6 h after it ended (KST)."""
        if not self.auth_key or self.session is None or self.expired():
            return
        now_kst = self.now + obs.KST
        today = now_kst.replace(hour=0, minute=0, second=0, microsecond=0)
        records = index["obs"].setdefault("tastat", {})
        days = [(today - timedelta(days=back)).strftime("%Y%m%d") for back in range(OBS_RECENT_DAYS + 1, 0, -1)]
        wanted = [day for day in days if not (records.get(day) or {}).get("complete")]
        if not wanted:
            return
        try:
            stats = obs.ta_stats(self.session, self.auth_key, wanted[0], wanted[-1], emit=self.emit)
        except obs.ObsError as error:
            self.failed("obs", error, kind="tastat", day=wanted[0])
            return
        for day in wanted:
            stations = stats.get(day)
            if not stations:
                continue
            ended = datetime.strptime(day, "%Y%m%d") + timedelta(days=1)
            complete = now_kst.replace(tzinfo=None) >= ended + timedelta(hours=6)
            put_gz(self.storage, day_key("tastat", day), {"format": 1, "date": day, "tz": "KST",
                                                          "columns": list(obs.TA_STAT_COLUMNS), "stations": stations})
            records[day] = {"key": day_key("tastat", day), "stations": len(stations), "complete": complete,
                            "fetched_at": self.now.isoformat(timespec="seconds")}
            self.summary["obs_days"].append({"kind": "tastat", "day": day, "stations": len(stations)})

    def obs_files(self, index, kind, days):
        records = []
        for day in days:
            key = day_key(kind, day)
            if day not in index["obs"].get(kind, {}):
                continue
            if key not in self._json_cache:
                self._json_cache[key] = get_gz(self.storage, key)
            records.append(self._json_cache[key])
        return records

    # --- scores ------------------------------------------------------------------------------
    def stations(self):
        record = mg.load_json(self.storage, mg.STATIONS_KEY) or {}
        return {station["id"]: station for station in record.get("stations", [])}

    def add_dewpoint(self, index, model, cycle, value):
        """Score ``cycle`` with these 2 m dew points instead of its station pack's (``backfill_surface``)."""
        pack = self.station_packs(cycle[:8]).get((model, cycle))
        if pack is None:
            raise ValueError(f"no station pack of {model} {cycle}")
        moved = [name for name, own in pack["stations"].items() if (own["grid"]["lat"], own["grid"]["lon"]) != tuple(value["points"].get(name, ()))]
        if moved:
            raise ValueError(f"{model} {cycle}: {len(moved)} stations at another grid point")
        put_gz(self.storage, dewpoint_key(model, cycle), value)
        index.setdefault("dewpoint", {}).setdefault(model, {})[cycle] = {"rev": value["rev"]}

    @staticmethod
    def kim_dewpoints(cycle, pack):
        """KIM's 2 m dewpoints over water, in packs from before policy.KIM_DEWPOINT_CUTOVER."""
        if policy.kim_dewpoint_as_given(cycle):
            for own in pack["stations"].values():
                own["td2m"] = [td if None in (t, td) else round(float(upper.dewpoint_again("kim", t, td)), 2)
                               for t, td in zip(own["t2m"], own["td2m"])]
        return pack

    def station_packs(self, day, dewpoint=None):
        """``dewpoint``: the index's cycles whose dew points were estimated again; those replace the pack's."""
        meteogram = self._meteogram_index()
        packs = {}
        for model, record in meteogram.get("models", {}).items():
            for hour in scores.CYCLES:
                entry = (record.get("cycles") or {}).get(day + hour)
                if entry and entry.get("stations"):
                    pack = mg.load_json(self.storage, entry["stations"])
                    if pack and day + hour in (dewpoint or {}).get(model, {}):
                        again = get_gz(self.storage, dewpoint_key(model, day + hour))
                        for name, own in pack["stations"].items():
                            new = dict(zip(again["leads"], again["stations"].get(name, ())))
                            own["td2m"] = [new.get(lead, old) for lead, old in zip(pack["leads"], own["td2m"])]
                    if pack:
                        packs[model, day + hour] = self.kim_dewpoints(day + hour, pack) if model == "kim" else pack
        return packs

    def upper_packs(self, index, day):
        packs = {(model, day + hour): self.upper_pack(index, model, day + hour)
                 for model in sorted(set(index["upper"]) | set(METEOGRAM_UPPER)) for hour in scores.CYCLES}
        return {key: pack for key, pack in packs.items() if pack is not None}

    def upper_pack(self, index, model, cycle):
        """Own pack, and for ECMWF the meteogram's APIHUB pack (preferred unless it has fewer leads)."""
        candidates = []
        for key in (self.meteogram_upper(model, cycle) if model in METEOGRAM_UPPER else None,
                    (index["upper"].get(model, {}).get(cycle) or {}).get("key")):
            blob = self.storage.get(key) if key else None
            if blob:
                candidates.append(upper.UpperPack.decode(blob))
        return max(candidates, key=lambda pack: np.isfinite(pack.data).any(axis=(2, 3)).sum()) if candidates else None

    def sondes(self, index, days, past=None):
        """The soundings of ``days`` as they are scored (``sonde_check``). The faults of a complete day are kept in the
        index. ``past(model, cycle)``: a pack from elsewhere (``backfill``) or None."""
        files = {day: self.obs_files(index, "sonde", [day]) for day in days}
        lookup = obs.sonde_lookup([record for found in files.values() for record in found])
        result, packs = {}, {}

        def pack(model, cycle):
            if (model, cycle) not in packs:
                packs[model, cycle] = (past(model, cycle) if past else None) or self.upper_pack(index, model, cycle)
            return packs[model, cycle]
        for day in days:
            entry = index["obs"].get("sonde", {}).get(day)
            own = {key: levels for key, levels in lookup.items() if key[0].strftime("%Y%m%d") == day}
            if not own:
                continue
            found = entry.get("faults") if entry.get("check") == sonde_check.REVISION else self._sonde_faults.get(day)
            if found is None:
                found, enough = {}, True
                for when in sorted({when for when, _ in own}):
                    cycles = [(when - timedelta(hours=lead), lead) for lead in sonde_check.LEADS]
                    forecasts = [(value, lead) for start, lead in cycles for model in sorted(set(upper.MODELS))
                                 if (value := pack(model, start.strftime("%Y%m%d%H"))) is not None and lead in value.leads]
                    enough = enough and len(forecasts) >= sonde_check.MIN_FORECASTS
                    for (_, stn), levels in ((key, levels) for key, levels in own.items() if key[0] == when):
                        if wrong := sonde_check.faults(levels, forecasts, policy.top_level(when.strftime("%Y%m%d%H"))):
                            found[f"{when:%H}/{stn}"] = wrong
                for key in [key for key in packs if key[1] < (when - timedelta(hours=24)).strftime("%Y%m%d%H")]:
                    del packs[key]
                self.emit({"event": "verify_sonde_check", "day": day, "ascents": len(own), "faults": found, "enough": enough})
                self._sonde_faults[day] = found
                entry["faults"] = found   # the weekly guidance leaves them out too, also before the verdict is final
                if enough and entry.get("complete"):
                    entry["check"] = sonde_check.REVISION
            for (when, stn), levels in own.items():
                wrong = found.get(f"{when:%H}/{stn}")
                result[when, stn] = sonde_check.cleaned(levels, wrong) if wrong else levels
        return result

    def archive(self, index, day, packs, stations):
        """Keep the station forecasts (``archive``) before their packs expire; rewritten only when a pack
        changed, and never with fewer cycles than the stored file (a pack that could not be read now)."""
        cycles = self._meteogram_index().get("models", {})
        keys = sorted(cycles[model]["cycles"][cycle]["stations"] for model, cycle in packs)
        keys += sorted(f"{model} {cycle} {own[cycle]['rev']}" for model, own in index.get("dewpoint", {}).items()
                       for cycle in own if (model, cycle) in packs)
        keys += sorted(f"kim {cycle} over water" for model, cycle in packs if model == "kim" and policy.kim_dewpoint_as_given(cycle))
        digest = hashlib.sha256("\n".join(keys).encode()).hexdigest()[:12]
        done = index["forecast"].get(day) or {}
        if not packs or done.get("packs") == digest or done.get("cycles", 0) > len(packs):
            return
        put_gz(self.storage, forecast_key(day), archive.build(day, packs, stations))
        index["forecast"][day] = {"key": forecast_key(day), "packs": digest, "cycles": len(packs)}
        self.emit({"event": "verify_forecast", "day": day, "cycles": len(packs)})

    def score(self, index):
        today = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        for back in range(SCORE_DAYS, 0, -1):
            if self.expired():
                return
            day = (today - timedelta(days=back)).strftime("%Y%m%d")
            if (index["daily"].get(day) or {}).get("final"):
                continue
            # Final once the last 240 h lead and its obs are in and the packs are about to expire.
            self.score_day(index, day, final=back >= SCORE_DAYS)

    def score_day(self, index, day, *, final, uppers=None, packs=None, lacking=None):
        """Score one init date from the stored packs. ``uppers``: upper-air packs to use instead (``backfill``); the day
        then keeps the surface scores it has. ``packs``: station packs, likewise.
        ``lacking``: {variable: leads} no archive holds, which the day is ranked without."""
        stations = self.stations()
        positions = {station["stn"]: (station["lat"], station["lon"]) for station in stations.values()}
        start = datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc)
        done = index["daily"].get(day)
        obs_days = [(start + timedelta(days=n)).strftime("%Y%m%d") for n in range(0, SCORE_DAYS)]
        try:
            kept = "upper" if packs is not None else "surface" if uppers is not None else None
            before = get_gz(self.storage, daily_key(day)) if kept and done else None
            if kept:
                packs, uppers = packs or {}, uppers or {}
            else:
                packs = self.station_packs(day, index.get("dewpoint", {}))
                uppers = self.upper_packs(index, day)
                if not packs and not uppers:
                    return
                self.archive(index, day, packs, stations)
            sums = scores.Sums(stations=stations, sondes=sonde_check.STATION_IDS.values())
            guests = self.guest_packs(index, day) if packs else {}
            scores.surface_scores(sums, {**packs, **guests}, stations,
                                  obs.asos_lookup(self.obs_files(index, "asos", obs_days)), max_dz=self.max_dz, now=self.now)
            scores.upper_scores(sums, {**uppers, **(self.guest_uppers(day) if uppers else {})},
                                self.sondes(index, obs_days, self.past_packs) if uppers else {}, positions, now=self.now)
        except Exception as error:
            self.failed("score", error, day=day)
            return
        models = sorted({model for model, _ in packs} | {model for model, _ in uppers})
        record = scores.daily_record(day, sums, models, generated_at=self.now.isoformat(timespec="seconds"))
        if lacking:
            for part in (record, *record.get("guests", {}).values()):
                part["lacking"] = lacking
        if before:
            record = scores.with_group(record, before, "upper") if kept == "upper" else {
                **scores.with_group(before, record, "upper"), "generated_at": record["generated_at"]}
            models = record["models"]
        digest = hashlib.sha256(obs.dumps({**record, "generated_at": None}).encode()).hexdigest()[:12]
        # A day scored before every station got its own scores (12-30, user; the side panel's before) is written again.
        held = bool(done) and (not packs or (bool(done.get("station_days")) and done.get("stations") == len(stations))) and (not uppers or bool(done.get("sonde_days")))
        if held and done.get("digest") == digest:
            done["final"] = final
            return
        put_gz(self.storage, daily_key(day), record)
        self._json_cache[daily_key(day)] = record
        parts = {name: done[name] for name in ("station_days", "stations", "sonde_days") if before and done.get(name)}   # of the kept group
        for given, name, prefix, own, group, of in ((packs, "station_days", "", sums.stations, "surface", SURFACE_MODELS),
                                                    (uppers, "sonde_days", "sonde-", sums.sondes, "upper", upper.MODELS)):
            if given:
                for part, values in zip(("rank", "lead"), scores.station_parts(record, own, list(of), group)):
                    put_gz(self.storage, station_daily_key(prefix + part, day), {"format": 1, "date": day, "stations": values})
                parts[name] = ["rank", "lead"]
        if packs:
            parts["stations"] = len(stations)
        index["daily"][day] = {"key": daily_key(day), "digest": digest, "final": final, "models": models, **parts}
        self.summary["scored"].append(day)
        self.emit({"event": "verify_daily", "day": day, "models": models, "final": final})

    # --- summary -----------------------------------------------------------------------------
    def write_summary(self, index):
        groups = {"surface": list(SURFACE_MODELS), "upper": list(upper.MODELS)}
        today = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        days, recent, loaded = [], [], []
        for day in sorted(index["daily"]):
            age = (today - datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc)).days
            if age > SUMMARY_DAYS:
                continue
            key = daily_key(day)
            if key not in self._json_cache:
                self._json_cache[key] = get_gz(self.storage, key)
            record = self._json_cache[key]
            if not record:
                continue
            present = {group: [model for model in models if model in record.get("models", [])]
                       for group, models in groups.items()}
            # A model that has no data for the day at all keeps the day from being ranked.
            days.append({**scores.summarize_day(record, groups), "models": record.get("models", []),
                         "final": index["daily"][day].get("final", False),
                         "missing": sorted(set(groups["surface"]) - set(present["surface"]))})
            with_guests = {guest: scores.summarize_day(sums, {group: [*models, guest] for group, models in groups.items()})
                           for guest, sums in record.get("guests", {}).items()}
            if with_guests:
                days[-1]["guests"] = {guest: {name: found[name] for name in ("sums", "contingency", "ranked")}
                                      for guest, found in with_guests.items()}
            loaded.append(record)
            if age <= LEAD_WINDOW_DAYS:
                recent.append(record)
        summary = {"format": 1, "updated_at": self.now.isoformat(timespec="seconds"),
                   "models": list(SURFACE_MODELS), "upper_models": list(upper.MODELS),
                   "variables": scores.VARIABLES, "thresholds": list(scores.THRESHOLDS),
                   "rules": {"lapse_rate_k_per_m": scores.LAPSE_RATE, "max_dz_m": self.max_dz,
                             "day_leads": list(scores.RANK_LEADS), "cycles": list(scores.CYCLES),
                             "common_sample": True, "max_leads": scores.MODEL_MAX_LEAD,
                             "surface_point": "meteogram grid-point rule (KMA)", "upper_point": "bilinear at sonde position"},
                   "days": days,
                   "leads": {"days": LEAD_WINDOW_DAYS, "sums": scores.lead_sums(recent),
                             "contingency": scores.lead_sums(recent, table=True)}}
        oldest = (today - timedelta(days=SUMMARY_DAYS)).strftime("%Y%m%d")
        def trend(name, records):
            """Months that lie wholly in the loaded days are summed again, the older ones stay as they were."""
            kept = index.setdefault("months", {}).setdefault(name, {})
            kept.update({month: values for month, values in scores.month_sums(records).items() if month + "01" >= oldest or month not in kept})
            return dict(sorted(kept.items()))
        summary["months"] = trend("all", loaded)
        # The guests' forecasts wait in private storage; from the first collected cycle on, the page names them.
        for guest, cycles in index.get("guests", {}).items():
            own = [record["guests"][guest] for record in recent if guest in record.get("guests", {})]
            if cycles:
                summary.setdefault("guests", {})[guest] = {
                    "from": min(cycles)[:8], "attribution": openmeteo.ATTRIBUTION, "elevation_corrected": False,
                    "leads": {"sums": scores.lead_sums(own), "contingency": scores.lead_sums(own, table=True)},
                    "months": trend(guest, [record["guests"][guest] for record in loaded if guest in record.get("guests", {})])}
        mg.put_json(self.storage, SUMMARY_KEY, summary, FRESH)

    def write_stations(self, index):
        """The guidance's "which model has fitted this station" file (``station_scores``)."""
        stations = [station for station in self.stations().values() if station.get("panel") is not False]
        first = self.now - timedelta(days=station_scores.WINDOW_DAYS + 11)  # the last group ends on day 11
        days = [day for day in sorted(index["forecast"]) if day >= first.strftime("%Y%m%d")]
        if not days or not stations:
            return
        observed = station_scores.Observations([station["stn"] for station in stations])
        for kind, add in (("asos", observed.add_hours), ("tastat", observed.add_day)):
            for day in sorted(index["obs"].get(kind, {})):
                if day < days[0]:
                    continue
                record = self._json_cache.get(day_key(kind, day)) or get_gz(self.storage, day_key(kind, day))
                if record:
                    add(record)
        records = [record for day in days if (record := get_gz(self.storage, forecast_key(day)))]
        mg.put_json(self.storage, STATIONS_KEY, station_scores.build(
            records, observed, stations, generated_at=self.now.isoformat(timespec="seconds")), FRESH)
        for guest, cycles in index.get("guests", {}).items():
            if self.private is None or not cycles:
                continue
            joined = []
            for record in records:
                packs = self.guest_packs({"guests": {guest: cycles}}, record["date"])
                if packs:
                    joined.append(station_scores.with_guest(record, guest, {cycle[8:]: pack for (_, cycle), pack in packs.items()}))
            mg.put_json(self.storage, stations_with_key(guest), station_scores.build(
                joined, observed, stations, generated_at=self.now.isoformat(timespec="seconds"), guest=guest), FRESH)

    def write_station_summaries(self, index):
        """``verify/station/{id}.json`` (surface) and ``verify/sonde/{id}.json`` (upper air) for the page (12-26, user:
        rankings per station): the ``days``, ``leads`` and ``guests`` of the summary for one station. A file is
        written only when its scores changed. The lead parts are deleted once their day has left the lead-time curves."""
        self._station_summaries(index, sonde=False)
        self._station_summaries(index, sonde=True)

    def _station_summaries(self, index, *, sonde):
        name, prefix, files, models = (("sonde_days", "sonde-", "sonde_files", upper.MODELS) if sonde else
                                       ("station_days", "", "station_files", SURFACE_MODELS))
        today = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        days, leads = {}, {}
        for day in sorted(index["daily"]):
            entry = index["daily"][day]
            parts = entry.get(name) or []
            age = (today - datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc)).days
            if "lead" in parts and age > LEAD_WINDOW_DAYS:
                self.drop(station_daily_key(prefix + "lead", day))
                parts = entry[name] = [part for part in parts if part != "lead"]
            if age > SUMMARY_DAYS:
                continue
            missing = sorted(set(models) - set(entry.get("models", [])))
            for part, target in (("rank", days), ("lead", leads)):
                record = get_gz(self.storage, station_daily_key(prefix + part, day)) if part in parts else None
                for station, values in (record or {}).get("stations", {}).items():
                    target.setdefault(station, []).append(
                        {"date": day, "missing": missing, **values} if part == "rank" else values)
        written = index.setdefault(files, {})
        for station, found in days.items():
            def curves(records):
                return {"sums": scores.lead_sums(records), "contingency": scores.lead_sums(records, table=True)}
            own = leads.get(station, [])
            value = {"format": 1, "station": station, "days": found, "leads": {"days": LEAD_WINDOW_DAYS, **curves(own)}}
            guests = {guest for record in own for guest in record.get("guests", {})}
            if guests:
                value["guests"] = {guest: {"leads": curves([record["guests"][guest] for record in own if guest in record.get("guests", {})])}
                                   for guest in sorted(guests)}
            digest = hashlib.sha256(obs.dumps(value).encode()).hexdigest()[:12]
            if written.get(station) != digest:
                mg.put_json(self.storage, sonde_key(station) if sonde else station_key(station),
                            {**value, "updated_at": self.now.isoformat(timespec="seconds")}, FRESH)
                written[station] = digest
