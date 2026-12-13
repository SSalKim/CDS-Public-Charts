"""Incremental meteogram collection: new leads of recent cycles -> grid file + station pack on R2.

Each run reads ``meteogram/index.json`` (the only state), fetches the leads each recent cycle still
lacks, rewrites that cycle's grid file and station pack under a new content revision, updates the
index, then deletes the replaced objects and cycles past the retention window.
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

from .. import sources as base
from .grid import BOX, FIELDS, GridSeries, TIE_TOLERANCE_M, select_point
from .stations import inside
from . import sources as mg

PREFIX = "meteogram/"
INDEX_KEY = PREFIX + "index.json"
STATIONS_KEY = PREFIX + "stations.json"
IMMUTABLE = "public, max-age=31536000, immutable"
FRESH = "no-cache"
KEEP_DAYS = 14
LOOKBACK_HOURS = 30
WORKERS = 4
MAX_GRID_BYTES = 32 * 1024 * 1024
ATTRIBUTION = {"ecmwf": "Data Sourced from ECMWF (CC BY 4.0)", "aifs": "Data Sourced from ECMWF (CC BY 4.0)",
               "gfs": "Data Sourced from NOAA NCEP", "cmc": "Data Sourced from ECCC MSC"}


class LocalStorage:
    """Dry-run storage: objects become files under ``root``."""

    def __init__(self, root):
        self.root = Path(root)
        self.writes = 0

    def put(self, key, body, *, cache_control, content_type):
        path = self.root / key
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

    def put(self, key, body, *, cache_control, content_type):
        self.client.put(key, body, cache_control=cache_control, content_type=content_type, max_bytes=MAX_GRID_BYTES)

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
    for station in stations:
        j, i, chosen = select_point(grid.latitude, grid.longitude, grid.terrain, grid.land,
                                    station["lat"], station["lon"], station.get("elevation_m"), tie_m=tie_m)
        series = grid.series(j, i)
        result[station["id"]] = {"grid": chosen, **{field["name"]: rounded(series[field["name"]], field["scale"])
                                                    for field in FIELDS}}
    return {"format": 1, "model": grid.model, "cycle": grid.cycle, "leads": grid.leads, "filled": grid.filled(),
            "fields": [{"name": field["name"], "unit": field["unit"]} for field in FIELDS],
            "tie_tolerance_m": tie_m, "attribution": grid.meta.get("attribution"), "stations": result}


def grid_key(model, cycle, rev):
    return f"{PREFIX}grid/{model}/{cycle}.{rev}.bin"


def pack_key(model, cycle, rev):
    return f"{PREFIX}station/{model}/{cycle}.{rev}.json"


class Collector:
    def __init__(self, storage, *, source_factory, now=None, deadline=None, workers=WORKERS, keep_days=KEEP_DAYS,
                 tie_m=TIE_TOLERANCE_M, emit=None, clock=time.monotonic):
        self.storage, self.source_factory = storage, source_factory
        self.now = now or datetime.now(timezone.utc)
        self.deadline, self.clock = deadline, clock
        self.workers, self.keep_days, self.tie_m = workers, keep_days, tie_m
        self.emit = emit or (lambda event: print(json.dumps(event, ensure_ascii=False), flush=True))
        self.summary = {"published": [], "added_leads": 0, "errors": []}

    def expired(self):
        return self.deadline is not None and self.clock() >= self.deadline

    def run(self, models):
        index = load_json(self.storage, INDEX_KEY) or {"format": 1, "models": {}}
        stations = load_json(self.storage, STATIONS_KEY)
        self.stations = [station for station in (stations or {}).get("stations", []) if inside(station, BOX)]
        if stations is None:
            self.emit({"event": "meteogram_stations_missing"})
        for model, cycle in self.order(models):
            if self.expired():
                break
            self.cycle(index, model, cycle)
        self.retention(index)
        index.update(format=1, updated_at=self.now.isoformat(timespec="seconds"), box=BOX, stations=STATIONS_KEY)
        put_json(self.storage, INDEX_KEY, index, FRESH)
        self.summary["writes"] = self.storage.writes
        self.emit({"event": "meteogram_summary", **self.summary})
        return index

    def order(self, models):
        """Each model's newest cycle first, then each model's next newest, so a backlog in one model
        cannot use up the time budget of the others."""
        lists = [[(model, cycle) for cycle in candidate_cycles(model, self.now)] for model in models]
        return [pair for rank in zip_longest(*lists) for pair in rank if pair is not None]

    def cycle(self, index, model, cycle):
        cycles = index["models"].setdefault(model, {"cycles": {}})["cycles"]
        entry = cycles.get(cycle)
        if entry and entry.get("complete"):
            return
        source = self.source_factory(model)
        try:
            grid = None
            if entry:
                blob = self.storage.get(entry["grid"])
                grid = None if blob is None else GridSeries.decode(blob)
            if grid is None:
                try:
                    lat, lon, terrain, land, land_source = source.static(cycle)
                except base.NotReady:
                    return
                grid = GridSeries(model, cycle, lat, lon, mg.leads(model, cycle), terrain, land,
                                  meta={"land_source": land_source, "attribution": ATTRIBUTION[model], "grid_note": mg.GRID_NOTE[model],
                                        "tie_tolerance_m": self.tie_m, "box": BOX})
            added = self.fill(source, grid)
        except Exception as error:  # one model's failure must not stop the others
            self.failed(model, cycle, error)
            return
        finally:
            cleanup = getattr(source, "cleanup", None)
            if cleanup:
                cleanup()
        if not added:
            return
        self.publish(cycles, entry, grid)

    def failed(self, model, cycle, error, lead=None):
        record = {"model": model, "cycle": cycle, "lead": lead, "error": type(error).__name__,
                  "detail": str(error)[:200]}
        self.summary["errors"].append(record)
        self.emit({"event": "meteogram_failed", **record})

    def fill(self, source, grid):
        done = set(grid.filled())
        todo = [lead for lead in grid.leads if lead not in done]
        added = []
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            for start in range(0, len(todo), self.workers):
                if self.expired():
                    break
                batch = todo[start:start + self.workers]
                futures = [(lead, pool.submit(source.lead, grid.cycle, lead)) for lead in batch]
                waiting = False
                for lead, future in futures:
                    try:
                        fields = future.result()
                    except base.NotReady:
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

    def publish(self, cycles, entry, grid):
        blob = grid.encode()
        rev = hashlib.sha256(blob).hexdigest()[:12]
        keys = {"grid": grid_key(grid.model, grid.cycle, rev), "stations": pack_key(grid.model, grid.cycle, rev)}
        self.storage.put(keys["grid"], blob, cache_control=IMMUTABLE, content_type="application/octet-stream")
        put_json(self.storage, keys["stations"], station_pack(grid, self.stations, self.tie_m), IMMUTABLE)
        filled = grid.filled()
        cycles[grid.cycle] = {"rev": rev, **keys, "leads": len(grid.leads), "filled": len(filled),
                              "last_lead": max(filled) if filled else None,
                              "complete": len(filled) == len(grid.leads), "bytes": len(blob),
                              "updated_at": self.now.isoformat(timespec="seconds")}
        self.summary["published"].append({"model": grid.model, "cycle": grid.cycle, "filled": len(filled),
                                          "leads": len(grid.leads)})
        self.emit({"event": "meteogram_published", "model": grid.model, "cycle": grid.cycle, "rev": rev,
                   "filled": len(filled), "leads": len(grid.leads), "bytes": len(blob)})
        if entry:
            self.discard(entry, keep=keys)

    def discard(self, entry, keep=None):
        for name in ("grid", "stations"):
            key = entry.get(name)
            if key and (keep is None or key != keep.get(name)):
                try:
                    self.storage.delete(key)
                except Exception as error:
                    self.emit({"event": "meteogram_delete_failed", "key": key, "error": type(error).__name__})

    def retention(self, index):
        limit = self.now - timedelta(days=self.keep_days)
        for model, record in index["models"].items():
            for cycle in [cycle for cycle in record["cycles"] if parse_cycle(cycle) < limit]:
                self.discard(record["cycles"].pop(cycle))
                self.emit({"event": "meteogram_expired", "model": model, "cycle": cycle})


def http_source_factory(work):
    """Each model cycle gets its own byte cache, removed when the cycle is done."""
    def factory(model):
        root = Path(work) / f"grib-{model}-{time.monotonic_ns()}"
        source = mg.MeteogramSource(model, base.HttpCache(root))
        source.cleanup = lambda: shutil.rmtree(root, ignore_errors=True)
        return source
    return factory
