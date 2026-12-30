"""Each model's +0 h values of its recent cycles in one small file, for the days before a forecast in the
weekly guidance (12-30, user).

The cycle grid files hold the same values, but a reader would need every one of them: four cycles a day of eight
models, each with its own header. File layout (little-endian), one file per model:
  0   8 bytes  magic b"CDSMGRD1"
  8   uint32   header length H
  12  H bytes  UTF-8 JSON header: lat, lon, fields, cycles (ascending), point_bytes, missing
  data_offset = 12 + H rounded up to 8
  data: points in row-major order (latitude south->north, longitude west->east), int16[fields][cycles] each
The grid is the cycle files' own, so the point a reader chose there (``grid.select_point``) is the point here. The
header carries no terrain or land mask, which keeps it to a few kB.
"""
import json
import struct

import numpy as np

from .grid import FIELD_NAMES, FIELDS, MAGIC, MISSING, quantize

FORMAT = 1
# No amounts and no window extremes: at +0 h a model has neither.
NAMES = tuple(name for name in FIELD_NAMES if name not in ("precip", "tmax", "tmin"))
AXIS_TOLERANCE = 1e-3       # KIM's axes came with four and with five decimals


def split(blob):
    """(header, data offset) of a file in this layout or of a cycle's grid file."""
    if blob[:8] != MAGIC:
        raise ValueError("Not a meteogram grid file")
    length = struct.unpack("<I", blob[8:12])[0]
    return json.loads(blob[12:12 + length].decode()), (12 + length + 7) // 8 * 8


def of_grid(grid):
    """{name: int16[lat, lon]} of a ``GridSeries`` at +0 h, or None while that lead is not there."""
    if 0 not in grid.filled():
        return None
    k = grid.leads.index(0)
    return {name: quantize(grid.data[FIELD_NAMES.index(name), k], FIELDS[FIELD_NAMES.index(name)]["scale"])
            for name in NAMES}


def of_blob(blob):
    """(latitude, longitude, fields as ``of_grid``) from a stored cycle's file, without decoding its other leads."""
    header, offset = split(blob)
    if 0 not in header["filled"]:
        return header["lat"], header["lon"], None
    shape = (len(header["lat"]), len(header["lon"]), len(header["fields"]), len(header["leads"]))
    raw = np.frombuffer(blob, dtype="<i2", offset=offset, count=int(np.prod(shape))).reshape(shape)
    names = [field["name"] for field in header["fields"]]
    at = header["leads"].index(0)
    return header["lat"], header["lon"], {
        name: raw[:, :, names.index(name), at].copy() if name in names else np.full(shape[:2], MISSING, dtype=np.int16)
        for name in NAMES}


class Analyses:
    def __init__(self, model, latitude, longitude, cycles=None):
        self.model = model
        self.latitude, self.longitude = np.asarray(latitude, dtype=float), np.asarray(longitude, dtype=float)
        self.cycles = dict(cycles or {})        # cycle -> {name: int16[lat, lon]}

    def same_grid(self, latitude, longitude):
        return (len(latitude), len(longitude)) == (len(self.latitude), len(self.longitude)) and \
            np.allclose(latitude, self.latitude, atol=AXIS_TOLERANCE) and \
            np.allclose(longitude, self.longitude, atol=AXIS_TOLERANCE)

    def set(self, cycle, fields):
        """True when that changed something."""
        old = self.cycles.get(cycle)
        if old is not None and all(np.array_equal(old[name], fields[name]) for name in NAMES):
            return False
        self.cycles[cycle] = fields
        return True

    def forget(self, before):
        self.cycles = {cycle: fields for cycle, fields in self.cycles.items() if cycle >= before}

    def encode(self):
        cycles = sorted(self.cycles)
        header = {"format": FORMAT, "model": self.model, "lat": [round(float(v), 5) for v in self.latitude],
                  "lon": [round(float(v), 5) for v in self.longitude], "cycles": cycles,
                  "fields": [FIELDS[FIELD_NAMES.index(name)] for name in NAMES], "missing": MISSING,
                  "point_bytes": len(NAMES) * len(cycles) * 2}
        text = json.dumps(header, separators=(",", ":")).encode()
        start = len(MAGIC) + 4 + len(text)
        offset = (start + 7) // 8 * 8
        # (field, cycle, lat, lon) -> (lat, lon, field, cycle)
        packed = np.stack([np.stack([self.cycles[cycle][name] for cycle in cycles]) for name in NAMES])
        return MAGIC + struct.pack("<I", len(text)) + text + b"\0" * (offset - start) + \
            np.ascontiguousarray(packed.transpose(2, 3, 0, 1)).astype("<i2").tobytes()

    @classmethod
    def decode(cls, blob):
        header, offset = split(blob)
        if header.get("format") != FORMAT or [field["name"] for field in header["fields"]] != list(NAMES):
            raise ValueError("Analysis file fields changed")
        shape = (len(header["lat"]), len(header["lon"]), len(NAMES), len(header["cycles"]))
        raw = np.frombuffer(blob, dtype="<i2", offset=offset, count=int(np.prod(shape))).reshape(shape)
        return cls(header["model"], header["lat"], header["lon"],
                   {cycle: {name: raw[:, :, f, k].copy() for f, name in enumerate(NAMES)}
                    for k, cycle in enumerate(header["cycles"])})
