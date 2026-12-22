"""R2 staging of KMA APIHUB ECMWF gb1 files, written once by the ECMWF ingest job (12-19).

The ingest job (``meteogram/ecmwf_ingest.py``) downloads each 00/12 UTC Asia gb1 file as soon as KMA
publishes it, decodes it for both consumers and uploads the small results here, so the Meteogram
collector and the chart pipeline no longer download the same ~68 MB file:

* ``mg-{lead}``    the Meteogram decode (``ecmwf_kma.decode``) cut to ``CROP`` (meteogram and
                   sonde-verification boxes plus margin), float32.
* ``asia-{lead}``  the chart decode (``apihub_ecmwf.decode(..., "asia")``) for every lead the Korea
                   diagnostics read (``CHART_LEADS``), read back by ``apihub_ecmwf.Files`` before it
                   downloads.
* ``done.json``    which leads are staged, which the ingest gave up on, and a heartbeat. A consumer
                   that finds no object waits while the heartbeat is fresh and downloads itself
                   otherwise, so a dead ingest costs nothing but the old duplicate download. The
                   charts also stop waiting when no lead was staged for ``STALL_SECONDS``.
"""
from datetime import datetime, timezone
import io
import json
import time

import numpy as np
import requests

from . import r2_keys, r2_refusals

# South, north, west, east (deg): the sonde verification box (31.5-40.5N, 122.5-134E) with margin.
CROP = (31.0, 41.0, 122.0, 134.5)
# Leads whose chart decode (asia 0.1 deg Korea diagnostics) is staged: every native accumulation step
# (sources.native_steps: 3-hourly to 144 h, 6-hourly after), because the winter snow chain of a drawn
# 252-360 h lead walks all of them from 0 h. With only the 6-hourly leads from 96 h staged, the chart
# runner downloaded ~40 asia files (0-141 h, ~2.6 GB) one at a time before the first 252 h chart
# (12-20 00Z: 07:31-08:00 UTC, first chart 17:01 KST, later than the open data).
CHART_LEADS = frozenset(range(0, 145, 3)) | frozenset(range(150, 361, 6))
FRESH_SECONDS = 360
# A chart consumer stops waiting for a lead when the ingest has staged nothing for this long although
# its heartbeat is fresh (stuck on connection timeouts: 12-21 00Z it heartbeat for 55 min without a lead).
STALL_SECONDS = 300
IMMUTABLE = "public, max-age=31536000, immutable"
FRESH = "no-cache"
MAX_BYTES = 48 * 1024 * 1024


def lead_key(kind, cycle, lead):
    return r2_keys.STAGE_ECMWF_LEAD(cycle, kind, lead)


done_key = r2_keys.STAGE_ECMWF_DONE


def chart_lead(lead):
    return lead in CHART_LEADS


def _plain(value):
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(f"Not JSON serializable: {type(value).__name__}")


def crop(fields, box=CROP, dtype=np.float32):
    """{key: Decoded} -> the same fields cut to ``box`` (ascending axes) as ``dtype``."""
    from .sources import Decoded
    result = {}
    for key, field in fields.items():
        lat, lon = np.asarray(field.latitude), np.asarray(field.longitude)
        rows = np.flatnonzero((lat >= box[0] - 1e-6) & (lat <= box[1] + 1e-6))
        columns = np.flatnonzero((lon >= box[2] - 1e-6) & (lon <= box[3] + 1e-6))
        if len(rows) < 2 or len(columns) < 2:
            raise ValueError(f"{key} does not cover the staging box")
        result[key] = Decoded(np.ascontiguousarray(np.asarray(field.values)[np.ix_(rows, columns)], dtype=dtype),
                              lat[rows], lon[columns], dict(field.metadata))
    return result


def pack(fields, cycle, lead):
    arrays, meta = {}, {}
    for index, (key, field) in enumerate(fields.items()):
        arrays[f"v{index}"], arrays[f"a{index}"], arrays[f"o{index}"] = field.values, field.latitude, field.longitude
        meta[key] = {"i": index, "m": field.metadata}
    arrays["meta"] = np.frombuffer(json.dumps({"cycle": cycle, "lead": lead, "fields": meta},
                                              default=_plain).encode("utf-8"), dtype=np.uint8)
    stream = io.BytesIO()
    np.savez_compressed(stream, **arrays)
    return stream.getvalue()


def unpack(blob, cycle, lead):
    """{key: Decoded}; ValueError when the object is for another cycle or lead."""
    from .sources import Decoded
    with np.load(io.BytesIO(blob), allow_pickle=False) as archive:
        header = json.loads(bytes(archive["meta"]).decode("utf-8"))
        if header["cycle"] != cycle or header["lead"] != lead:
            raise ValueError("Staged object is for another lead")
        return {key: Decoded(archive[f"v{item['i']}"], archive[f"a{item['i']}"], archive[f"o{item['i']}"],
                             item["m"]) for key, item in header["fields"].items()}


def state_body(cycle, leads, failed, complete, now=None, progress=None):
    """``progress``: when the ingest last staged a lead of this cycle (None before the first)."""
    now = now or datetime.now(timezone.utc)
    record = {"cycle": cycle, "leads": sorted(leads), "failed": sorted(failed), "complete": bool(complete),
              "updated": now.isoformat(timespec="seconds")}
    if progress is not None:
        record["progress"] = progress.isoformat(timespec="seconds")
    return json.dumps(r2_refusals.mark(record), separators=(",", ":")).encode("utf-8")


class StageReader:
    """Reads staged leads through ``get(key) -> bytes | None``. A missing lead while the ingest is
    alive raises ``NotReady`` (wait for it); a dead, finished or giving-up ingest returns None.

    ``stall_seconds`` (the charts): also stop waiting when the ingest is alive but has staged nothing
    for that long, so a stuck ingest never holds the charts; the Meteogram keeps waiting (None), so it
    adds no direct APIHUB downloads next to the charts'."""

    def __init__(self, get, *, clock=time.time, state_ttl=15.0, stall_seconds=None):
        self.get, self.clock, self.state_ttl, self.stall_seconds = get, clock, state_ttl, stall_seconds
        self._state = {}

    def state(self, cycle):
        cached = self._state.get(cycle)
        if cached is not None and self.clock() - cached[0] < self.state_ttl:
            return cached[1]
        try:
            blob = self.get(done_key(cycle))
            state = json.loads(blob.decode("utf-8")) if blob else None
        except Exception:
            state = None
        self._state[cycle] = (self.clock(), state)
        return state

    def alive(self, cycle, lead):
        state = self.state(cycle)
        if not state or state.get("complete") or lead in state.get("failed", ()):
            return False
        try:
            updated = datetime.fromisoformat(state["updated"]).timestamp()
        except (KeyError, ValueError):
            return False
        if not 0 <= self.clock() - updated <= FRESH_SECONDS:
            return False
        if self.stall_seconds is not None and state.get("progress"):
            try:
                progress = datetime.fromisoformat(state["progress"]).timestamp()
            except ValueError:
                return False
            return self.clock() - progress <= self.stall_seconds
        return True

    def announced(self, cycle, lead):
        """True once the ingest has staged this lead, False while it is alive and has not, else None
        (no ingest, stuck, finished without the lead): the caller looks elsewhere."""
        state = self.state(cycle)
        if state and lead in state.get("leads", ()):
            return True
        return False if self.alive(cycle, lead) else None

    def fields(self, kind, cycle, lead):
        try:
            blob = self.get(lead_key(kind, cycle, lead))
            if blob:
                return unpack(blob, cycle, lead)
        except Exception:
            pass
        if self.alive(cycle, lead):
            from .sources import NotReady
            raise NotReady(f"ECMWF {cycle} +{lead}h is not staged yet")
        return None


def public_get(base_url, timeout=(5, 30)):
    """Anonymous GET of a staged object from the public R2 host (chart runners hold no stage client)."""
    def get(key):
        try:
            response = requests.get(base_url + key, timeout=timeout)
        except requests.RequestException:
            return None
        if response.status_code != 200 or len(response.content) > MAX_BYTES:
            return None
        return response.content
    return get
