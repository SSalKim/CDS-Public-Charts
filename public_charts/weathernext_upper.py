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
import zipfile

import numpy as np

BUCKET = "weathernext3_spatial"
BASE = "weathernext_3_0_0/zarr/2026_to_present/"
API = "https://storage.googleapis.com/storage/v1/b/"
TOKEN_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
MEMBERS = 64
LEVELS = (50, 100, 150, 200, 250, 300, 400, 500, 600, 700, 850, 925, 1000)
SHAPE = (721, 1440)
SOUTH, NORTH, WEST, EAST = -5, 85, 20, 220      # sources.BOUNDS: what the Asia map needs
# What the winter charts read (policy.products, moisture.PW_LEVELS, 1000 hPa for the thicknesses).
FIELDS = {"geopotential": (1000, 925, 850, 700, 500, 300), "temperature": (925, 850, 700, 500, 300),
          "u_component_of_wind": (925, 850, 700, 500, 300), "v_component_of_wind": (925, 850, 700, 500, 300),
          "specific_humidity": (1000, 925, 850, 700, 600, 500, 400, 300)}
NAMES = {"geopotential": "geopotential", "temperature": "temperature", "u_component_of_wind": "wind_u",
         "v_component_of_wind": "wind_v", "specific_humidity": "specific_humidity"}
THETA_LEVELS = (925, 850, 700)
SPEED_LEVELS = (925, 850, 300)
TRIES = 5
THREADS = 24                    # downloads at once per process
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


def area():
    """(rows, columns, latitude, longitude) of the map area on the 0.25 deg grid; rows run south to north."""
    latitude, longitude = np.arange(721) * .25 - 90, np.arange(1440) * .25
    rows = slice(int((SOUTH + 90) * 4), int((NORTH + 90) * 4) + 1)
    columns = slice(int(WEST * 4), int(EAST * 4) + 1)
    return rows, columns, latitude[rows], longitude[columns]


def member_sums(project, root, lead, members, threads=THREADS, source=None):
    """({name: sum over the members}, bytes read, CPU seconds). One process works through its share of the members."""
    before = time.process_time()
    source = source or Source(project)
    rows, columns, *_ = area()
    wanted = [(name, level) for name, levels in FIELDS.items() for level in levels]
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
            for (name, level), (count, value) in zip(wanted, pool.map(fetch, [(*key, member) for key in wanted])):
                fields[f"{NAMES[name]}_{level}"] = value
                size += count
            for level in THETA_LEVELS:
                add(f"theta_e_{level}", theta_e(level, fields[f"temperature_{level}"], fields[f"specific_humidity_{level}"]))
            for level in SPEED_LEVELS:
                add(f"wind_speed_{level}", np.hypot(fields[f"wind_u_{level}"], fields[f"wind_v_{level}"]))
            for name, value in fields.items():
                add(name, value)
    return totals, size, time.process_time() - before


def pack(fields, latitude, longitude, info):
    """npz bytes: every field as int16 steps of 1/65,000 of its range (500 hPa height: under 0.1 gpm)."""
    stored, scales = {"latitude": latitude, "longitude": longitude}, {}
    for name, value in fields.items():
        low, high = float(value.min()), float(value.max())
        step = (high - low) / 65000 or 1.
        stored[name] = (np.rint((value - low) / step) - 32500).astype(np.int16)
        scales[name] = [low, step]
    stored["info"] = np.array(json.dumps({**info, "scales": scales}))
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, value in stored.items():
            with archive.open(name + ".npy", "w") as member:
                np.lib.format.write_array(member, np.asanyarray(value), allow_pickle=False)
    return stream.getvalue()


def unpack(body):
    """(fields as float32 with their axes, info) of a packed lead."""
    with np.load(io.BytesIO(body), allow_pickle=False) as archive:
        info = json.loads(str(archive["info"]))
        fields = {"latitude": archive["latitude"], "longitude": archive["longitude"]}
        for name, (low, step) in info.pop("scales").items():
            fields[name] = ((archive[name].astype(np.float64) + 32500) * step + low).astype(np.float32)
    return fields, info


def average(project, root, lead, pool, processes):
    started, busy = time.monotonic(), 0.
    jobs = [pool.submit(member_sums, project, root, lead, range(first, MEMBERS, processes)) for first in range(processes)]
    totals, size = {}, 0
    for job in jobs:
        part, count, used = job.result()
        size, busy = size + count, busy + used
        for name, value in part.items():
            totals[name] = totals[name] + value if name in totals else value
    _, _, latitude, longitude = area()
    info = {"lead": lead, "members": MEMBERS, "seconds": round(time.monotonic() - started, 2),
            "cpu_seconds": round(busy, 1), "cpus": processes, "gigabytes": round(size / 1e9, 3),
            "objects": MEMBERS * sum(map(len, FIELDS.values()))}
    return pack({name: value / MEMBERS for name, value in totals.items()}, latitude, longitude, info), info


def main(env=os.environ):
    import requests
    started = time.monotonic()
    project, cycle = env["BILLING_PROJECT"], env["CYCLE"]
    targets = json.loads(env["TARGETS"])               # [[lead, signed PUT address], ...]
    index, count = int(env.get("CLOUD_RUN_TASK_INDEX", 0)), int(env.get("CLOUD_RUN_TASK_COUNT", 1))
    root = f"{BASE}{cycle[:8]}_{cycle[8:]}hr_01_preds/predictions.zarr/"
    check_layout(json.loads(Source(project).read(root + "zarr.json"))["consolidated_metadata"]["metadata"])
    processes = os.cpu_count() or 1
    with ProcessPoolExecutor(processes) as pool:
        for lead, address in targets[index::count]:
            body, info = average(project, root, lead, pool, processes)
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


if __name__ == "__main__":
    main()
