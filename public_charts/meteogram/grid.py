"""Korea-box grid time-series file and the KMA station grid-point rule.

File layout (little-endian):
  0   8 bytes  magic b"CDSMGRD1"
  8   uint32   header length H
  12  H bytes  UTF-8 JSON header
  data_offset = 12 + H rounded up to 8
  data: points in row-major order (latitude south->north, longitude west->east); each point holds
        int16[fields][leads] (field-major), so one Range request returns a point's whole series.

The browser reads the header (axes, terrain, land mask), picks one grid point with ``select_point``'s
rule, then reads ``point_bytes`` at ``data_offset + (j*len(lon)+i)*point_bytes``.
"""
import json
import math
import struct

import numpy as np

MAGIC = b"CDSMGRD1"
FORMAT = 1
MISSING = -32768
LIMIT = 32767
# Korea box decided 12-13: South Korea with its islands (Baengnyeong, Gageo, Mara, Ulleung, Dokdo).
BOX = {"south": 33.0, "north": 38.7, "west": 124.5, "east": 132.0}
FIELDS = (
    {"name": "t2m", "unit": "degC", "scale": 0.01},
    {"name": "td2m", "unit": "degC", "scale": 0.01},
    {"name": "u10", "unit": "m/s", "scale": 0.01},
    {"name": "v10", "unit": "m/s", "scale": 0.01},
    {"name": "mslp", "unit": "hPa", "scale": 0.1},
    # Accumulated over the interval that ends at this lead and starts at the previous lead.
    {"name": "precip", "unit": "mm", "scale": 0.01},
    # 2 m maximum/minimum temperature over the window that ends at this lead and starts at the
    # header's ``extreme_start`` hour for this lead (the source's own window, 12-18). Optional: a
    # lead without them (lead 0, a source window that does not end there, AIFS/AIGFS) is complete.
    {"name": "tmax", "unit": "degC", "scale": 0.01, "optional": True},
    {"name": "tmin", "unit": "degC", "scale": 0.01, "optional": True},
    # Pressure-level fields (12-19, user: 925/850/700 hPa temperature, 925/850 hPa wind, 500 hPa
    # height). Optional like tmax/tmin: a model or lead without them still publishes its surface.
    {"name": "t925", "unit": "degC", "scale": 0.01, "optional": True},
    {"name": "u925", "unit": "m/s", "scale": 0.01, "optional": True},
    {"name": "v925", "unit": "m/s", "scale": 0.01, "optional": True},
    {"name": "t850", "unit": "degC", "scale": 0.01, "optional": True},
    {"name": "u850", "unit": "m/s", "scale": 0.01, "optional": True},
    {"name": "v850", "unit": "m/s", "scale": 0.01, "optional": True},
    {"name": "t700", "unit": "degC", "scale": 0.01, "optional": True},
    {"name": "z500", "unit": "gpm", "scale": 1.0, "optional": True},
)
FIELD_NAMES = tuple(field["name"] for field in FIELDS)
REQUIRED = tuple(index for index, field in enumerate(FIELDS) if not field.get("optional"))
REQUIRED_NAMES = tuple(FIELDS[index]["name"] for index in REQUIRED)
UPPER_NAMES = ("t925", "u925", "v925", "t850", "u850", "v850", "t700", "z500")
UPPER_FIELD_NAMES = ("t925", "u925", "v925", "t850", "u850", "v850", "t700", "z500")
# Files hold the required fields in this order, then only the optional fields that have any data
# (files written before 12-18 hold only the first six). Readers map the rest by name.
LEGACY_FIELD_NAMES = FIELD_NAMES[:6]
# Candidates whose elevation difference is within this of the smallest count as equal and the
# nearer one wins, so a far point cannot win by a few metres (user rule 12-13, option (b)).
# The collector may override it with METEOGRAM_TIE_M; the value used is written to each header.
TIE_TOLERANCE_M = 50.0
LAND_THRESHOLD = 0.5
EARTH_RADIUS_KM = 6371.0


def box_slices(latitude, longitude, box=BOX):
    """Index ranges that keep the box plus the grid row/column just outside each edge."""
    lat, lon = np.asarray(latitude), np.asarray(longitude)
    if np.any(np.diff(lat) <= 0) or np.any(np.diff(lon) <= 0):
        raise ValueError("Grid axes must be strictly increasing")
    def bounds(axis, low, high):
        start = int(np.searchsorted(axis, low, side="right")) - 1
        stop = int(np.searchsorted(axis, high, side="left")) + 1
        if start < 0 or stop > len(axis):
            raise ValueError("Grid does not cover the meteogram box")
        return slice(start, stop)
    return bounds(lat, box["south"], box["north"]), bounds(lon, box["west"], box["east"])


def distance_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def select_point(latitude, longitude, terrain, land, lat, lon, elevation, *, tie_m=TIE_TOLERANCE_M):
    """KMA station rule: among the 4 surrounding points keep land points, take the smallest
    |model terrain - station elevation| (differences within ``tie_m`` tie, nearer wins);
    with no land point take the nearest. Returns (j, i, details)."""
    latitude, longitude = np.asarray(latitude), np.asarray(longitude)
    if not (latitude[0] <= lat <= latitude[-1] and longitude[0] <= lon <= longitude[-1]):
        raise ValueError("Point is outside the grid")
    j0 = min(max(int(np.searchsorted(latitude, lat, side="right")) - 1, 0), len(latitude) - 2)
    i0 = min(max(int(np.searchsorted(longitude, lon, side="right")) - 1, 0), len(longitude) - 2)
    candidates = []
    for j in (j0, j0 + 1):
        for i in (i0, i0 + 1):
            candidates.append({"j": j, "i": i,
                               "distance_km": distance_km(lat, lon, float(latitude[j]), float(longitude[i])),
                               "terrain_m": float(terrain[j][i]),
                               "land": float(land[j][i]) >= LAND_THRESHOLD})
    pool = [item for item in candidates if item["land"]]
    if pool and elevation is not None:
        for item in pool:
            item["elevation_diff_m"] = abs(item["terrain_m"] - float(elevation))
        best = min(item["elevation_diff_m"] for item in pool)
        pool = [item for item in pool if item["elevation_diff_m"] - best <= tie_m]
        rule = "land_min_elevation_diff"
    elif pool:
        rule = "land_nearest"
    else:
        pool, rule = candidates, "all_sea_nearest"
    chosen = min(pool, key=lambda item: (item["distance_km"], item["j"], item["i"]))
    return chosen["j"], chosen["i"], {"rule": rule, "lat": round(float(latitude[chosen["j"]]), 4),
                                      "lon": round(float(longitude[chosen["i"]]), 4),
                                      "terrain_m": round(chosen["terrain_m"], 1), "land": chosen["land"],
                                      "distance_km": round(chosen["distance_km"], 2)}


def quantize(values, scale):
    values = np.asarray(values, dtype=np.float64)
    result = np.full(values.shape, MISSING, dtype=np.int16)
    finite = np.isfinite(values)
    result[finite] = np.clip(np.rint(values[finite] / scale), -LIMIT, LIMIT).astype(np.int16)
    return result


def dequantize(values, scale):
    values = np.asarray(values)
    result = values.astype(np.float64) * scale
    result[values == MISSING] = np.nan
    return result


class GridSeries:
    """One model cycle: static terrain/land and data[field, lead, lat, lon] in physical units (NaN = missing)."""

    def __init__(self, model, cycle, latitude, longitude, leads, terrain, land, *, data=None, meta=None,
                 extreme_start=None):
        self.model, self.cycle = model, cycle
        self.latitude = np.asarray(latitude, dtype=np.float64)
        self.longitude = np.asarray(longitude, dtype=np.float64)
        self.leads = [int(lead) for lead in leads]
        shape = (len(FIELDS), len(self.leads), len(self.latitude), len(self.longitude))
        self.terrain = np.asarray(terrain, dtype=np.float64).reshape(shape[2:])
        self.land = np.asarray(land, dtype=np.float64).reshape(shape[2:])
        self.data = np.full(shape, np.nan) if data is None else np.asarray(data, dtype=np.float64)
        if self.data.shape != shape:
            raise ValueError("Grid data shape does not match its axes")
        self.meta = dict(meta or {})
        self.extreme_start = [None] * len(self.leads) if extreme_start is None else list(extreme_start)
        if len(self.extreme_start) != len(self.leads):
            raise ValueError("extreme_start does not match the leads")

    def filled(self):
        """Leads whose every required field holds data (tmax/tmin are optional)."""
        complete = np.isfinite(self.data[list(REQUIRED)]).all(axis=(0, 2, 3))
        return [lead for lead, done in zip(self.leads, complete) if done]

    def set_lead(self, lead, fields):
        """``fields``: every required field, optionally tmax/tmin with ``extreme_start`` (hour)."""
        k = self.leads.index(lead)
        start = fields.get("extreme_start")
        has_extremes = "tmax" in fields and np.isfinite(np.asarray(fields["tmax"], dtype=np.float64)).any()
        if has_extremes and (start is None or not 0 <= int(start) < lead):
            raise ValueError(f"tmax/tmin at +{lead}h need a window start before the lead")
        for f, field in enumerate(FIELDS):
            name = field["name"]
            if name not in fields and field.get("optional"):
                self.data[f, k] = np.nan
                continue
            values = np.asarray(fields[name], dtype=np.float64)
            if values.shape != self.data.shape[2:]:
                raise ValueError(f"{name} does not match the grid")
            self.data[f, k] = values
        self.extreme_start[k] = int(start) if has_extremes else None

    def upper_missing(self, lead):
        """True when the lead holds none of the optional pressure-level fields."""
        k = self.leads.index(lead)
        upper = [f for f, field in enumerate(FIELDS) if field["name"] in UPPER_NAMES]
        return not np.isfinite(self.data[upper, k]).any()

    def set_upper(self, lead, fields):
        """Add pressure-level fields to a lead that is already filled."""
        k = self.leads.index(lead)
        for f, field in enumerate(FIELDS):
            if field["name"] in UPPER_NAMES and field["name"] in fields:
                values = np.asarray(fields[field["name"]], dtype=np.float64)
                if values.shape != self.data.shape[2:]:
                    raise ValueError(f"{field['name']} does not match the grid")
                self.data[f, k] = values

    def series(self, j, i):
        return {name: self.data[f, :, j, i] for f, name in enumerate(FIELD_NAMES)}

    def stored(self):
        """Indices of the fields a file holds: every required one, optional ones with any data."""
        return [f for f, field in enumerate(FIELDS)
                if not field.get("optional") or np.isfinite(self.data[f]).any()]

    def header(self):
        return {"format": FORMAT, "model": self.model, "cycle": self.cycle,
                "lat": [round(float(v), 5) for v in self.latitude],
                "lon": [round(float(v), 5) for v in self.longitude],
                "leads": self.leads, "filled": self.filled(), "fields": [FIELDS[f] for f in self.stored()],
                "missing": MISSING,
                "layout": "point-major int16[fields][leads], points row-major lat south->north, lon west->east",
                "point_bytes": len(self.stored()) * len(self.leads) * 2,
                "terrain": [int(round(v)) for v in self.terrain.ravel()],
                "land": [1 if v >= LAND_THRESHOLD else 0 for v in self.land.ravel()],
                "land_threshold": LAND_THRESHOLD, "tie_tolerance_m": TIE_TOLERANCE_M,
                "extreme_start": self.extreme_start, **self.meta}
        # self.meta may override tie_tolerance_m with the collector's configured value.

    def encode(self):
        header = json.dumps(self.header(), ensure_ascii=False, separators=(",", ":")).encode()
        start = len(MAGIC) + 4 + len(header)
        offset = (start + 7) // 8 * 8
        packed = np.stack([quantize(self.data[f], FIELDS[f]["scale"]) for f in self.stored()])
        # (field, lead, lat, lon) -> (lat, lon, field, lead): one contiguous record per point.
        body = np.ascontiguousarray(packed.transpose(2, 3, 0, 1)).astype("<i2").tobytes()
        return MAGIC + struct.pack("<I", len(header)) + header + b"\0" * (offset - start) + body

    @classmethod
    def decode(cls, blob):
        if blob[:8] != MAGIC:
            raise ValueError("Not a meteogram grid file")
        length = struct.unpack("<I", blob[8:12])[0]
        header = json.loads(blob[12:12 + length].decode())
        if header.get("format") != FORMAT:
            raise ValueError("Unsupported meteogram grid format")
        offset = (12 + length + 7) // 8 * 8
        ny, nx, nl = len(header["lat"]), len(header["lon"]), len(header["leads"])
        stored = header["fields"]
        names = tuple(field["name"] for field in stored)
        rest = names[len(LEGACY_FIELD_NAMES):]
        optional = {field["name"] for field in FIELDS if field.get("optional")}
        if names[:len(LEGACY_FIELD_NAMES)] != LEGACY_FIELD_NAMES or not set(rest) <= optional or len(set(rest)) != len(rest):
            raise ValueError("Meteogram grid fields changed")
        raw = np.frombuffer(blob, dtype="<i2", offset=offset, count=ny * nx * len(stored) * nl)
        raw = raw.reshape(ny, nx, len(stored), nl).transpose(2, 3, 0, 1)
        data = np.full((len(FIELDS), nl, ny, nx), np.nan)
        for f, field in enumerate(stored):
            data[FIELD_NAMES.index(field["name"])] = dequantize(raw[f], field["scale"])
        static = {"format", "model", "cycle", "lat", "lon", "leads", "filled", "fields", "missing", "layout",
                  "point_bytes", "terrain", "land", "land_threshold", "extreme_start"}
        return cls(header["model"], header["cycle"], header["lat"], header["lon"], header["leads"],
                   header["terrain"], header["land"], data=data, extreme_start=header.get("extreme_start"),
                   meta={key: value for key, value in header.items() if key not in static})
