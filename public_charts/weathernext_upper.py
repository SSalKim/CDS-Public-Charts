"""WeatherNext 3 ensemble means on pressure levels, computed next to the data (12-23, user).

The 64 members have pressure levels only in Google's requester-pays bucket in us-east1: one object is one
member, lead and level of the whole globe (~3.3 MB). Reading them inside us-east1 is free of transfer cost, so
this module runs there as a Cloud Run job (weathernext_cloud.py starts it) and sends out only the averages the
charts draw, cut to the map area. It needs numpy, requests and zstandard, nothing else of the chart stack.

Averaged per member before the mean: equivalent potential temperature and wind speed, which are not linear in
the fields. Height, temperature, wind components and humidity are averaged directly.

A task takes every TASK_COUNT-th lead. Its output goes to addresses signed for exactly those objects, so no
storage key exists in the Google project. Values are never printed.
"""
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import io
import json
import os
import time
from urllib.parse import quote

import numpy as np

BUCKET = "weathernext3_spatial"
BASE = "weathernext_3_0_0/zarr/2026_to_present/"
API = "https://storage.googleapis.com/storage/v1/b/"
TOKEN_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
MEMBERS = 64
LEVELS = (50, 100, 150, 200, 250, 300, 400, 500, 600, 700, 850, 925, 1000)
SHAPE = (721, 1440)
SOUTH, NORTH, WEST, EAST = -5, 85, 20, 220      # sources.BOUNDS: what the Asia map needs
# What the November-April charts read (policy.products, moisture.PW_LEVELS, 1000 hPa for the thicknesses). The other
# months have a 200 hPa chart instead of 300 hPa; humidity stays, for precipitable water.
FIELDS = {"geopotential": (1000, 925, 850, 700, 500, 300), "temperature": (925, 850, 700, 500, 300),
          "u_component_of_wind": (925, 850, 700, 500, 300), "v_component_of_wind": (925, 850, 700, 500, 300),
          "specific_humidity": (1000, 925, 850, 700, 600, 500, 400, 300)}
# What the weekly guidance draws (meteogram.sources.UPPER_KEYS), at the leads without charts: the model is 6-hourly to its
# end, the charts are 12-hourly from +96 h (12-24, user). A quarter of a chart lead's objects, cut to Korea.
GUIDANCE_FIELDS = {"geopotential": (500,), "temperature": (925, 850, 700),
                   "u_component_of_wind": (925, 850), "v_component_of_wind": (925, 850)}
GUIDANCE_AREA = (32, 39.5, 123.5, 133)          # south, north, west, east: around meteogram.grid.BOX
# What the upper-air verification scores (verify.upper), for past runs without charts (weathernext_past.py), at 300 hPa where
# another month has 200; the area holds verify.upper.BOX.
VERIFY_FIELDS = {"geopotential": (500,), "temperature": (850, 700), "specific_humidity": (700,),
                 "u_component_of_wind": (850, 300), "v_component_of_wind": (850, 300)}
VERIFY_AREA = (31, 41, 122, 134.5)
NAMES = {"geopotential": "geopotential", "temperature": "temperature", "u_component_of_wind": "wind_u",
         "v_component_of_wind": "wind_v", "specific_humidity": "specific_humidity"}
THETA_LEVELS = (925, 850, 700)
SPEED_LEVELS = (925, 850)       # and the top chart's
TRIES = 5
THREADS = 24                    # downloads at once per process
# Processes for one CPU: the second computes while the first waits for objects. os.cpu_count() is the host's there (5):
# that many held 2.4 GiB, and 13 of the first daily run's 14 tasks died of the 2 GiB limit (12-23). Two hold 1.1.
PROCESSES = 2
LATENT_HEAT, VAPOUR_GAS, HEAT_CAPACITY_GAP = 2500840, 461.5231157, 2359.321988   # J/kg, J/kg/K, J/kg/K (MetPy's constants)


def theta_e(pressure_hpa, temperature, humidity):
    """Equivalent potential temperature (K), Bolton 1980, as MetPy 1.7 gives it for the other models' charts."""
    q = np.maximum(humidity, 1e-9)
    ratio = q / (1 - q)
    vapour = pressure_hpa * ratio / (ratio + 0.6219569100577033)
    log = np.log(vapour / 6.112)
    dewpoint = 243.5 * log / (17.67 - log) + 273.15
    # Ambaum 2020, MetPy's saturation vapour pressure over water: latent heat falling with temperature.
    latent = LATENT_HEAT - HEAT_CAPACITY_GAP * (dewpoint - 273.16)
    saturation = 6.112 * (273.16 / dewpoint) ** (HEAT_CAPACITY_GAP / VAPOUR_GAS) * np.exp(
        (LATENT_HEAT / 273.16 - latent / dewpoint) / VAPOUR_GAS)
    mixing = 0.6219569100577033 * saturation / (pressure_hpa - saturation)
    condensation = 56 + 1 / (1 / (dewpoint - 56) + np.log(temperature / dewpoint) / 800)
    dry = temperature * (1000 / (pressure_hpa - saturation)) ** 0.2857142857142857 * (temperature / condensation) ** (0.28 * mixing)
    return dry * np.exp(mixing * (1 + 0.448 * mixing) * (3036 / condensation - 1.78))


def top_level(cycle):
    """policy.top_level, a module the job in the cloud does not have. The verification reads the same level (12-26, user:
    no extra 250 hPa wind)."""
    return 200 if 5 <= int(cycle[4:6]) <= 10 else 300


def charted(lead):
    """The lead has charts (weathernext_cloud.chart_leads), else it is for the weekly guidance only."""
    return lead <= 96 or lead % 12 == 0


def wanted(cycle, lead, verify=False):
    """[(field, level)] read for a lead."""
    if not verify and not charted(lead):
        return [(name, level) for name, levels in GUIDANCE_FIELDS.items() for level in levels]
    top = top_level(cycle)
    return [(name, top if level == 300 and name != "specific_humidity" else level) for name, levels in
            (VERIFY_FIELDS if verify else FIELDS).items() for level in levels]


class Source:
    """Whole objects of the requester-pays bucket, with this service's own identity."""

    def __init__(self, project, *, session=None, token=None, sleep=time.sleep):
        import requests
        from requests.adapters import HTTPAdapter
        self.project, self.sleep = project, sleep
        self.http = session or requests.Session()
        if session is None:
            self.http.mount("https://", HTTPAdapter(pool_connections=2, pool_maxsize=32))
        self.fixed, self.token, self.until = token, token, float("inf") if token else 0

    def headers(self):
        if time.monotonic() > self.until:
            answer = self.http.get(TOKEN_URL, headers={"Metadata-Flavor": "Google"}, timeout=10).json()
            self.token, self.until = answer["access_token"], time.monotonic() + answer["expires_in"] - 120
        return {"Authorization": f"Bearer {self.token}"}

    def read(self, name):
        url = f"{API}{BUCKET}/o/{quote(name, safe='')}"
        for attempt in range(TRIES):
            status = None
            try:
                response = self.http.get(url, params={"alt": "media", "userProject": self.project},
                                         headers=self.headers(), timeout=(10, 60))
                status = response.status_code
                if status == 200:
                    return response.content
            except Exception as error:
                status = type(error).__name__      # its text may hold the URL with the project
            if isinstance(status, int) and status < 500 and status not in (408, 429) or attempt == TRIES - 1:
                raise RuntimeError(f"reading failed: {status}")
            self.sleep(.5 * 2 ** attempt)


def decode(body):
    import zstandard
    data = zstandard.ZstdDecompressor().decompress(body, max_output_size=SHAPE[0] * SHAPE[1] * 4)
    return np.frombuffer(data, dtype="<f4").reshape(SHAPE)


def check_layout(meta):
    """The arrays are what this module assumes: axes, chunks, codecs and levels cannot change unnoticed."""
    for name in FIELDS:
        array = meta[name]
        if (array["shape"] != [MEMBERS, 60, len(LEVELS), *SHAPE] or array["data_type"] != "float32"
                or array["chunk_grid"]["configuration"]["chunk_shape"] != [1, 1, 1, *SHAPE]
                or [codec["name"] for codec in array["codecs"]] != ["bytes", "zstd"]):
            raise ValueError(f"unexpected layout of {name}")


def area(lead=0, verify=False):
    """(rows, columns, latitude, longitude) of what leaves Google on the 0.25 deg grid; rows run south to north."""
    south, north, west, east = VERIFY_AREA if verify else (SOUTH, NORTH, WEST, EAST) if charted(lead) else GUIDANCE_AREA
    latitude, longitude = np.arange(721) * .25 - 90, np.arange(1440) * .25
    rows = slice(int((south + 90) * 4), int((north + 90) * 4) + 1)
    columns = slice(int(west * 4), int(east * 4) + 1)
    return rows, columns, latitude[rows], longitude[columns]


def member_sums(project, root, cycle, lead, members, threads=THREADS, source=None, verify=False):
    """({name: sum over the members}, bytes read, CPU seconds). One process works through its share of the members."""
    before = time.process_time()
    source = source or Source(project)
    rows, columns, *_ = area(lead, verify)
    keys, charts = wanted(cycle, lead, verify), charted(lead) and not verify
    totals, size = {}, 0

    def fetch(item):
        name, level, member = item
        body = source.read(f"{root}{name}/c/{member}/{lead // 6 - 1}/{LEVELS.index(level)}/0/0")
        value = decode(body)[rows, columns].astype(np.float64)
        if not np.isfinite(value).all():
            raise ValueError(f"{name} {level} hPa +{lead}h member {member} has missing values")
        return len(body), value

    def add(name, value):
        if name in totals:
            totals[name] += value
        else:
            totals[name] = value.copy()

    with ThreadPoolExecutor(threads) as pool:
        for member in members:
            fields = {}
            for (name, level), (count, value) in zip(keys, pool.map(fetch, [(*key, member) for key in keys])):
                fields[f"{NAMES[name]}_{level}"] = value
                size += count
            for level in THETA_LEVELS if charts else ():
                add(f"theta_e_{level}", theta_e(level, fields[f"temperature_{level}"], fields[f"specific_humidity_{level}"]))
            for level in (*SPEED_LEVELS, top_level(cycle)) if charts else ():
                add(f"wind_speed_{level}", np.hypot(fields[f"wind_u_{level}"], fields[f"wind_v_{level}"]))
            for name, value in fields.items():
                add(name, value)
    return totals, size, time.process_time() - before


def step_of(name):
    """The rounding of a stored field: well below what a chart shows (0.1 gpm, 0.01 K, 0.02 m/s)."""
    family, level = name.rsplit("_", 1)
    if family == "specific_humidity":
        return 1e-6 if int(level) >= 600 else 2e-7
    return {"geopotential": 1., "temperature": .01}.get(family, .02)


def pack(fields, latitude, longitude, info):
    """npz bytes for the way out of Google, which is paid by size: rounded values as differences along both axes,
    signs folded in, bytes sorted by significance. 60 % of plain int16 values' size (GFS fields, 12-23)."""
    stored = {}
    for name, value in fields.items():
        whole = np.rint(np.asarray(value, dtype=np.float64) / step_of(name)).astype(np.int32)
        change = np.diff(np.diff(whole, axis=0, prepend=0), axis=1, prepend=0)
        folded = np.where(change < 0, -2 * change - 1, 2 * change).astype("<u4")
        stored[name] = np.moveaxis(folded.view(np.uint8).reshape(*folded.shape, 4), -1, 0).copy()
    stream = io.BytesIO()
    np.savez_compressed(stream, latitude=latitude, longitude=longitude, info=np.array(json.dumps(info)), **stored)
    return stream.getvalue()


def unpack(body):
    """(fields as float32 with their axes, info) of a packed lead."""
    with np.load(io.BytesIO(body), allow_pickle=False) as archive:
        info = json.loads(str(archive["info"]))
        fields = {"latitude": archive["latitude"], "longitude": archive["longitude"]}
        for name in set(archive.files) - {"info", *fields}:
            folded = np.moveaxis(archive[name], 0, -1).copy().view("<u4")[..., 0].astype(np.int64)
            change = np.where(folded % 2, -(folded + 1) // 2, folded // 2)
            fields[name] = (np.cumsum(np.cumsum(change, axis=1), axis=0) * step_of(name)).astype(np.float32)
    return fields, info


def average(project, root, cycle, lead, pool, processes, verify=False):
    started, busy = time.monotonic(), 0.
    jobs = [pool.submit(member_sums, project, root, cycle, lead, range(first, MEMBERS, processes), verify=verify) for first in range(processes)]
    totals, size = {}, 0
    for job in jobs:
        part, count, used = job.result()
        size, busy = size + count, busy + used
        for name, value in part.items():
            totals[name] = totals[name] + value if name in totals else value
    _, _, latitude, longitude = area(lead, verify)
    info = {"lead": lead, "members": MEMBERS, "seconds": round(time.monotonic() - started, 2),
            "cpu_seconds": round(busy, 1), "cpus": processes, "gigabytes": round(size / 1e9, 3),
            "objects": MEMBERS * len(wanted(cycle, lead, verify))}
    return pack({name: value / MEMBERS for name, value in totals.items()}, latitude, longitude, info), info


def main(env=os.environ):
    import requests
    started = time.monotonic()
    project, cycle = env["BILLING_PROJECT"], env["CYCLE"]
    targets = json.loads(env["TARGETS"])               # [[lead, signed PUT address], ...]
    index, count = int(env.get("CLOUD_RUN_TASK_INDEX", 0)), int(env.get("CLOUD_RUN_TASK_COUNT", 1))
    root = f"{BASE}{cycle[:8]}_{cycle[8:]}hr_01_preds/predictions.zarr/"
    check_layout(json.loads(Source(project).read(root + "zarr.json"))["consolidated_metadata"]["metadata"])
    with ProcessPoolExecutor(PROCESSES) as pool:
        for lead, address in targets[index::count]:
            body, info = average(project, root, cycle, lead, pool, PROCESSES, env.get("FIELDS_OF") == "verify")
            for attempt in range(TRIES):
                try:
                    status = requests.put(address, data=body, timeout=(10, 120)).status_code
                except requests.RequestException as error:
                    status = type(error).__name__      # its text may hold the signed address
                if status == 200:
                    break
                if attempt == TRIES - 1:
                    raise RuntimeError(f"storing +{lead}h failed: {status}")
                time.sleep(2 ** attempt)
            print(json.dumps({"event": "upper_mean", **info, "stored_megabytes": round(len(body) / 1e6, 2),
                              "task_seconds": round(time.monotonic() - started, 1)}), flush=True)


def report(error, env):
    """Leaves the reason of a failure where weathernext_cloud.py finds it: Google's answer says only that a task failed."""
    import requests
    text = type(error).__name__ + (f": {error}" if isinstance(error, (RuntimeError, ValueError)) else "")
    try:
        requests.put(json.loads(env["REPORTS"])[int(env.get("CLOUD_RUN_TASK_INDEX", 0))], data=text[:300].encode(), timeout=(10, 30))
    except Exception:
        pass                    # the failure itself is what counts


if __name__ == "__main__":
    try:
        main()
    except Exception as failure:
        report(failure, os.environ)
        raise
