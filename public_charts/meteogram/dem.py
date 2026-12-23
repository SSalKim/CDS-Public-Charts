"""Static ~30 m elevation file for user-chosen points, built once from Copernicus DEM GLO-30.

User 12-18: 30 m class instead of the earlier GLO-90 9" mean. GLO-30 is free on AWS open data
(``copernicus-dem-30m`` bucket, no key). Tiles are 1 degree, 3600 x 3600 below 50 N, float32,
PixelIsPoint: row 0 is the tile's north edge, column 0 its west edge, so samples sit at
(lat + (i + 1) / 3600, lon + j / 3600) for south-first row i. Missing tiles are open sea (0 m).
The samples are stored as they are (no averaging); each becomes a cell centred on it.

File layout: magic b"CDSMDEM1", uint32 header length, JSON header, padding to 8 bytes, then
int16 metres, rows south->north, columns west->east; cell (r, c) is centred at
(south + (r + 0.5) * step, west + (c + 0.5) * step). The browser reads 2 bytes with one Range
request, so the size (~1.1 GB for the box) only costs storage.
"""
import json
import math
import struct

import numpy as np

from .grid import BOX

MAGIC = b"CDSMDEM1"
FORMAT = 1
TILE = 3600
STEP = 1 / TILE
TILE_URL = ("https://copernicus-dem-30m.s3.amazonaws.com/Copernicus_DSM_COG_10_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM/"
            "Copernicus_DSM_COG_10_{ns}{lat:02d}_00_{ew}{lon:03d}_00_DEM.tif")
ATTRIBUTION = ("Copernicus DEM GLO-30: produced using Copernicus WorldDEM-30 "
               "© DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH 2014-2018 "
               "provided under COPERNICUS by the European Union and ESA; all rights reserved")
MAX_BYTES = 1536 * 1024 * 1024


def tile_url(lat, lon):
    return TILE_URL.format(ns="N" if lat >= 0 else "S", lat=abs(lat), ew="E" if lon >= 0 else "W", lon=abs(lon))


def clean(tile):
    """float tile (north row first) -> int16 metres, south row first; voids become 0."""
    tile = np.asarray(tile, dtype=np.float32)
    if tile.shape != (TILE, TILE):
        raise ValueError(f"Unexpected GLO-30 tile shape {tile.shape}")
    tile = np.where(np.isfinite(tile) & (tile > -1000), tile, 0.0)
    return np.clip(np.rint(tile), -32767, 32767).astype("<i2")[::-1]


def build(read_tile, box=BOX):
    """``read_tile(lat, lon)`` returns the tile whose south-west corner is (lat, lon), or None for sea."""
    lat0, lat1 = math.floor(box["south"]), math.ceil(box["north"])
    lon0, lon1 = math.floor(box["west"]), math.ceil(box["east"])
    full = np.zeros(((lat1 - lat0) * TILE, (lon1 - lon0) * TILE), dtype="<i2")
    tiles = []
    for lat in range(lat0, lat1):
        for lon in range(lon0, lon1):
            tile = read_tile(lat, lon)
            if tile is None:
                continue
            tiles.append(f"{lat}N{lon}E")
            r, c = (lat - lat0) * TILE, (lon - lon0) * TILE
            full[r:r + TILE, c:c + TILE] = clean(tile)
            del tile
    # Global row g samples lat0 + (g + 1) / TILE; column h samples lon0 + h / TILE.
    r0 = round((box["south"] - lat0) * TILE)
    r1 = min(round((box["north"] - lat0) * TILE), full.shape[0])
    c0 = round((box["west"] - lon0) * TILE)
    c1 = min(round((box["east"] - lon0) * TILE) + 1, full.shape[1])
    elevation = full[r0:r1, c0:c1]
    south = lat0 + (r0 + 1) / TILE - STEP / 2
    west = lon0 + c0 / TILE - STEP / 2
    nlat, nlon = (int(n) for n in elevation.shape)
    header = {"format": FORMAT, "south": south, "north": south + nlat * STEP, "west": west,
              "east": west + nlon * STEP, "step_deg": STEP, "nlat": nlat, "nlon": nlon, "unit": "m",
              "layout": "int16 rows south->north, cols west->east; cell centre south+(r+0.5)*step",
              "source": "Copernicus DEM GLO-30 (1 arc-second samples)", "tiles": tiles, "attribution": ATTRIBUTION}
    blob = encode(header, elevation)
    del full, elevation
    return blob, header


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
    """Read public GLO-30 COG tiles; 404 is open sea."""
    import io
    import tifffile

    def read(lat, lon):
        response = session.get(tile_url(lat, lon), timeout=(10, 120))
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise RuntimeError(f"GLO-30 tile {lat}N{lon}E failed: HTTP {response.status_code}")
        return tifffile.imread(io.BytesIO(response.content))
    return read
