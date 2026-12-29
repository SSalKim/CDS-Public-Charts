"""Past ICON and AIGFS runs from Open-Meteo's public archive of single runs (``data_run`` on AWS Open Data).

One file a field and run: ICON on its native cells, AIGFS on 0.25 deg, chunked in space with every time together. Only
the part around Korea is read, a few hundred kilobytes a field. The free API serves the same files but counts
locations, 10,000 a day; sixty runs of ICON need 50,000.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import time

import numpy as np

from .. import sources as base
from ..aigfs_humidity import vapour_pressure
from ..meteogram.grid import EARTH_RADIUS_KM

BASE = "https://openmeteo.s3.us-west-2.amazonaws.com/data_run/"
ATTRIBUTION = "Weather data by Open-Meteo.com (CC BY 4.0)"
MODELS = {"icon": "dwd_icon_global_native", "aigfs": "ncep_aigfs025"}
BLOCK = 1 << 18
ATTEMPTS = 4
WORKERS = 6
GAP = 5000   # cells left between two reads of ICON; Korea's lie within one stretch of 5,000


class ArchiveError(RuntimeError):
    pass


def download(session, url, first=None, last=None, sleep=time.sleep):
    headers = {} if first is None else {"Range": f"bytes={first}-{last}"}
    for attempt in range(ATTEMPTS):
        try:
            response = session.get(url, headers=headers, timeout=(15, 60))
            status = response.status_code
        except Exception as error:
            status = type(error).__name__
        if status in (200, 206):
            return response
        if status in (403, 404):   # the bucket answers 403 or 404 to a name it does not hold
            break
        if attempt < ATTEMPTS - 1:
            sleep(5 * (attempt + 1))
    raise ArchiveError(f"Open-Meteo archive {url[len(BASE):]}: {status}")


class RemoteFile:
    """What ``OmFileReader.from_fsspec`` asks of a file system, for one file read in blocks."""

    def __init__(self, session, sleep=time.sleep):
        self.session, self.sleep, self.blocks, self.length = session, sleep, {}, None

    def size(self, path):
        if self.length is None:
            response = download(self.session, path, 0, BLOCK - 1, self.sleep)
            self.length = int(response.headers["Content-Range"].split("/")[1])
            self.blocks[0] = response.content
        return self.length

    def info(self, path):
        return {"name": path, "size": self.size(path), "type": "file"}

    def cat_file(self, path, start=None, end=None, **_):
        size = self.size(path)
        first, last = start // BLOCK, (end - 1) // BLOCK
        missing = [number for number in range(first, last + 1) if number not in self.blocks]
        if missing:
            low, high = missing[0], missing[-1]
            body = download(self.session, path, low * BLOCK, min((high + 1) * BLOCK, size) - 1, self.sleep).content
            for number in range(low, high + 1):
                self.blocks[number] = body[(number - low) * BLOCK:(number - low + 1) * BLOCK]
        whole = b"".join(self.blocks[number] for number in range(first, last + 1))
        return whole[start - first * BLOCK:end - first * BLOCK]


def read_box(session, path, box, sleep=time.sleep):
    """(shape of the field, its part ``box``: slices)."""
    from omfiles import OmFileReader   # installed by verify_backfill.yml only
    reader = OmFileReader.from_fsspec(RemoteFile(session, sleep), path)
    return tuple(reader.shape), np.asarray(reader.read_array(box), dtype=np.float64)


# --- where the values are --------------------------------------------------------------------
def recent(fetch, now):
    """``fetch(cycle)`` of the newest run that has it: DWD keeps its constant files for a day only."""
    newest = now.replace(hour=now.hour // 6 * 6)
    for back in range(1, 9):
        try:
            return fetch((newest - timedelta(hours=6 * back)).strftime("%Y%m%d%H"))
        except base.NotReady as missing:
            error = missing
    raise error


def icon_cells(client, cycle):
    """(latitude, longitude) in degrees of ICON's native cells."""
    from ..icon import native
    axes = []
    for parameter in ("CLAT", "CLON"):
        values, metadata = native(client, cycle, 0, parameter, constant=True)
        values = np.asarray(values, dtype=np.float64)
        axes.append(np.rad2deg(values) if metadata["units"].startswith("rad") else values)
    return axes[0], (axes[1] + 180) % 360 - 180


def vector(latitude, longitude):
    latitude, longitude = np.radians(latitude), np.radians(longitude)
    return np.stack([np.cos(latitude) * np.cos(longitude), np.cos(latitude) * np.sin(longitude), np.sin(latitude)], axis=-1)


def nearest_cells(cells, places, count=1):
    """(index of the ``count`` nearest cells, chord lengths on the unit sphere) of each place."""
    from scipy.spatial import cKDTree
    lat, lon = np.array(places, dtype=np.float64).T
    near = np.flatnonzero((cells[0] > lat.min() - 1) & (cells[0] < lat.max() + 1) & (cells[1] > lon.min() - 1) & (cells[1] < lon.max() + 1))
    chords, found = cKDTree(vector(cells[0][near], cells[1][near])).query(vector(lat, lon), k=count)
    return near[found], chords


def icon_mix(cells, points):
    """{point: [(place, weight)]}: the four native cells and weights of our 0.125 deg remapping (``icon.IconRemapper``)."""
    from ..icon import inverse_distance
    found, chords = nearest_cells(cells, points, 4)
    result = {}
    for point, own, chord in zip(points, found, chords):
        weights = inverse_distance(2 * np.arcsin(chord / 2) * EARTH_RADIUS_KM * 1000)
        result[point] = [((round(float(cells[0][cell]), 4), round(float(cells[1][cell]), 4)), weight)
                         for cell, weight in zip(own, weights / weights.sum())]
    return result


def reader_for(session, model, places, cells, sleep):
    """``read(path)`` -> [place, time] of one field."""
    if model == "icon":
        own = nearest_cells(cells, places)[0]
        order = np.unique(own)
        stretches = np.split(order, np.flatnonzero(np.diff(order) > GAP) + 1)

        def read(path):
            found = {}
            for part in stretches:
                shape, values = read_box(session, path, (slice(0, 1), slice(int(part[0]), int(part[-1]) + 1), slice(None)), sleep)
                if shape[1] != cells[0].size:
                    raise ArchiveError(f"ICON file with {shape[1]} cells")
                found.update((int(cell), values[0, cell - part[0]]) for cell in part)
            return np.stack([found[int(cell)] for cell in own])
        return read
    lat, lon = np.array(places, dtype=np.float64).T
    j, i = np.rint((lat + 90) * 4).astype(int), np.rint((lon + 180) * 4).astype(int)
    if np.abs(j / 4 - 90 - lat).max() > 1e-6 or np.abs(i / 4 - 180 - lon).max() > 1e-6:
        raise ArchiveError("a place off the 0.25 deg grid")

    def read(path):
        shape, values = read_box(session, path, (slice(int(j.min()), int(j.max()) + 1), slice(int(i.min()), int(i.max()) + 1), slice(None)), sleep)
        if shape[:2] != (721, 1440):
            raise ArchiveError(f"AIGFS file of {shape[:2]}")
        return values[j - j.min(), i - i.min()]
    return read


def over_water(humidity, celsius):
    """RH (%) over water, as our formulas want it. Open-Meteo makes AIGFS's RH at pressure levels of its specific humidity
    over ice below -23 degC and a mixture up to 0 degC (as the IFS does); read as over water it is up to 20 % too
    moist. On 2026-12-29 NOAA's own values came back within the rounding to 1 %."""
    t = np.asarray(celsius) + 273.15
    water, ice = 17.502 * (t - 273.16) / (t - 32.19), 22.587 * (t - 273.16) / (t + 0.7)
    share = np.clip((t - 250.16) / 23, 0, 1) ** 2
    return humidity * (share * np.exp(water) + (1 - share) * np.exp(ice)) * 6.1121 / vapour_pressure(t)


# --- one run ---------------------------------------------------------------------------------
def fetch(session, model, cycle, places, names, *, cells=None, sleep=time.sleep):
    """{(lat, lon): {"time": unix seconds, name: values}} of one run: the value of the native cell (``icon``) or grid
    point (``aigfs``) at each place, as stored but for AIGFS's humidity (``over_water``, needs the temperature of the
    level). Precipitation is the sum since the time before."""
    folder = f"{BASE}{MODELS[model]}/{cycle[:4]}/{cycle[4:6]}/{cycle[6:8]}/{cycle[8:]}00Z/"
    meta = json.loads(download(session, folder + "meta.json", sleep=sleep).content)
    stamp = lambda text: int(datetime.strptime(text, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc).timestamp())
    if meta["reference_time"][:13] != f"{cycle[:4]}-{cycle[4:6]}-{cycle[6:8]}T{cycle[8:]}":
        raise ArchiveError(f"run {meta['reference_time']} under {cycle}")
    times = [stamp(text) for text in meta["valid_times"]]
    read = reader_for(session, model, places, cells, sleep)
    with ThreadPoolExecutor(WORKERS) as pool:
        fields = dict(zip(names, pool.map(lambda name: read(f"{folder}{name}.om"), names)))
    for name, values in fields.items():
        if name == "precipitation" and values.shape[1] == len(times) - 1:   # AIGFS: the file starts at the second step
            fields[name] = values = np.insert(values, 0, np.nan, axis=1)
        if values.shape != (len(places), len(times)):
            raise ArchiveError(f"{name}: {values.shape[-1]} times instead of {len(times)}")
    if model == "aigfs":
        fields.update({name: over_water(values, fields[name.replace("relative_humidity", "temperature")])
                       for name, values in fields.items() if name.startswith("relative_humidity")})
    return {place: {"time": times, **{name: values[k] for name, values in fields.items()}} for k, place in enumerate(places)}
