"""Upper-air forecast fields for radiosonde verification.

The sonde drifts (often 50-150 km downwind by 300 hPa), so the model is read at each level's
reported position, which is known only after the launch. Each 00/12 UTC cycle is therefore cut once,
soon after it is published (ICON and CMC files leave their servers within a day), to a native-grid
box around the Korean sonde stations and kept until it is verified.

Pack (gzip): b"CDSVUPR1", uint32 header length, JSON header, then int16 [field][lead][lat][lon].
Fields: t850, t700, td700 (degC), z500 (gpm), u850, v850, u_top, v_top (m/s). The top wind is the top
chart's: 300 hPa from November to April, 200 hPa otherwise (``policy.top_level`` of the cycle; 12-26, user). Packs cut
before have 250 hPa wind instead, which is no longer read: their top wind is missing. Packs without ``humidity`` in the
header (before 12-29) hold too moist a td700 where the source gives RH over ice (``RH_OVER_ICE``); reading corrects it.

Sources: the chart pipeline's providers (byte-range GRIB) for AIFS, GFS, AIGFS and CMC; ICON
remapped to 0.125 deg over the box only; UKMO from its native NetCDF. ECMWF 00/12 UTC is cut by the
meteogram collector from the KMA APIHUB e010 gb1 files it downloads anyway (they hold gh/t/r/u/v on
25 pressure levels, checked 12-18); the 0.1 deg open-data ``-pl`` file only fills a cycle the
meteogram missed. KIM comes from the APIHUB box API's pressure group (``data=P``, user 12-18); its
variable names are KMA's documented ones (``KIM_NAMES``); ``probe-kma-kim-upper`` shows the layout.
"""
import gzip
import json
import struct

import numpy as np

from .. import apihub_aux, policy, sources as base
from ..meteogram.grid import box_slices, quantize, dequantize
from .scores import MODEL_MAX_LEAD

MAGIC = b"CDSVUPR1"
FORMAT = 1
# Korean sonde stations lie in 33-38N, 124.5-130E; the box leaves room for drift, mostly eastward.
BOX = {"south": 31.5, "north": 40.5, "west": 122.5, "east": 134.0}
ICON_BOUNDS = (31.25, 40.75, 122.25, 134.25)
FIELDS = (("t850", 0.01), ("t700", 0.01), ("td700", 0.01), ("z500", 1.0),
          ("u850", 0.01), ("v850", 0.01), ("u_top", 0.01), ("v_top", 0.01))
FIELD_NAMES = tuple(name for name, _ in FIELDS)
COMMON_KEYS = ("temperature_850", "temperature_700", "specific_humidity_700", "geopotential_500",
               "wind_u_850", "wind_v_850")
MODELS = ("ecmwf", "aifs", "gfs", "aigfs", "cmc", "icon", "ukmo", "kim")
MAX_LEAD = MODEL_MAX_LEAD
# KIM pressure-group variable names: KMA "KIM 표준화 데이터 변수목록" (user 12-18) gives hgt (m), T (K),
# u, v (m/s), rh (%) on 24 levels 1000-50 hPa. The first name is the documented one; the rest are
# only tried if the API answers "변수 없음".
KIM_NAMES = {"t": ("T", "t"), "rh": ("rh", "RH"), "gh": ("hgt", "gh", "z"), "u": ("u", "U"), "v": ("v", "V")}
LEVEL_NAMES = ("lev", "level", "plev", "pres", "pressure", "isobaric", "p", "z")
# Box API area around the sonde box (one row/column beyond each edge).
KIM_AREA = {"lon1": "122.4", "lat1": "31.4", "lon2": "134.1", "lat2": "40.6"}
G = 9.80665


def leads(model):
    return list(range(12, MAX_LEAD[model] + 1, 12))


def top_keys(cycle):
    top = policy.top_level(cycle)
    return f"wind_u_{top}", f"wind_v_{top}"


def source_keys(cycle):
    """The chart-pipeline keys a pack of ``cycle`` is made of."""
    return *COMMON_KEYS, *top_keys(cycle)


def dewpoint_of(vapour):
    """degC over water, as a radiosonde reports it, from the vapour pressure (Pa)."""
    gamma = np.log(vapour / 611.2)
    return 243.5 * gamma / (17.67 - gamma)


def dewpoint_c(q, pressure_pa):
    q = np.clip(np.asarray(q, dtype=np.float64), 1e-8, None)
    return dewpoint_of(q * pressure_pa / (0.622 + 0.378 * q))


# Below 0 degC these sources give RH over ice, or over a mixture down to -23 degC (12-29, user). Read as over water, the
# 700 hPa humidity was 12-15 % (ECMWF) and 3-28 % (KIM) above the same runs' own specific humidity. ICON and UKMO: over
# water; the others give the specific humidity itself.
RH_OVER_ICE = ("ecmwf", "kim")


def saturation(model, celsius):
    """Vapour pressure (Pa) that ``model`` calls 100 % RH."""
    from ..apihub_ecmwf import saturation_pressure
    if model == "ecmwf":
        return saturation_pressure(celsius + 273.15)
    ice = 611.21 * np.exp(22.587 * (celsius - 0.01) / (celsius + 273.85))
    return np.where(celsius < 0, ice, 611.2 * np.exp(17.67 * celsius / (celsius + 243.5)))


def dewpoint_from_rh(model, celsius, humidity):
    return dewpoint_of(np.clip(humidity, 0.1, None) / 100.0 * saturation(model, celsius))


def dewpoint_again(model, celsius, dewpoint):
    """The dewpoint (degC) of a humidity over ice that was read as over water."""
    return dewpoint_from_rh(model, celsius, 100 * np.exp(17.67 * (dewpoint / (dewpoint + 243.5) - celsius / (celsius + 243.5))))


def physical(fields, cycle):
    """Chart-pipeline keys (K, kg/kg, m2/s2, m/s) -> pack fields."""
    u_top, v_top = top_keys(cycle)
    return {"t850": fields["temperature_850"] - 273.15, "t700": fields["temperature_700"] - 273.15,
            "td700": dewpoint_c(fields["specific_humidity_700"], 70000.0),
            "z500": fields["geopotential_500"] / G,
            "u850": fields["wind_u_850"], "v850": fields["wind_v_850"],
            "u_top": fields[u_top], "v_top": fields[v_top]}


def from_kma_ecmwf(fields, cycle):
    """KMA APIHUB e010 pressure-level fields (t K, r %, gh gpm, u/v m/s) -> (lat, lon, pack fields)."""
    lat, lon, values = boxed(fields)
    u_top, v_top = top_keys(cycle)
    t700 = values["temperature_700"] - 273.15
    return lat, lon, {"t850": values["temperature_850"] - 273.15, "t700": t700,
                      "td700": dewpoint_from_rh("ecmwf", t700, values["relative_humidity_700"]), "z500": values["geopotential_height_500"],
                      "u850": values["wind_u_850"], "v850": values["wind_v_850"],
                      "u_top": values[u_top], "v_top": values[v_top]}


def merge_pack(blob, model, cycle, collected, meta=None):
    """Add {lead: (lat, lon, fields)} to an encoded pack (or a new one); returns the pack or None."""
    pack = UpperPack.decode(blob) if blob else None
    for lead, (lat, lon, fields) in sorted(collected.items()):
        if lead not in leads(model):
            continue
        if pack is None:
            pack = UpperPack(model, cycle, lat, lon, leads(model), meta=meta)
        elif not (np.allclose(pack.latitude, lat) and np.allclose(pack.longitude, lon)):
            raise ValueError("Upper-air box changed within a cycle")
        pack.set_lead(lead, fields)
    return pack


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
                             "fields": [{"name": name, "scale": scale} for name, scale in FIELDS],
                             "humidity": "water", **self.meta},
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
        names = [f["name"] for f in header["fields"]]
        if header.get("format") != FORMAT or names not in (list(FIELD_NAMES), [*FIELD_NAMES[:-2], "u250", "v250"]):
            raise ValueError("Unsupported upper-air pack")
        shape = (len(FIELDS), len(header["leads"]), len(header["lat"]), len(header["lon"]))
        ints = np.frombuffer(raw, dtype="<i2", offset=12 + length).reshape(shape)
        data = np.stack([dequantize(ints[f], scale) for f, (_, scale) in enumerate(FIELDS)])
        if names[-1] == "v250":
            data[-2:] = np.nan
        meta = {key: value for key, value in header.items()
                if key not in {"format", "model", "cycle", "lat", "lon", "leads", "fields", "humidity"}}
        model = header["model"]
        if "humidity" not in header and model in RH_OVER_ICE and (model != "ecmwf" or "KMA" in meta.get("source", "")):
            t, td = (data[FIELD_NAMES.index(name)] for name in ("t700", "td700"))   # ECMWF's open data has the specific humidity
            data[FIELD_NAMES.index("td700")] = dewpoint_again(model, t, td)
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
        if model == "kim":
            self.provider = None
        elif model == "ecmwf":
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
        if self.model == "kim":
            return self.kim(cycle, lead)
        if self.model == "ukmo":
            fields = self.ukmo(cycle, lead)
        else:
            if self.model != "icon":
                self.client.context = {"model": self.model, "cycle": cycle, "hour": lead, "source_kind": "verify"}
            fields = self.provider.fetch(cycle, lead, set(source_keys(cycle)))
        lat, lon, values = boxed({key: fields[key] for key in source_keys(cycle)})
        return lat, lon, physical(values, cycle)

    def ukmo(self, cycle, lead):
        from ..ukmo import NativeReader
        if self.reader is None or self.reader.cycle != cycle:
            self.reader = NativeReader(self.client.root / "ukmo-native", cycle,
                                       bounds=(BOX["south"] - 0.5, BOX["north"] + 0.5, BOX["west"] - 0.5, BOX["east"] + 0.5))
        read = lambda token, levels, unit: self.reader.field(lead, token, levels, unit=unit)[0]
        heights = read("geopotential_height_on_pressure_levels", (500,), "m")
        temperature = read("temperature_on_pressure_levels", (850, 700), "K")
        humidity = read("relative_humidity_on_pressure_levels", (700,), "1")
        winds = 850, policy.top_level(cycle)
        speed = read("wind_speed_on_pressure_levels", winds, "m s-1")
        direction = read("wind_direction_on_pressure_levels", winds, "degrees")
        lat, lon = heights["latitude"], heights["longitude"]
        decoded = lambda values: base.Decoded(np.asarray(values, dtype=np.float64), lat, lon, {})
        t700 = temperature["value_700"]
        # Specific humidity from RH (fraction) at 700 hPa, Bolton saturation over water.
        es = 611.2 * np.exp(17.67 * (t700 - 273.15) / (t700 - 29.65))
        e = np.clip(humidity["value_700"], 0.001, 1.0) * es
        q = 0.622 * e / (70000.0 - 0.378 * e)
        fields = {"temperature_850": decoded(temperature["value_850"]), "temperature_700": decoded(t700),
                  "specific_humidity_700": decoded(q), "geopotential_500": decoded(heights["value_500"] * G)}
        for level in winds:
            rad = np.deg2rad(direction[f"value_{level}"])
            fields[f"wind_u_{level}"] = decoded(-speed[f"value_{level}"] * np.sin(rad))
            fields[f"wind_v_{level}"] = decoded(-speed[f"value_{level}"] * np.cos(rad))
        return fields

    # --- KIM (APIHUB box API, pressure group) -------------------------------------------------
    def kim_api(self):
        if getattr(self, "_kim", None) is None:
            import os
            import requests
            from ..meteogram.kim_api import KimApi
            self._session = requests.Session()
            self._kim = KimApi(self._session, apihub_aux.small_keys())
            self._kim_names = {}
            previous = getattr(self, "cleanup", None)

            def cleanup():
                self._session.close()
                if previous:
                    previous()
            self.cleanup = cleanup
        return self._kim

    def kim_field(self, cycle, lead, kind, levels):
        """{level: Decoded} of one KIM pressure-group variable; the name is the first candidate the API knows."""
        from ..meteogram.kim_api import KimUnknownVariable
        api = self.kim_api()
        names = [self._kim_names[kind]] if kind in self._kim_names else list(KIM_NAMES[kind])
        for name in names:
            # The pressure group needs lvl_lst (probe 12-18: without it "요청한 등압면을 찾을 수 없음");
            # one call per level.
            result = {}
            try:
                for level in levels:
                    lat, lon, values = api.get(cycle, lead, name, data="P", area=KIM_AREA,
                                               extra={"lvl_lst": str(level)},
                                               reader=lambda body, var, level=level: read_levels(body, var, (level,)))
                    result[level] = base.Decoded(values[level], lat, lon, {})
            except KimUnknownVariable:
                continue
            self._kim_names[kind] = name
            return result
        raise ValueError(f"KIM pressure group has none of {KIM_NAMES[kind]}")

    def kim(self, cycle, lead):
        t = self.kim_field(cycle, lead, "t", (850, 700))
        rh = self.kim_field(cycle, lead, "rh", (700,))[700]
        gh = self.kim_field(cycle, lead, "gh", (500,))[500]
        top = policy.top_level(cycle)
        u = self.kim_field(cycle, lead, "u", (850, top))
        v = self.kim_field(cycle, lead, "v", (850, top))
        return kim_pack({"t850": t[850], "t700": t[700], "rh700": rh, "gh500": gh, "u850": u[850], "v850": v[850],
                         "u_top": u[top], "v_top": v[top]})


def kim_pack(fields):
    """{t850, t700, rh700, gh500, u850, v850, u_top, v_top: Decoded} from the KIM pressure group -> (lat, lon, pack fields).
    Shared with the meteogram collector, which cuts the same calls at the verification leads (12-21)."""
    fields = dict(fields)
    fields["z500"] = fields.pop("gh500")
    lat, lon, values = boxed(fields)
    kelvin = lambda array: array - 273.15 if np.nanmean(array) > 150 else array
    t700 = kelvin(values["t700"])
    rh700 = values["rh700"] * (100.0 if np.nanmax(values["rh700"]) <= 1.5 else 1.0)
    z500 = values["z500"] / G if np.nanmean(values["z500"]) > 20000 else values["z500"]
    return lat, lon, {"t850": kelvin(values["t850"]), "t700": t700, "td700": dewpoint_from_rh("kim", t700, rh700),
                      "z500": z500, "u850": values["u850"], "v850": values["v850"],
                      "u_top": values["u_top"], "v_top": values["v_top"]}


def read_levels(body, name, levels):
    """(lat, lon, {level hPa: values}) from a box-API NetCDF whose variable has a pressure dimension."""
    import io
    import h5py
    from ..meteogram.kim import unpack
    with h5py.File(io.BytesIO(body), "r") as data:
        lat = np.asarray(data["lat"][()], dtype=np.float64)
        lon = np.asarray(data["lon"][()], dtype=np.float64)
        variable = data[name]
        axis = next((data[key] for key in LEVEL_NAMES if key in data and data[key].ndim == 1), None)
        raw = np.asarray(variable[()])
        raw = raw.reshape((-1,) + raw.shape[-2:])
        if axis is None and raw.shape[0] == 1 and len(levels) == 1:
            pressure = np.array([float(levels[0])])  # one level asked with lvl_lst, no axis returned
        elif axis is None:
            raise ValueError(f"KIM {name} has no pressure axis")
        else:
            pressure = np.asarray(axis[()], dtype=np.float64)
        if np.nanmax(pressure) > 2000:  # Pa
            pressure = pressure / 100.0
        if raw.shape[0] != len(pressure):
            raise ValueError(f"KIM {name} levels do not match its pressure axis")
        result = {}
        for level in levels:
            matches = np.flatnonzero(np.isclose(pressure, level))
            if not len(matches):
                raise ValueError(f"KIM {name} has no {level} hPa")
            result[level] = unpack(_Slice(variable, raw[matches[0]]))
    flip = lat[0] > lat[-1]
    if flip:
        lat = lat[::-1]
        result = {level: values[::-1] for level, values in result.items()}
    return np.round(lat, 4), np.round(lon, 4), result


class _Slice:
    """One level of an h5py variable for ``kim.unpack`` (keeps its scale/offset/fill attributes)."""

    def __init__(self, variable, values):
        self.attrs, self._values = variable.attrs, values
        self.shape = values.shape

    def __getitem__(self, key):
        return self._values
