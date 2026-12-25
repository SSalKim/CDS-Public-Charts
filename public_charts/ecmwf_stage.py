"""R2 staging of KMA APIHUB ECMWF gb1 files, written once by the ECMWF ingest job (12-19).

The ingest job (``meteogram/ecmwf_ingest.py``) downloads each 00/12 UTC Asia gb1 file as soon as KMA
publishes it, decodes it for both consumers and uploads the small results here, so the Meteogram
collector and the chart pipeline no longer download the same ~68 MB file:

* ``mg-{lead}``    the Meteogram decode (``ecmwf_kma.decode``) cut to ``CROP`` (meteogram and
                   sonde-verification boxes plus margin), float32.
* ``asia-{lead}``  the chart decode (``apihub_ecmwf.decode(..., "asia")``) for every lead the Korea
                   diagnostics read (``CHART_LEADS``), read back by ``apihub_ecmwf.Files`` before it
                   downloads.
* ``nhem-{lead}``  the chart decode of the 0.25 deg hemisphere file (166 MB) for ``NHEM_LEADS`` (12-22):
                   the chart runs downloaded it themselves, 18-22 times a cycle for 11 files, and on
                   12-22 00Z could not connect to APIHUB at all while the ingest could.
* ``isen-{lead}``  temperature and wind on every level plus surface pressure around Korea for the isentropic
                   charts (12-24, ``isentropic.stage_fields``), for ``isentropic_leads(cycle)``.
* ``done.json``    which leads are staged, which the ingest gave up on, and a heartbeat. A consumer
                   that finds no object waits while the heartbeat is fresh (it also beats inside a
                   download, 12-25) and downloads itself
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
# Hemisphere files of the self-made 252-360 h charts: each drawn lead and the one 12 h before it (the
# 12 h precipitation window).
NHEM_WINDOW = 12
NHEM_LEADS = tuple(range(240, 361, NHEM_WINDOW))
FRESH_SECONDS = 360
# A chart consumer stops waiting for a lead when the ingest has staged nothing for this long although
# its heartbeat is fresh (stuck on connection timeouts: 12-21 00Z it heartbeat for 55 min without a lead).
# Longer than one hand-over to another runner (~3 min to give up, 20-70 s to start, the first file), so the
# charts do not start the same downloads next to the new runner (300 s until 12-25).
STALL_SECONDS = 480
IMMUTABLE = "public, max-age=31536000, immutable"
FRESH = "no-cache"
MAX_BYTES = 48 * 1024 * 1024


def lead_key(kind, cycle, lead):
    return r2_keys.STAGE_ECMWF_LEAD(cycle, kind, lead)


done_key = r2_keys.STAGE_ECMWF_DONE


def isentropic_leads(cycle):
    from . import policy
    return policy.hours("ecmwf", cycle) if policy.isentropic_products("ecmwf", cycle) else ()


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


def state_body(cycle, leads, failed, complete, now=None, progress=None, nhem=None, nhem_failed=(), handovers=None,
               isen=None, isen_failed=()):
    """``progress``: when the ingest last staged a lead of this cycle (None before the first).
    ``nhem``: the staged hemisphere leads (None: an ingest that does not collect them).
    ``isen``: the staged isentropic inputs (None: a cycle without them).
    ``handovers``: {"count", "at"} of runs that left this cycle to another runner over failed or
    trickling connections since its last staged lead (ecmwf_ingest), or None; "level" is there
    while files come only with more time per request, for the next run."""
    now = now or datetime.now(timezone.utc)
    record = {"cycle": cycle, "leads": sorted(leads), "failed": sorted(failed), "complete": bool(complete),
              "updated": now.isoformat(timespec="seconds")}
    if handovers:
        record["handovers"] = dict(handovers)
    if progress is not None:
        record["progress"] = progress.isoformat(timespec="seconds")
    if nhem is not None:
        record["nhem"], record["nhem_failed"] = sorted(nhem), sorted(nhem_failed)
    if isen is not None:
        record["isen"], record["isen_failed"] = sorted(isen), sorted(isen_failed)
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

    def staged(self, kind, cycle, lead):
        """The ingest lists this file ("asia" or "nhem") as staged."""
        state = self.state(cycle) or {}
        return lead in (state.get("nhem" if kind == "nhem" else "leads") or ())

    def nhem_pending(self, cycle, lead):
        """The ingest collects this hemisphere lead and has neither staged it nor given it up."""
        state = self.state(cycle) or {}
        return (lead in NHEM_LEADS and state.get("nhem") is not None
                and lead not in state["nhem"] and lead not in state.get("nhem_failed", ()))

    def announced(self, cycle, lead):
        """True once the ingest has staged what a chart of this lead reads, False while it is alive and
        has not, else None (no ingest, stuck, finished without the lead): the caller looks elsewhere.
        A hemisphere file the ingest gave up does not hold the lead: the chart run downloads that one."""
        state = self.state(cycle)
        from . import policy
        hemisphere = () if policy.korea_staged("ecmwf", cycle, lead) else (lead - NHEM_WINDOW, lead)
        if state and lead in state.get("leads", ()) and not any(
                self.nhem_pending(cycle, needed) for needed in hemisphere):
            return True
        return False if self.alive(cycle, lead) else None

    def fields(self, kind, cycle, lead):
        try:
            blob = self.get(lead_key(kind, cycle, lead))
            if blob:
                return unpack(blob, cycle, lead)
        except Exception:
            pass
        if self.alive(cycle, lead) and (kind != "nhem" or self.nhem_pending(cycle, lead)):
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
