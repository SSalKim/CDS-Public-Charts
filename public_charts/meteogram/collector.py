"""Incremental meteogram collection: new leads of recent cycles -> grid file + station pack on R2.

Each run reads ``meteogram/index.json`` (the only state), fetches the leads each recent cycle still
lacks, rewrites that cycle's grid file and station pack under a new content revision, updates the
index, then deletes the replaced objects and cycles past the retention window.

A model with a finer grid that arrives later (``sources.upgrade_variant``; none since 12-18) is published from
its first grid, then collected again from the finer one; the finer grid is kept as a pending
``upgrade`` (grid file only) until it has at least as many leads, and then replaces the cycle.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
from itertools import zip_longest
import json
from pathlib import Path
import shutil
import time

import numpy as np

from .. import apihub_aux, r2_keys, r2_refusals, sources as base
from ..ai3h import LAST_HOUR, NotStaged
from .analysis import Analyses, of_blob, of_grid
from .grid import BOX, FIELD_NAMES, FIELDS, GridSeries, TIE_TOLERANCE_M, select_point
from .stations import inside
from . import sources as mg
from .kim_api import KimRefused

INDEX_KEY = r2_keys.METEOGRAM_INDEX
STATIONS_KEY = r2_keys.METEOGRAM_STATIONS
grid_key = r2_keys.METEOGRAM_GRID   # (model, cycle, rev)
pack_key = r2_keys.METEOGRAM_PACK   # (model, cycle, rev)
IMMUTABLE = "public, max-age=31536000, immutable"
FRESH = "no-cache"
KEEP_DAYS = 14
# Charts' staged GRIB fields (grib_stage) are kept this long after their cycle.
STAGE_KEEP_HOURS = 36
STAGE_CLEAN_WINDOW_HOURS = 36
LOOKBACK_HOURS = 30
# A lead filled before its pressure-level file arrived is completed later (12-21: GFS pgrb2 lagged
# sflux, 3-9 leads a cycle had no upper-air values), a few leads a pass, while the cycle is this young.
UPPER_REPAIR_HOURS = 18
# AIFS and AIGFS go back to 6-hourly leads when the charts have not interpolated this long after the usual
# arrival of the first file, though the source is there.
INTERPOLATION_WAIT_HOURS = 2.5
UPPER_REPAIR_PER_PASS = 6
# Tries per lead (kept in the grid header) that brought an answer without usable fields. A file that is not out yet
# and a source that cannot be reached are asked again every UPPER_REPAIR_SPACING_MINUTES for UPPER_REPAIR_HOURS
# without counting: KIM publishes its pressure levels after the surface, and 6 of 51 cycles gave up on them within
# 45 minutes, on 12-30 with tries spent while the runner could not connect to APIHUB.
UPPER_REPAIR_TRIES = 3
UPPER_REPAIR_SPACING_MINUTES = 15
WORKERS = 4
# Longest stretch one model/cycle may fill before the others get their turn (12-18: APIHUB ECMWF at
# ~60 s per lead used the whole 20-minute budget and starved ICON/UKMO/AIGFS/KIM).
SLICE_SECONDS = 240
# 12-19: a collect run stays for its whole budget and looks again for new leads this often when a
# pass found nothing, instead of exiting and waiting up to 10 minutes for the next dispatch.
POLL_SECONDS = 60
# A resident run visits a growing cycle again only this long after publishing it (12-22). Each
# publication writes about three R2 objects (grid, station pack, index), and sources that post a lead
# a minute were published 829 times a day, mostly one or two leads at a time.
PUBLISH_GAP_SECONDS = 180
# Stored cycles whose +0 h values are added to the model's analysis file in one idle turn (analysis.py). A new cycle
# adds its own; this fills the file the first time, or after a turn that failed.
ANALYSIS_BACKFILL = 6
# KIM 00/12 UTC with pressure levels (12-21): 187 leads x 18 fields on the 1/12 deg box is ~34 MB, past
# the old 32 MB. The file holds every lead and field slot whether filled or not, so denser pressure
# levels do not grow it. The viewer reads one point by Range, so the size does not reach the reader.
MAX_GRID_BYTES = 96 * 1024 * 1024
ATTRIBUTION = {"ecmwf": "Data Sourced from ECMWF (CC BY 4.0)", "aifs": "Data Sourced from ECMWF (CC BY 4.0)",
               "gfs": "Data Sourced from NOAA NCEP", "cmc": "Data Sourced from ECCC MSC",
               "icon": "Data sourced from DWD (CC BY 4.0)", "ukmo": "Data sourced from UK Met Office (CC BY-SA 4.0)",
               "aigfs": "Data Sourced from NOAA NCEP", "kim": "Data sourced from KMA (KIM)"}


class LocalStorage:
    """Dry-run storage: objects become files under ``root``. It refuses the names R2 would refuse."""

    def __init__(self, root):
        self.root = Path(root)
        self.writes = 0

    def put(self, key, body, *, cache_control, content_type, max_bytes=None):
        path = self.root / r2_keys.check(key, "put")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        self.writes += 1

    def get(self, key):
        path = self.root / key
        return path.read_bytes() if path.exists() else None

    def delete(self, key):
        (self.root / key).unlink(missing_ok=True)


class R2Storage:
    def __init__(self, client):
        self.client = client

    @property
    def writes(self):
        return self.client.writes

    def put(self, key, body, *, cache_control, content_type, max_bytes=MAX_GRID_BYTES):
        self.client.put(key, body, cache_control=cache_control, content_type=content_type, max_bytes=max_bytes)

    def get(self, key):
        return self.client.get(key, max_bytes=MAX_GRID_BYTES)

    def delete(self, key):
        self.client.delete(key)


def parse_cycle(cycle):
    return datetime.strptime(cycle, "%Y%m%d%H").replace(tzinfo=timezone.utc)


def candidate_cycles(model, now, lookback_hours=LOOKBACK_HOURS):
    """Recent cycles whose first file may exist, newest first."""
    earliest = now - timedelta(hours=lookback_hours)
    latest = now - timedelta(hours=mg.FIRST_FILE_DELAY_HOURS[model])
    current = latest.replace(minute=0, second=0, microsecond=0)
    result = []
    while current >= earliest:
        if current.hour in mg.CYCLE_HOURS[model]:
            result.append(current.strftime("%Y%m%d%H"))
        current -= timedelta(hours=1)
    return result


def load_json(storage, key):
    body = storage.get(key)
    return None if body is None else json.loads(body.decode("utf-8"))


def put_json(storage, key, value, cache_control):
    storage.put(key, json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                cache_control=cache_control, content_type="application/json")


def rounded(values, scale):
    digits = max(0, -int(np.floor(np.log10(scale))))
    return [None if not np.isfinite(value) else round(float(value), digits) for value in values]


def station_pack(grid, stations, tie_m):
    result = {}
    stored = [FIELDS[f] for f in grid.stored()]
    for station in stations:
        j, i, chosen = select_point(grid.latitude, grid.longitude, grid.terrain, grid.land,
                                    station["lat"], station["lon"], station.get("elevation_m"), tie_m=tie_m)
        series = grid.series(j, i)
        result[station["id"]] = {"grid": chosen, **{field["name"]: rounded(series[field["name"]], field["scale"])
                                                    for field in stored}}
    return {"format": 1, "model": grid.model, "cycle": grid.cycle, "leads": grid.leads, "filled": grid.filled(),
            "fields": [{"name": field["name"], "unit": field["unit"]} for field in stored],
            "extreme_start": grid.extreme_start, "tie_tolerance_m": tie_m, "attribution": grid.meta.get("attribution"), "stations": result}


def stations_rev(stations):
    """Short content hash of the station list a pack was built from."""
    text = json.dumps(stations, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:8]


class Collector:
    def __init__(self, storage, *, source_factory, now=None, deadline=None, workers=WORKERS, keep_days=KEEP_DAYS,
                 tie_m=TIE_TOLERANCE_M, emit=None, clock=time.monotonic, slice_seconds=SLICE_SECONDS,
                 poll_seconds=None, sleep=time.sleep, only_cycle=None):
        """``only_cycle``: work on this cycle alone, however old (one that was missed while its source was down)."""
        self.storage, self.source_factory = storage, source_factory
        self.only_cycle = only_cycle
        # A fixed ``now`` (tests) stays fixed; otherwise every pass reads the clock again.
        self.fixed_now = now
        self.now = now or datetime.now(timezone.utc)
        self.poll_seconds, self.sleep = poll_seconds, sleep
        self.grids, self.garbage, self.dirty = {}, [], False
        self.deadline, self.clock = deadline, clock
        self.workers, self.keep_days, self.tie_m = workers, keep_days, tie_m
        self.slice_seconds, self.sliced = slice_seconds, False
        self.unstaged = {}      # (model, cycle) -> first lead whose interpolation is missing (NotStaged)
        self.analyses, self.no_analysis = {}, set()      # model -> Analyses; (model, cycle) without +0 h
        self.published_at, self.backlog = {}, set()  # (model, cycle) -> clock; cut short with leads left
        self.emit = emit or (lambda event: print(json.dumps(event, ensure_ascii=False), flush=True))
        self.summary = {"published": [], "added_leads": 0, "errors": []}

    @property
    def stations_rev(self):
        return stations_rev(getattr(self, "stations", []))

    def expired(self):
        return self.deadline is not None and self.clock() >= self.deadline

    def run(self, models):
        index = load_json(self.storage, INDEX_KEY) or {"format": 1, "models": {}}
        self.saved = self.content(index)
        stations = load_json(self.storage, STATIONS_KEY)
        self.stations = [station for station in (stations or {}).get("stations", []) if inside(station, BOX)]
        if stations is None:
            self.emit({"event": "meteogram_stations_missing"})
        passes = 0
        try:
            while True:
                before = self.summary["added_leads"]
                self.work(index, models)
                passes += 1
                if self.poll_seconds is None or self.expired():
                    break
                if self.summary["added_leads"] == before:
                    if self.deadline is not None and self.clock() + self.poll_seconds >= self.deadline:
                        break
                    waited = self.clock()
                    while self.clock() - waited < self.poll_seconds and self.backfill_analysis(index, models):
                        pass
                    self.sleep(max(0, self.poll_seconds - (self.clock() - waited)))
                if self.fixed_now is None:
                    self.now = datetime.now(timezone.utc)
            self.retention(index)
            self.clean_stage(index)
        finally:
            # Saved even when a pass raised, so the leads already uploaded are not lost (12-18: six
            # runs crashed after collecting and published nothing). Not when only its time would change.
            if self.dirty or self.garbage or self.content(r2_refusals.mark(index)) != self.saved:
                self.save(index)
        self.summary["writes"] = self.storage.writes
        self.summary["passes"] = passes
        self.emit({"event": "meteogram_summary", **self.summary})
        return index

    def work(self, index, models):
        """One pass over every model's candidate cycles, newest tier first. The index is saved after
        each cycle that published, so the viewer sees a lead minutes before the run ends."""
        for tier in self.order(models):
            pending = tier
            while pending and not self.expired():
                again = False  # a cycle cut short by its time slice gets another turn after the others of the tier
                for model, cycle in pending:
                    if self.expired():
                        break
                    self.sliced = False
                    if self.held(model, cycle):
                        continue
                    self.cycle(index, model, cycle)
                    (self.backlog.add if self.sliced else self.backlog.discard)((model, cycle))
                    if self.dirty:
                        self.save(index)
                    again = again or self.sliced
                # The others too: they may have new leads by then (12-30: KIM took three slices in a row and
                # AIGFS and GFS, which arrived meanwhile, were not looked at for 11 minutes).
                pending = tier if again else []
            if self.expired():
                break

    def held(self, model, cycle):
        """True while a cycle this resident run just published gathers more leads: they are fetched and
        published together on the first visit after the gap. A single pass, a cycle cut short by its time
        slice (a backlog) and a new run never wait."""
        last = self.published_at.get((model, cycle))
        return (self.poll_seconds is not None and last is not None and (model, cycle) not in self.backlog
                and self.clock() - last < PUBLISH_GAP_SECONDS)

    @staticmethod
    def content(index):
        return json.dumps({key: value for key, value in index.items() if key != "updated_at"}, sort_keys=True)

    def save(self, index):
        """Write the index, then delete the objects it no longer names (never the other way round,
        so a reader never follows the index to a deleted grid)."""
        index.update(format=1, updated_at=self.now.isoformat(timespec="seconds"), box=BOX, stations=STATIONS_KEY)
        body = r2_refusals.mark(index)
        put_json(self.storage, INDEX_KEY, body, FRESH)
        self.saved, self.dirty = self.content(body), False
        garbage, self.garbage = self.garbage, []
        for key in garbage:
            self.delete(key)

    def order(self, models):
        """Tiers: every model's newest cycle first, then each model's next newest. A tier is worked
        (slice after slice) until done before the next one, so the newest cycles fill fastest while a
        backlog in one model cannot use up the time budget of the others."""
        if self.only_cycle:
            return [[(model, self.only_cycle) for model in models]]
        lists = [[(model, cycle) for cycle in candidate_cycles(model, self.now)] for model in models]
        return [[pair for pair in rank if pair is not None] for rank in zip_longest(*lists)]

    def cycle(self, index, model, cycle):
        cycles = index["models"].setdefault(model, {"cycles": {}})["cycles"]
        entry = cycles.get(cycle)
        upgrade = mg.upgrade_variant(model, cycle)
        if upgrade and entry and entry.get("variant") != upgrade and self.upgrade(cycles, entry, model, cycle, upgrade):
            return
        if entry and entry.get("stations_rev") != self.stations_rev and self.stations:
            self.repack(entry, model, cycle)
        if entry and entry.get("complete") and not (self.only_cycle and entry.get("upper_tries")):
            return      # a cycle asked for by name is opened again for the upper-air fields it gave up on
        variant = entry.get("variant") if entry else mg.base_variant(model, cycle)
        if variant == mg.KIM_FILES and mg.fallback_variant(model, cycle) is None:
            return      # the switch was turned off: no more of these files, also for a cycle begun with them
        source = self.source(model, variant)
        try:
            grid = self.load(entry and entry.get("grid"))
            if grid is None:
                try:
                    grid = self.new_grid(source, model, cycle, variant)
                except KimRefused:
                    variant = mg.fallback_variant(model, cycle)
                    if variant is None:
                        raise
                    self.close(source)
                    source = self.source(model, variant)
                    grid = self.new_grid(source, model, cycle, variant)
                if grid is None:
                    return
            if entry and entry.get("upper_tries"):
                # The index is written every run, the grid only when it changes: tries live there.
                grid.meta["upper_tries"] = dict(entry["upper_tries"])
            added = self.fill(source, grid)
            if self.interpolation_lost(grid):
                grid = self.six_hourly(grid)
                added = self.fill(source, grid) or added or grid.filled()   # published again: the leads changed
            added += self.repair_upper(source, grid)
        except Exception as error:  # one model's failure must not stop the others
            self.failed(model, cycle, error)
            return
        finally:
            self.close(source)
        if not added:
            tries = grid.meta.get("upper_tries")
            if entry and (entry.get("upper_tries") or None) != (tries or None):
                if tries:
                    entry["upper_tries"] = dict(tries)
                else:
                    entry.pop("upper_tries", None)
                self.dirty = True
            if entry and not entry.get("complete") and self.complete(grid, source):
                # Nothing left to repair (the cycle aged out): stop visiting it.
                entry["complete"] = True
                self.dirty = True
            return
        try:
            self.publish(cycles, entry, grid, upper=self.upper_pack(entry, grid, source), source=source)
        except Exception as error:  # one model's failure must not stop the others (12-21: KIM grid size)
            self.failed(model, cycle, error)
            return
        self.add_analysis(index["models"][model], model, {cycle: (grid.latitude, grid.longitude, of_grid(grid))})

    def upper_holes(self, grid, source):
        """Filled leads that still lack their pressure-level fields and may still get them."""
        if not hasattr(source, "upper_only"):
            return []
        if not self.only_cycle and self.now - parse_cycle(grid.cycle) > timedelta(hours=UPPER_REPAIR_HOURS):
            return []
        tries = grid.meta.get("upper_tries") or {}
        return [lead for lead in grid.filled() if mg.upper_wanted(grid.model, lead) and grid.upper_missing(lead)
                and (self.only_cycle or tries.get(str(lead), [0])[0] < UPPER_REPAIR_TRIES)]

    def repair_due(self, grid, lead):
        """At most one try per UPPER_REPAIR_SPACING_MINUTES (a run makes many passes)."""
        last = (grid.meta.get("upper_tries") or {}).get(str(lead))
        return last is None or self.now - datetime.fromisoformat(last[1]) >= timedelta(minutes=UPPER_REPAIR_SPACING_MINUTES)

    def complete(self, grid, source=None):
        return len(grid.filled()) == len(grid.leads) and not (source is not None and self.upper_holes(grid, source))

    def repair_upper(self, source, grid):
        """Add pressure-level fields to leads filled without them; returns the leads completed."""
        repaired = []
        for lead in [lead for lead in self.upper_holes(grid, source) if self.repair_due(grid, lead)][:UPPER_REPAIR_PER_PASS]:
            if self.expired():
                break
            tries = grid.meta.setdefault("upper_tries", {})
            counted, when = tries.get(str(lead), [0])[0], self.now.isoformat(timespec="seconds")
            tries[str(lead)] = [counted, when]
            try:
                fields = source.upper_only(grid.cycle, lead, grid.latitude, grid.longitude)
            except base.SourceDeferred:
                break       # the source does not answer: the other leads are asked in a later pass
            except base.NotReady:
                continue
            except Exception as error:  # keep the leads already added; retry next run
                tries[str(lead)] = [counted + 1, when]
                self.failed(grid.model, grid.cycle, error, lead=lead)
                continue
            if fields:
                grid.set_upper(lead, fields)
                tries.pop(str(lead), None)
                repaired.append(lead)
            else:
                tries[str(lead)] = [counted + 1, when]
        if not grid.meta.get("upper_tries", True):
            grid.meta.pop("upper_tries")
        if repaired:
            self.emit({"event": "meteogram_upper_repaired", "model": grid.model, "cycle": grid.cycle, "leads": repaired})
        return repaired

    def analysis(self, record, model):
        """The model's analysis file, read once a run; None before its first."""
        if model not in self.analyses:
            key = (record.get("analysis") or {}).get("key")
            blob = self.storage.get(key) if key else None
            try:
                self.analyses[model] = Analyses.decode(blob) if blob else None
            except ValueError:      # another layout: begun again from the cycles still stored
                self.analyses[model] = None
        return self.analyses[model]

    def add_analysis(self, record, model, columns):
        """Write the +0 h values of ``columns`` (cycle -> latitude, longitude, fields or None) into the model's analysis
        file if they are new. A failure costs the days before a forecast only: the next turn tries again."""
        try:
            known, changed = self.analysis(record, model), False
            for cycle, (latitude, longitude, fields) in sorted(columns.items(), reverse=True):
                if fields is None:
                    continue
                if known is None or not known.same_grid(latitude, longitude):
                    if known is not None and known.cycles and cycle < max(known.cycles):
                        self.no_analysis.add((model, cycle))     # an old cycle of a former grid
                        continue
                    known = Analyses(model, latitude, longitude)
                changed = known.set(cycle, fields) or changed
            if not changed:
                return
            known.forget((self.now - timedelta(days=self.keep_days)).strftime("%Y%m%d%H"))
            if not known.cycles:
                return
            blob = known.encode()
            key = r2_keys.METEOGRAM_ANALYSIS(model, hashlib.sha256(blob).hexdigest()[:12])
            self.storage.put(key, blob, cache_control=IMMUTABLE, content_type="application/octet-stream")
        except Exception as error:
            self.analyses.pop(model, None)
            self.failed(model, max(columns), error, lead="analysis")
            return
        self.analyses[model] = known
        old = (record.get("analysis") or {}).get("key")
        record["analysis"] = {"key": key, "cycles": len(known.cycles), "last": max(known.cycles)}
        self.dirty = True
        if old and old != key:
            self.drop(old)
        self.emit({"event": "meteogram_analysis", "model": model, "cycles": len(known.cycles), "bytes": len(blob)})

    def backfill_analysis(self, index, models):
        """Add stored cycles the analysis file of one model still lacks, newest first; False when there are none."""
        limit = self.now - timedelta(days=self.keep_days)
        for model in models:
            record = index["models"].get(model)
            if not record or self.only_cycle:
                continue
            try:
                known = self.analysis(record, model)
                have = known.cycles if known else ()
                todo = [cycle for cycle, entry in sorted(record["cycles"].items(), reverse=True)
                        if cycle not in have and (model, cycle) not in self.no_analysis and entry.get("filled")
                        and parse_cycle(cycle) >= limit][:ANALYSIS_BACKFILL]
                columns = {}
                for cycle in todo:
                    self.no_analysis.add((model, cycle))     # one try a run
                    blob = self.storage.get(record["cycles"][cycle]["grid"])
                    if blob:
                        columns[cycle] = of_blob(blob)
            except Exception as error:
                self.failed(model, None, error, lead="analysis")
                continue
            if todo:
                if columns:
                    self.add_analysis(record, model, columns)
                if self.dirty:
                    self.save(index)
                return True
        return False

    def upper_pack(self, entry, grid, source):
        """Upper-air verification pack from the fields the source kept while downloading (ECMWF
        APIHUB gb1 holds the pressure levels too); returns its key, the previous key, or None."""
        previous = (entry or {}).get("upper")
        collected = {lead: value for (cycle, lead), value in getattr(source, "upper", {}).items() if cycle == grid.cycle}
        if not collected:
            return previous
        from ..verify import upper
        try:
            pack = upper.merge_pack(self.storage.get(previous) if previous else None, grid.model, grid.cycle, collected,
                                    meta={"attribution": grid.meta.get("attribution"), "source": grid.meta.get("grid_note")})
        except Exception as error:  # the meteogram must not fail because of verification
            self.failed(grid.model, grid.cycle, error, lead="upper")
            return previous
        if pack is None:
            return previous
        blob = pack.encode()
        key = r2_keys.VERIFY_UPPER(grid.model, grid.cycle, hashlib.sha256(blob).hexdigest()[:12])
        self.storage.put(key, blob, cache_control=IMMUTABLE, content_type="application/gzip")
        self.emit({"event": "meteogram_upper", "model": grid.model, "cycle": grid.cycle,
                   "leads": sorted(collected), "filled": len(pack.filled()), "bytes": len(blob)})
        return key

    def upgrade(self, cycles, entry, model, cycle, variant):
        """Collect ``variant`` once it exists; True while it does (the first grid then stops)."""
        pending = entry.get("upgrade")
        source = self.source(model, variant)
        try:
            grid = self.load(pending and pending.get("grid"))
            if grid is None:
                grid = self.new_grid(source, model, cycle, variant)
                if grid is None:
                    return False
            added = self.fill(source, grid)
        except Exception as error:
            self.failed(model, cycle, error)
            return True
        finally:
            self.close(source)
        filled = grid.filled()
        if filled and len(filled) >= entry.get("filled", 0):
            self.publish(cycles, entry, grid)
            if pending:
                self.drop(pending.get("grid"))
            self.emit({"event": "meteogram_upgraded", "model": model, "cycle": cycle, "variant": variant,
                       "filled": len(filled)})
        elif added:
            blob = grid.encode()
            rev = hashlib.sha256(blob).hexdigest()[:12]
            key = grid_key(model, cycle, rev)
            self.storage.put(key, blob, cache_control=IMMUTABLE, content_type="application/octet-stream")
            entry["upgrade"] = {"variant": variant, "grid": key, "filled": len(filled),
                                "updated_at": self.now.isoformat(timespec="seconds")}
            self.dirty = True
            if pending and pending.get("grid") != key:
                self.drop(pending.get("grid"))
        return True

    def source(self, model, variant):
        return self.source_factory(model) if variant is None else self.source_factory(model, variant)

    @staticmethod
    def close(source):
        cleanup = getattr(source, "cleanup", None)
        if cleanup:
            cleanup()

    def load(self, key):
        """A grid by its key; kept in memory between passes so a waiting cycle is not read again."""
        if not key:
            return None
        if key in self.grids:
            return self.grids[key]
        blob = self.storage.get(key)
        grid = None if blob is None else GridSeries.decode(blob)
        if grid is not None:
            self.grids[key] = grid
        return grid

    def new_grid(self, source, model, cycle, variant):
        try:
            lat, lon, terrain, land, land_source = source.static(cycle)
        except base.NotReady as error:
            self.emit({"event": "meteogram_waiting", "model": model, "cycle": cycle, "lead": "static",
                       "variant": variant, "reason": str(error)[:120]})
            return None
        meta = {"land_source": land_source, "attribution": ATTRIBUTION[model], "grid_note": mg.grid_note(model, variant),
                "tie_tolerance_m": self.tie_m, "box": BOX}
        if variant:
            meta["variant"] = variant
        if model in mg.ESTIMATED:
            meta["estimated"] = list(mg.ESTIMATED[model])
        return GridSeries(model, cycle, lat, lon, mg.leads(model, cycle, variant), terrain, land, meta=meta)

    def failed(self, model, cycle, error, lead=None):
        record = {"model": model, "cycle": cycle, "lead": lead, "error": type(error).__name__,
                  "detail": str(error)[:200]}
        self.summary["errors"].append(record)
        self.emit({"event": "meteogram_failed", **record})

    def interpolation_lost(self, grid):
        """True when an interpolation (ai3h) whose source files have long been there never came: handed over by the
        charts to LAST_HOUR, computed by the guidance after it."""
        return ((grid.model, grid.cycle) in self.unstaged and self.now - parse_cycle(grid.cycle)
                > timedelta(hours=mg.FIRST_FILE_DELAY_HOURS[grid.model] + INTERPOLATION_WAIT_HOURS))

    def six_hourly(self, grid):
        """The grid with the leads the model publishes from the lost interpolation on: all of them when the charts'
        is missing, those after LAST_HOUR when the guidance's own is. A 6 h rain is the sum of its two halves; a lead
        without both is read again."""
        first = LAST_HOUR if self.unstaged[grid.model, grid.cycle] > LAST_HOUR else 0
        keep = [lead for lead in grid.leads if lead % 6 == 0 or lead <= first]
        at = {lead: k for k, lead in enumerate(grid.leads)}
        data = grid.data[:, [at[lead] for lead in keep]].copy()
        rain = FIELD_NAMES.index("precip")
        filled = set(grid.filled())
        for k, lead in enumerate(keep):
            if lead > first and lead % 6 == 0 and lead - 3 in at:
                data[rain, k] += grid.data[rain, at[lead - 3]]
                if lead - 3 not in filled:
                    data[:, k] = np.nan
        del self.unstaged[grid.model, grid.cycle]
        self.emit({"event": "meteogram_six_hourly", "model": grid.model, "cycle": grid.cycle, "after": first})
        return GridSeries(grid.model, grid.cycle, grid.latitude, grid.longitude, keep, grid.terrain, grid.land,
                          data=data, meta=grid.meta)

    def fill(self, source, grid):
        if hasattr(source, "follow"):
            source.follow(grid.leads)
        done = set(grid.filled())
        todo = [lead for lead in grid.leads if lead not in done]
        added = []
        stop = None if self.slice_seconds is None else self.clock() + self.slice_seconds
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for start in range(0, len(todo), self.workers):
                if self.expired():
                    break
                if stop is not None and self.clock() >= stop:
                    self.sliced = True
                    break
                batch = todo[start:start + self.workers]
                futures = [(lead, pool.submit(source.lead, grid.cycle, lead)) for lead in batch]
                waiting = False
                for lead, future in futures:
                    try:
                        fields = future.result()
                    except base.NotReady as error:
                        if isinstance(error, NotStaged):
                            self.unstaged.setdefault((grid.model, grid.cycle), lead)
                        if not waiting:
                            self.emit({"event": "meteogram_waiting", "model": grid.model, "cycle": grid.cycle,
                                       "lead": lead, "reason": str(error)[:120]})
                        waiting = True
                        continue
                    except Exception as error:  # keep the leads already added; retry next run
                        self.failed(grid.model, grid.cycle, error, lead=lead)
                        waiting = True
                        continue
                    grid.set_lead(lead, fields)
                    added.append(lead)
                if waiting:
                    break
        self.summary["added_leads"] += len(added)
        if added:
            self.emit({"event": "meteogram_leads", "model": grid.model, "cycle": grid.cycle, "added": added})
        return added

    def publish(self, cycles, entry, grid, upper=None, source=None):
        blob = grid.encode()
        rev = hashlib.sha256(blob).hexdigest()[:12]
        keys = {"grid": grid_key(grid.model, grid.cycle, rev),
                "stations": pack_key(grid.model, grid.cycle, f"{rev}-{self.stations_rev}")}
        upper = upper if upper is not None else (entry or {}).get("upper")
        if upper:
            keys["upper"] = upper
        self.storage.put(keys["grid"], blob, cache_control=IMMUTABLE, content_type="application/octet-stream")
        put_json(self.storage, keys["stations"], station_pack(grid, self.stations, self.tie_m), IMMUTABLE)
        filled = grid.filled()
        record = {"rev": rev, **keys, "leads": len(grid.leads), "filled": len(filled),
                  "last_lead": max(filled) if filled else None,
                  "complete": self.complete(grid, source), "bytes": len(blob),
                  "grid_note": grid.meta.get("grid_note"), "stations_rev": self.stations_rev,
                  "updated_at": self.now.isoformat(timespec="seconds")}
        for name in ("variant", "estimated", "upper_tries"):
            if grid.meta.get(name):
                record[name] = grid.meta[name]
        cycles[grid.cycle] = record
        self.dirty = True
        self.published_at[(grid.model, grid.cycle)] = self.clock()
        self.grids = {key: value for key, value in self.grids.items() if value is not grid}
        self.grids[keys["grid"]] = grid
        self.summary["published"].append({"model": grid.model, "cycle": grid.cycle, "filled": len(filled),
                                          "leads": len(grid.leads)})
        self.emit({"event": "meteogram_published", "model": grid.model, "cycle": grid.cycle, "rev": rev,
                   "filled": len(filled), "leads": len(grid.leads), "bytes": len(blob)})
        if entry:
            self.discard(entry, keep=keys)

    def repack(self, entry, model, cycle):
        """Rewrite a cycle's station pack after the station list changed (e.g. the list was uploaded
        after the first collection, 12-18); the grid file stays."""
        try:
            grid = self.load(entry.get("grid"))
            if grid is None:
                return
            key = pack_key(model, cycle, f"{entry['rev']}-{self.stations_rev}")
            put_json(self.storage, key, station_pack(grid, self.stations, self.tie_m), IMMUTABLE)
        except Exception as error:  # the next run tries again
            self.failed(model, cycle, error)
            return
        old = entry.get("stations")
        entry.update(stations=key, stations_rev=self.stations_rev)
        self.dirty = True
        if old and old != key:
            self.drop(old)
        self.emit({"event": "meteogram_repacked", "model": model, "cycle": cycle, "stations": len(self.stations)})

    def discard(self, entry, keep=None):
        for name in ("grid", "stations", "upper"):
            key = entry.get(name)
            if key and (keep is None or key != keep.get(name)):
                self.drop(key)
        pending = (entry.get("upgrade") or {}).get("grid")
        if pending and keep is None:
            self.drop(pending)

    def drop(self, key):
        """Delete ``key`` once the index that no longer names it has been saved."""
        if key:
            self.grids.pop(key, None)
            self.garbage.append(key)

    def delete(self, key):
        try:
            self.storage.delete(key)
        except Exception as error:
            self.emit({"event": "meteogram_delete_failed", "key": key, "error": type(error).__name__})

    def clean_stage(self, index):
        """Delete the charts' staged GRIB fields (grib_stage) of cycles older than STAGE_KEEP_HOURS, once
        per cycle (R2 deletes are free). Hours that were never staged are deleted as no-ops."""
        from .. import grib_stage
        limit = self.now - timedelta(hours=STAGE_KEEP_HOURS)
        # Older cycles were cleaned by an earlier run (or came before staging existed).
        oldest = limit - timedelta(hours=STAGE_CLEAN_WINDOW_HOURS)
        keys, records = [], []
        for model in (*mg.STAGED_MODELS, "ecmwf"):
            for cycle, record in (index["models"].get(model) or {}).get("cycles", {}).items():
                if record.get("stage_cleaned") or not oldest <= parse_cycle(cycle) < limit:
                    continue
                keys += [grib_stage.object_key(model, cycle, hour) for hour in range(0, 361, 3)]
                records.append(record)
        if not keys or self.expired():
            return
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(self.delete, keys))
        for record in records:
            record["stage_cleaned"] = True
        self.dirty = True
        self.emit({"event": "meteogram_stage_cleaned", "cycles": len(records)})

    def retention(self, index):
        limit = self.now - timedelta(days=self.keep_days)
        for model, record in index["models"].items():
            for cycle in [cycle for cycle in record["cycles"] if parse_cycle(cycle) < limit]:
                self.discard(record["cycles"].pop(cycle))
                self.emit({"event": "meteogram_expired", "model": model, "cycle": cycle})


def ingest_busy(storage):
    """A function: whether the ECMWF ingest is downloading from APIHUB, by its heartbeat on R2. The hub gives
    several downloads at once a fraction of the speed of one, and ECMWF goes first."""
    if storage is None:
        return None
    from ..ecmwf_stage import StageReader
    stage = StageReader(storage.get)
    return lambda: any(stage.alive(cycle, None) for cycle in candidate_cycles("ecmwf", datetime.now(timezone.utc))
                       if cycle[8:] in ("00", "12"))


def http_source_factory(work, storage=None):
    """Each model cycle gets its own byte cache, removed when the cycle is done."""
    reach = apihub_aux.Reach()      # for the whole run: KIM and ECMWF rest while APIHUB cannot be reached
    def factory(model, variant=None):
        if model == "kim":
            import os
            import requests
            from .kim_api import KimApi, KimApiSource
            session = requests.Session()
            if variant == mg.KIM_FILES:
                from .kim import KimFiles, KimSource
                source = KimSource(KimFiles(session, apihub_aux.pub_keys(), busy=ingest_busy(storage)))
            else:
                source = KimApiSource(KimApi(session, apihub_aux.small_keys(), reach=reach))
            source.cleanup = session.close
            return source
        root = Path(work) / f"grib-{model}-{time.monotonic_ns()}"
        if model == "ecmwf" and variant == "kma0p1":
            import os
            import requests
            from .ecmwf_kma import KmaEcmwfFiles, KmaEcmwfSource
            root.mkdir(parents=True, exist_ok=True)
            session = requests.Session()
            from ..verify.upper import leads as upper_leads
            files = KmaEcmwfFiles(session, apihub_aux.pub_keys(), str(root), reach=reach)
            stage = None
            if storage is not None and os.environ.get("ECMWF_STAGE") != "off":
                from ..ecmwf_stage import StageReader
                stage = StageReader(storage.get)
            source = KmaEcmwfSource(files, mg.MeteogramSource(model, base.HttpCache(root / "static"), "0p1"), stage)
            source.upper_leads = set(upper_leads("ecmwf"))

            def cleanup():
                session.close()
                shutil.rmtree(root, ignore_errors=True)
            source.cleanup = cleanup
            return source
        source = mg.MeteogramSource(model, base.HttpCache(root), variant)
        source.cleanup = lambda: shutil.rmtree(root, ignore_errors=True)
        return source
    return factory
