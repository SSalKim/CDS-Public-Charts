"""One lead of ECMWF AIFS-ENS from the open data, reduced to what the charts need: raw/{lead}.npz.

A lead is ~220 MB of GRIB (51 members and AIFS-Single, eight fields) and becomes ~75 MB. The mirrors hold the same
files under the same names; a failed request goes on with the next one.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import threading
import time

import numpy as np
import requests

from . import mid

MIRRORS = ("https://storage.googleapis.com/ecmwf-open-data/", "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com/",
           "https://data.ecmwf.int/forecasts/")
LEADS = range(0, 361, 6)
FIELDS = ("z500", "t850", "msl", "2t", "tp", "10u", "10v", "tcc")
CONTROL_ONLY = ("z850",)        # where 850 hPa lies under the ground
MEMBERS = 50
WORKERS, TRIES = 16, 6
NORTH = slice(0, 381)                                   # 90N..5S
ASIA = (slice(60, 381), slice(120, 841))                # 75N..5S, 30..210E
KOREA = (slice(140, 281), slice(420, 581))              # 55..20N, 105..145E
_local = threading.local()


class NotReady(RuntimeError):
    """The run is not (completely) published yet."""


def path(cycle, lead, system):
    folder, name = {"pf": ("aifs-ens", "enfo-pf"), "cf": ("aifs-ens", "enfo-cf"), "single": ("aifs-single", "oper-fc")}[system]
    return f"{cycle[:8]}/{cycle[8:]}z/{folder}/0p25/{name.split('-')[0]}/{cycle}0000-{lead}h-{name}"


def get(name, span=None):
    """The bytes of a file, or of its ``span`` (offset, length)."""
    if not hasattr(_local, "http"):
        _local.http = requests.Session()
    headers = {"Range": f"bytes={span[0]}-{span[0]+span[1]-1}"} if span else {}
    missing, last = 0, None
    for attempt in range(TRIES):
        try:
            answer = _local.http.get(MIRRORS[attempt % len(MIRRORS)] + name, headers=headers, timeout=(10, 60))
            if answer.status_code == (206 if span else 200) and (not span or len(answer.content) == span[1]):
                return answer.content
            missing += answer.status_code in (403, 404)
            last = f"HTTP {answer.status_code}"
        except requests.RequestException as error:
            last = type(error).__name__
        if missing >= len(MIRRORS):
            raise NotReady(f"{name} is missing")
        time.sleep(min(8, .5*2**attempt))
    raise RuntimeError(f"{name}: {last}")


def index(name, wanted):
    """{(field, member): (offset, length)} of the wanted fields."""
    found = {}
    for line in get(name + ".index").decode().splitlines():
        if line.strip():
            row = json.loads(line)
            field = row["param"] + (row.get("levelist") or "")
            if field in wanted:
                found[field, int(row.get("number") or 0)] = row["_offset"], row["_length"]
    return found


def decode(message):
    """The field with latitudes from 90N down and longitudes from 0E."""
    import eccodes
    handle = eccodes.codes_new_from_message(message)
    try:
        if (eccodes.codes_get(handle, "Ni"), eccodes.codes_get(handle, "Nj")) != (1440, 721):
            raise ValueError("Unexpected AIFS-ENS grid")
        first = eccodes.codes_get(handle, "longitudeOfFirstGridPointInDegrees")
        if eccodes.codes_get(handle, "latitudeOfFirstGridPointInDegrees") != 90:
            raise ValueError("Unexpected AIFS-ENS grid")
        values = eccodes.codes_get_values(handle).reshape(721, 1440)
        return np.roll(values, round(first/.25), 1).astype("f4"), eccodes.codes_get(handle, "units")
    finally:
        eccodes.codes_release(handle)


def reduce(field, values, units):
    """What is kept of ``values`` (control, members 1-50, AIFS-Single)."""
    members, kept = values[:MEMBERS+1], {}
    if field == "z500":
        values = values/9.80665
        members = values[:MEMBERS+1]
        kept["z500"] = np.round(values[:, 0:361:2, ::2]*4).astype("i2")
    if field in ("z500", "t850", "msl"):
        kept[field+"_mean"], kept[field+"_sd"] = members[:, NORTH].mean(0), members[:, NORTH].std(0)
    if field == "tp":
        amount = np.clip(values[(slice(None),)+ASIA]*(1000 if units == "m" else 1), 0, 3200)
        kept["tp"] = np.round(amount*20).astype("u2")
    if field in ("msl", "2t", "10u", "10v", "tcc"):
        kept[field] = values[(slice(None),)+KOREA]
    return kept


def complete(cycle):
    """Raises NotReady unless the last lead of the members and of the control is there."""
    for system in ("pf", "cf"):
        get(path(cycle, LEADS[-1], system) + ".index")


def fetch(cycle, lead, target, *, between=False):
    """Writes ``target`` and returns the bytes received. ``between``: also net/{lead}.npz, what the interpolation of the
    hours between the leads reads (mid)."""
    between = between and lead <= mid.LAST
    network = target.parent.parent/f"net/{lead:03}.npz"
    if target.exists() and (not between or network.exists()):
        return 0
    from .maps import KI        # noqa: F401  the map code and these boxes belong together
    jobs = {}
    fields = FIELDS+(mid.EXTRA if between else ())
    for system, wanted in (("pf", fields), ("cf", fields+CONTROL_ONLY), ("single", fields)):
        for (field, member), span in index(path(cycle, lead, system), wanted).items():
            jobs[system, field, member] = path(cycle, lead, system) + ".grib2", span
    received, kept, inputs = 0, {}, {}
    with ThreadPoolExecutor(WORKERS) as pool:
        waiting = {key: pool.submit(get, *job) for key, job in jobs.items()}
        # GRIB is decoded in this one thread: eccodes loads its tables on first use and may not do so in several.
        for field in fields:
            keys = [("cf", field, 0), *(("pf", field, member) for member in range(1, MEMBERS+1)), ("single", field, 0)]
            if lead == 0 and field == "tp" and not any(key in waiting for key in keys):
                continue
            absent = [key for key in keys if key not in waiting]
            if absent:
                raise NotReady(f"+{lead} h {field}: {len(absent)} of {len(keys)} fields are missing")
            values, units = None, set()
            for place, key in enumerate(keys):
                body = waiting.pop(key).result()
                received += len(body)
                one, unit = decode(body)
                units.add(unit)
                values = np.empty((len(keys), *one.shape), "f4") if values is None else values
                values[place] = one
            if len(units) != 1:
                raise ValueError(f"{field} has mixed units")
            unit = units.pop()
            if between:
                scale = 1/9.80665 if field == "z500" else 1000 if field == "tp" and unit == "m" else 1
                inputs[field] = values[(slice(None), *mid.BOX)]*np.float32(scale)
            if field in FIELDS:
                kept.update(reduce(field, values, unit))
            del values
        height, _ = decode(waiting.pop(("cf", "z850", 0)).result())
        kept["z850"] = np.round(height[NORTH]/9.80665).astype("i2")
    if not all(np.isfinite(value).all() for value in (*kept.values(), *inputs.values())):
        raise ValueError(f"+{lead} h holds missing values")
    for place, arrays in ((network, inputs), (target, kept)):
        if arrays:
            place.parent.mkdir(parents=True, exist_ok=True)
            part = place.with_suffix(".part.npz")
            np.savez(part, **arrays)
            os.replace(part, place)
    return received
