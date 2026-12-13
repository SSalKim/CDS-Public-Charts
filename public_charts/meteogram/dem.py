"""Static ~250 m elevation file for user-chosen points, built once from Copernicus DEM GLO-90.

GLO-90 tiles are 1 degree, 1200x1200 at 3 arc-seconds (below 50 N). Each 3x3 block is averaged
to 9 arc-seconds (1/400 degree, about 280 m north-south and 225 m east-west at 36 N). Missing
tiles are open sea and become 0 m.

File layout: magic b"CDSMDEM1", uint32 header length, JSON header, padding to 8 bytes, then
int16 metres, rows south->north, columns west->east; cell (r, c) is centred at
(south + (r + 0.5) * step, west + (c + 0.5) * step). The browser reads 2 bytes with one Range request.
"""
import json
import math
import struct

import numpy as np

from .grid import BOX

MAGIC = b"CDSMDEM1"
FORMAT = 1
TILE = 1200
BLOCK = 3
PER_DEGREE = TILE // BLOCK
STEP = 1 / PER_DEGREE
TILE_URL = ("https://copernicus-dem-90m.s3.amazonaws.com/Copernicus_DSM_COG_30_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM/"
            "Copernicus_DSM_COG_30_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM.tif")
ATTRIBUTION = ("Copernicus DEM GLO-90: produced using Copernicus WorldDEM-90 "
               "© DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH 2014-2018 "
               "provided under COPERNICUS by the European Union and ESA; all rights reserved")


def tile_url(lat, lon):
    return TILE_URL.format(ns="N" if lat >= 0 else "S", lat=abs(lat), ew="E" if lon >= 0 else "W", lon=abs(lon))


def block_mean(tile):
    """1200x1200 (north row first) -> 400x400 means, north row first."""
    tile = np.asarray(tile, dtype=np.float64)
    if tile.shape != (TILE, TILE):
        raise ValueError(f"Unexpected GLO-90 tile shape {tile.shape}")
    tile = np.where(np.isfinite(tile) & (tile > -1000), tile, 0.0)
    return tile.reshape(PER_DEGREE, BLOCK, PER_DEGREE, BLOCK).mean(axis=(1, 3))


def build(read_tile, box=BOX):
    """``read_tile(lat, lon)`` returns the tile whose south-west corner is (lat, lon), or None for sea."""
    lat0, lat1 = math.floor(box["south"]), math.ceil(box["north"])
    lon0, lon1 = math.floor(box["west"]), math.ceil(box["east"])
    full = np.zeros(((lat1 - lat0) * PER_DEGREE, (lon1 - lon0) * PER_DEGREE))
    tiles = []
    for lat in range(lat0, lat1):
        for lon in range(lon0, lon1):
            tile = read_tile(lat, lon)
            if tile is None:
                continue
            tiles.append(f"{lat}N{lon}E")
            r, c = (lat - lat0) * PER_DEGREE, (lon - lon0) * PER_DEGREE
            full[r:r + PER_DEGREE, c:c + PER_DEGREE] = block_mean(tile)[::-1]
    r0 = round((box["south"] - lat0) * PER_DEGREE)
    r1 = round((box["north"] - lat0) * PER_DEGREE)
    c0 = round((box["west"] - lon0) * PER_DEGREE)
    c1 = round((box["east"] - lon0) * PER_DEGREE)
    elevation = np.clip(np.rint(full[r0:r1, c0:c1]), -32767, 32767).astype("<i2")
    header = {"format": FORMAT, "south": box["south"], "north": box["north"], "west": box["west"],
              "east": box["east"], "step_deg": STEP, "nlat": int(elevation.shape[0]),
              "nlon": int(elevation.shape[1]), "unit": "m",
              "layout": "int16 rows south->north, cols west->east; cell centre south+(r+0.5)*step",
              "source": "Copernicus DEM GLO-90, 3x3 mean", "tiles": tiles, "attribution": ATTRIBUTION}
    return encode(header, elevation), header


def encode(header, elevation):
    text = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode()
    start = len(MAGIC) + 4 + len(text)
    offset = (start + 7) // 8 * 8
    return MAGIC + struct.pack("<I", len(text)) + text + b"\0" * (offset - start) + elevation.tobytes()


def decode(blob):
    if blob[:8] != MAGIC:
        raise ValueError("Not a meteogram DEM file")
    length = struct.unpack("<I", blob[8:12])[0]
    header = json.loads(blob[12:12 + length].decode())
    offset = (12 + length + 7) // 8 * 8
    values = np.frombuffer(blob, dtype="<i2", offset=offset, count=header["nlat"] * header["nlon"])
    return header, values.reshape(header["nlat"], header["nlon"])


def lookup(header, elevation, lat, lon):
    r = math.floor((lat - header["south"]) / header["step_deg"])
    c = math.floor((lon - header["west"]) / header["step_deg"])
    if not (0 <= r < header["nlat"] and 0 <= c < header["nlon"]):
        raise ValueError("Point is outside the DEM")
    return int(elevation[r, c])


def http_tile_reader(session):
    """Read public GLO-90 COG tiles; 404 is open sea."""
    import io
    import tifffile

    def read(lat, lon):
        response = session.get(tile_url(lat, lon), timeout=(10, 120))
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise RuntimeError(f"GLO-90 tile {lat}N{lon}E failed: HTTP {response.status_code}")
        return tifffile.imread(io.BytesIO(response.content))
    return read
