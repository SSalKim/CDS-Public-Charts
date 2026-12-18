"""Upper-air forecast fields for radiosonde verification.

The sonde drifts (often 50-150 km downwind by 250 hPa), so the model is read at each level's
reported position, which is known only after the launch. Each 00/12 UTC cycle is therefore cut once,
soon after it is published (ICON and CMC files leave their servers within a day), to a native-grid
box around the Korean sonde stations and kept until it is verified.

Pack (gzip): b"CDSVUPR1", uint32 header length, JSON header, then int16 [field][lead][lat][lon].
Fields: t850, t700, td700 (degC), z500 (gpm), u850, v850, u250, v250 (m/s).

Sources: the chart pipeline's providers (byte-range GRIB) for AIFS, GFS, AIGFS and CMC; ICON
remapped to 0.125 deg over the box only; UKMO from its native NetCDF; ECMWF from the 0.1 deg open
data pressure-level file (same values as the KMA APIHUB e010 file, ~3 MB per lead with byte ranges
instead of ~68 MB; verification waits days anyway). KIM has no upper-air source yet (the APIHUB box
API serves the single-level group only so far); its surface is verified.
"""
import gzip
import json
import struct

import numpy as np

from .. import sources as base
from ..meteogram.grid import box_slices, quantize, dequantize

MAGIC = b"CDSVUPR1"
FORMAT = 1
# Korean sonde stations lie in 33-38N, 124.5-130E; the box leaves room for drift, mostly eastward.
BOX = {"south": 31.5, "north": 40.5, "west": 122.5, "east": 134.0}
ICON_BOUNDS = (31.25, 40.75, 122.25, 134.25)
FIELDS = (("t850", 0.01), ("t700", 0.01), ("td700", 0.01), ("z500", 1.0),
          ("u850", 0.01), ("v850", 0.01), ("u250", 0.01), ("v250", 0.01))
FIELD_NAMES = tuple(name for name, _ in FIELDS)
SOURCE_KEYS = ("temperature_850", "temperature_700", "specific_humidity_700", "geopotential_500",
               "wind_u_850", "wind_v_850", "wind_u_250", "wind_v_250")
MODELS = ("ecmwf", "aifs", "gfs", "aigfs", "cmc", "icon", "ukmo")
MAX_LEAD = {"ecmwf": 240, "aifs": 240, "gfs": 240, "aigfs": 240, "cmc": 240, "icon": 180, "ukmo": 168}
G = 9.80665


def leads(model):
    return list(range(12, MAX_LEAD[model] + 1, 12))


def dewpoint_c(q, pressure_pa):
    q = np.clip(np.asarray(q, dtype=np.float64), 1e-8, None)
    vapour = q * pressure_pa / (0.622 + 0.378 * q)
    gamma = np.log(vapour / 611.2)
    return 243.5 * gamma / (17.67 - gamma)


def physical(fields):
    """Chart-pipeline keys (K, kg/kg, m2/s2, m/s) -> pack fields."""
    return {"t850": fields["temperature_850"] - 273.15, "t700": fields["temperature_700"] - 273.15,
            "td700": dewpoint_c(fields["specific_humidity_700"], 70000.0),
            "z500": fields["geopotential_500"] / G,
            "u850": fields["wind_u_850"], "v850": fields["wind_v_850"],
            "u250": fields["wind_u_250"], "v250": fields["wind_v_250"]}


class UpperPack:
    def __init__(self, model, cycle, latitude, longitude, lead_list, data=None, meta=None):
        self.model, self.cycle = model, cycle
        self.latitude = np.asarray(latitude, dtype=np.float64)
        self.longitude = np.asarray(longitude, dtype=np.float64)
        self.leads = [int(lead) for lead in lead_list]
        shape = (len(FIELDS), len(self.leads), len(self.latitude), len(self.longitude))
        self.data = np.full(shape, np.nan) if data is None else np.asarray(data, dtype=np.float64)
        if self.data.shape != shape:
            raise ValueError("Upper pack shape does not match its axes")
        self.meta = dict(meta or {})

    def filled(self):
        complete = np.isfinite(self.data).all(axis=(0, 2, 3))
        return [lead for lead, done in zip(self.leads, complete) if done]

    def set_lead(self, lead, fields):
        k = self.leads.index(lead)
        for f, name in enumerate(FIELD_NAMES):
            values = np.asarray(fields[name], dtype=np.float64)
            if values.shape != self.data.shape[2:]:
                raise ValueError(f"{name} does not match the upper box")
            self.data[f, k] = values

    def encode(self):
        header = json.dumps({"format": FORMAT, "model": self.model, "cycle": self.cycle,
                             "lat": [round(float(v), 5) for v in self.latitude],
                             "lon": [round(float(v), 5) for v in self.longitude], "leads": self.leads,
                             "fields": [{"name": name, "scale": scale} for name, scale in FIELDS], **self.meta},
                            separators=(",", ":")).encode()
        body = np.stack([quantize(self.data[f], scale) for f, (_, scale) in enumerate(FIELDS)]).astype("<i2").tobytes()
        return gzip.compress(MAGIC + struct.pack("<I", len(header)) + header + body, compresslevel=6, mtime=0)

    @classmethod
    def decode(cls, blob):
        raw = gzip.decompress(blob)
        if raw[:8] != MAGIC:
            raise ValueError("Not an upper-air pack")
        length = struct.unpack("<I", raw[8:12])[0]
        header = json.loads(raw[12:12 + length])
        if header.get("format") != FORMAT or [f["name"] for f in header["fields"]] != list(FIELD_NAMES):
            raise ValueError("Unsupported upper-air pack")
        shape = (len(FIELDS), len(header["leads"]), len(header["lat"]), len(header["lon"]))
        ints = np.frombuffer(raw, dtype="<i2", offset=12 + length).reshape(shape)
        data = np.stack([dequantize(ints[f], scale) for f, (_, scale) in enumerate(FIELDS)])
        meta = {key: value for key, value in header.items()
                if key not in {"format", "model", "cycle", "lat", "lon", "leads", "fields"}}
        return cls(header["model"], header["cycle"], header["lat"], header["lon"], header["leads"], data, meta)

    def at(self, name, lead, lat, lon):
        """Bilinear value at (lat, lon), or None outside the box or with a missing corner."""
        if lead not in self.leads:
            return None
        la, lo = self.latitude, self.longitude
        if not (la[0] <= lat <= la[-1] and lo[0] <= lon <= lo[-1]):
            return None
        j = min(max(int(np.searchsorted(la, lat, side="right")) - 1, 0), len(la) - 2)
        i = min(max(int(np.searchsorted(lo, lon, side="right")) - 1, 0), len(lo) - 2)
        wy = (lat - la[j]) / (la[j + 1] - la[j])
        wx = (lon - lo[i]) / (lo[i + 1] - lo[i])
        grid = self.data[FIELD_NAMES.index(name), self.leads.index(lead), j:j + 2, i:i + 2]
        if not np.isfinite(grid).all():
            return None
        return float((1 - wy) * ((1 - wx) * grid[0, 0] + wx * grid[0, 1]) + wy * ((1 - wx) * grid[1, 0] + wx * grid[1, 1]))


def boxed(fields):
    """{key: Decoded} on one grid -> (lat, lon, {key: array}) cut to BOX (ascending axes)."""
    reference = next(iter(fields.values()))
    for key, field in fields.items():
        if not (np.array_equal(field.latitude, reference.latitude) and np.array_equal(field.longitude, reference.longitude)):
            raise ValueError(f"Inconsistent grid for {key}")
    lat, lon = np.asarray(reference.latitude), np.asarray(reference.longitude)
    values = {key: np.asarray(field.values, dtype=np.float64) for key, field in fields.items()}
    if lat[0] > lat[-1]:
        lat = lat[::-1]
        values = {key: value[::-1] for key, value in values.items()}
    slices = box_slices(lat, lon, BOX)
    return lat[slices[0]], lon[slices[1]], {key: value[slices] for key, value in values.items()}


class FineEcmwfUpper(base.Provider):
    """ECMWF IFS open data 0.1 deg pressure-level file ``-pl`` (byte ranges through its .index)."""

    def __init__(self, client):
        super().__init__("ecmwf", client)

    def fetch(self, cycle, hour, wanted):
        self.client.context = {"model": "ecmwf", "cycle": cycle, "hour": hour, "source_kind": "verify"}
        relative = f"{cycle[:8]}/{cycle[8:]}z/ifs/0p1/oper/{cycle}0000-{hour}h-oper-fc-pl.grib2"
        return self._mirrors([f"{root}/{relative}" for root in base.ECMWF_BASES],
                             lambda url: self._ecmwf_file(url, cycle, hour, wanted))


class UpperSource:
    """``lead(cycle, lead)`` -> (lat, lon, {pack field: array}) for one model."""

    def __init__(self, model, client):
        if model not in MODELS:
            raise ValueError(f"No upper-air source for {model}")
        self.model, self.client = model, client
        if model == "ecmwf":
            self.provider = FineEcmwfUpper(client)
        elif model == "icon":
            from ..icon import IconProvider
            self.provider = IconProvider(client, bounds=ICON_BOUNDS)
        elif model == "ukmo":
            self.provider = None
            self.reader = None
        else:
            self.provider = base.Provider(model, client)

    def lead(self, cycle, lead):
        if self.model == "ukmo":
            fields = self.ukmo(cycle, lead)
        else:
            if self.model != "icon":
                self.client.context = {"model": self.model, "cycle": cycle, "hour": lead, "source_kind": "verify"}
            fields = self.provider.fetch(cycle, lead, set(SOURCE_KEYS))
        lat, lon, values = boxed({key: fields[key] for key in SOURCE_KEYS})
        return lat, lon, physical(values)

    def ukmo(self, cycle, lead):
        from ..ukmo import NativeReader
        if self.reader is None or self.reader.cycle != cycle:
            self.reader = NativeReader(self.client.root / "ukmo-native", cycle,
                                       bounds=(BOX["south"] - 0.5, BOX["north"] + 0.5, BOX["west"] - 0.5, BOX["east"] + 0.5))
        read = lambda token, levels, unit: self.reader.field(lead, token, levels, unit=unit)[0]
        heights = read("geopotential_height_on_pressure_levels", (500,), "m")
        temperature = read("temperature_on_pressure_levels", (850, 700), "K")
        humidity = read("relative_humidity_on_pressure_levels", (700,), "1")
        speed = read("wind_speed_on_pressure_levels", (850, 250), "m s-1")
        direction = read("wind_direction_on_pressure_levels", (850, 250), "degrees")
        lat, lon = heights["latitude"], heights["longitude"]
        decoded = lambda values: base.Decoded(np.asarray(values, dtype=np.float64), lat, lon, {})
        t700 = temperature["value_700"]
        # Specific humidity from RH (fraction) at 700 hPa, Bolton saturation over water.
        es = 611.2 * np.exp(17.67 * (t700 - 273.15) / (t700 - 29.65))
        e = np.clip(humidity["value_700"], 0.001, 1.0) * es
        q = 0.622 * e / (70000.0 - 0.378 * e)
        fields = {"temperature_850": decoded(temperature["value_850"]), "temperature_700": decoded(t700),
                  "specific_humidity_700": decoded(q), "geopotential_500": decoded(heights["value_500"] * G)}
        for level in (850, 250):
            rad = np.deg2rad(direction[f"value_{level}"])
            fields[f"wind_u_{level}"] = decoded(-speed[f"value_{level}"] * np.sin(rad))
            fields[f"wind_v_{level}"] = decoded(-speed[f"value_{level}"] * np.cos(rad))
        return fields
