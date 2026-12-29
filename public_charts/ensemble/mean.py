"""The mean of the 51 AIFS-ENS members at the fields the weekly guidance and the verification read (12-29, user).

ECMWF publishes the members only, so this job averages them: ~21 GB a run, of which a box around Korea is kept, one
object of a few MB (r2_keys.ENSEMBLE_MEAN). meteogram/ensemble_mean.py reads it as it reads the other models' files.
The wind is the mean of the components, so its speed drops where the members disagree on the direction.
"""
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timezone
import io
import multiprocessing
import time

import numpy as np

from .. import policy, r2_keys
from . import fetch
from .daily import MODEL, candidate_cycles

SURFACE = ("2t", "2d", "10u", "10v", "msl", "tp")
UPPER = ("t925", "u925", "v925", "t850", "u850", "v850", "t700", "z500")
VERIFY_LAST = 240                       # the radiosonde verification: 12-hourly leads to here
MEMBERS = fetch.MEMBERS+1               # with the control
WORKERS, THREADS = 4, 12
# verify/upper.py's box, which holds the guidance's: rows of the 90N..90S grid, columns from 0E.
SOUTH, NORTH, WEST, EAST = 31.5, 40.5, 122.5, 134.0
BOX = slice(round((90-NORTH)*4), round((90-SOUTH)*4)+1), slice(round(WEST*4), round(EAST*4)+1)
# The bucket's four-day rule for charts/ removes it: the guidance has read it within hours.
CACHE = "public, max-age=300"


def verified(lead):
    return 0 < lead <= VERIFY_LAST and lead % 12 == 0


def sonde_fields(cycle):
    top = policy.top_level(cycle)
    return "q700", f"u{top}", f"v{top}"


def one_lead(cycle, lead):
    """({field: mean over BOX, south to north}, bytes received); rain in mm since the start."""
    wanted = SURFACE+UPPER+(sonde_fields(cycle) if verified(lead) else ())
    spans = {}
    for system in ("cf", "pf"):
        name = fetch.path(cycle, lead, system)
        for (field, _), span in fetch.index(name, wanted).items():
            spans.setdefault(field, []).append((name+".grib2", span))
    received, result = 0, {}
    with ThreadPoolExecutor(THREADS) as pool:
        waiting = {field: [pool.submit(fetch.get, *place) for place in spans.get(field, [])] for field in wanted}
        for field in wanted:
            if field == "tp" and lead == 0 and not waiting[field]:
                result[field] = np.zeros((BOX[0].stop-BOX[0].start, BOX[1].stop-BOX[1].start), "f4")
                continue
            if len(waiting[field]) != MEMBERS:
                raise fetch.NotReady(f"+{lead} h {field}: {len(waiting[field])} of {MEMBERS} members")
            total, units = 0.0, set()
            for future in waiting.pop(field):
                body = future.result()
                received += len(body)
                values, unit = fetch.decode(body)
                units.add(unit)
                total = total+values[BOX].astype("f8")
            if len(units) != 1:
                raise ValueError(f"{field} has mixed units")
            mean = total[::-1]/MEMBERS*(1000 if field == "tp" and units == {"m"} else 1)
            if not np.isfinite(mean).all():
                raise ValueError(f"+{lead} h {field} holds missing values")
            result[field] = mean.astype("f4")
    return result, received


def pack(cycle, leads, results):
    """One npz: {field: (lead, latitude, longitude)}; the sonde fields at ``sonde_leads`` only."""
    sondes = [lead for lead in leads if verified(lead)]
    arrays = {field: np.stack([results[lead][field] for lead in leads]) for field in SURFACE+UPPER}
    if sondes:
        arrays.update({field: np.stack([results[lead][field] for lead in sondes]) for field in sonde_fields(cycle)})
    body = io.BytesIO()
    np.savez_compressed(body, leads=np.array(leads, "i2"), sonde_leads=np.array(sondes, "i2"),
                        latitude=np.arange(round(SOUTH*4), round(NORTH*4)+1)/4,
                        longitude=np.arange(round(WEST*4), round(EAST*4)+1)/4, **arrays)
    return body.getvalue()


def run(storage, emit, *, now=None, cycle=None, leads=None, pool=None, clock=time.monotonic):
    """Averages the newest complete run unless it is stored already. Returns the exit status."""
    now, started = now or datetime.now(timezone.utc), clock()
    leads = list(leads or fetch.LEADS)
    for cycle in [cycle] if cycle else candidate_cycles(now):
        key = r2_keys.ENSEMBLE_MEAN(MODEL, cycle)
        if storage.get(key) is not None:
            emit({"event": "ensemble_mean_stored_already", "cycle": cycle})
            return 0
        try:
            fetch.complete(cycle)
        except fetch.NotReady as missing:
            emit({"event": "ensemble_waiting", "cycle": cycle, "detail": str(missing)})
            continue
        own = pool or ProcessPoolExecutor(WORKERS, mp_context=multiprocessing.get_context("spawn"))
        try:
            futures = {lead: own.submit(one_lead, cycle, lead) for lead in leads}
            results, received = {}, 0
            for lead, future in futures.items():
                results[lead], size = future.result()
                received += size
        finally:
            if pool is None:
                own.shutdown(cancel_futures=True)
        body = pack(cycle, leads, results)
        storage.put(key, body, cache_control=CACHE, content_type="application/octet-stream")
        emit({"event": "ensemble_mean", "cycle": cycle, "leads": len(leads), "bytes": len(body),
              "received_gb": round(received/1e9, 2), "seconds": round(clock()-started)})
        return 0
    return 0
