"""Surface fields for meteograms from the existing native GRIB providers (phase 1: ECMWF, AIFS, GFS, CMC).

Every field is cut to the meteogram box on the model's finest public grid; nothing is regridded,
except GFS mean sea-level pressure (see below).

GFS uses the surface-flux file on the model's own Gaussian grid (T1534, ~0.117 deg) rather than the
0.25 deg pgrb2: 2 m temperature, 10 m wind, land mask and terrain come from it directly; dewpoint
is computed from 2 m specific humidity and surface pressure; precipitation integrates PRATE like the
chart pipeline. sflux has no MSLP, so the smooth pgrb2 PRMSL is bilinearly interpolated onto it.

Precipitation at a lead is the amount since the previous lead in the model's lead list
(``sources.collect_rainfall``), so the browser can draw 3 h or 6 h bars without differencing.
"""
import numpy as np
import requests

from .. import sources as base
from .grid import FIELD_NAMES, box_slices

MODELS = ("ecmwf", "aifs", "gfs", "cmc")
SURFACE = ("temperature_2m", "dewpoint_2m", "wind_u_10m", "wind_v_10m", "pressure_msl")
GFS_SFLUX = ("temperature_2m", "specific_humidity_2m", "surface_pressure", "wind_u_10m", "wind_v_10m")
CMC_LAND_PARTS = ("LandWaterMask_Sfc", "Land-SeaMask_Sfc", "LandSeaMask_Sfc", "LAND_Sfc")
CYCLE_HOURS = {"ecmwf": (0, 6, 12, 18), "aifs": (0, 6, 12, 18), "gfs": (0, 6, 12, 18), "cmc": (0, 12)}
# Hours after the cycle before the first file can exist (mirrors the chart pipeline's waits).
FIRST_FILE_DELAY_HOURS = {"ecmwf": 5.5, "aifs": 5.0, "gfs": 3.5, "cmc": 3.5}
GRID_NOTE = {"ecmwf": "open data 0.25 deg", "aifs": "open data 0.25 deg",
             "gfs": "sflux Gaussian T1534 (~0.117 deg); MSLP bilinear from pgrb2 0.25 deg",
             "cmc": "GDPS 0.15 deg"}


def leads(model, cycle):
    hour = int(cycle[8:])
    if model == "ecmwf":
        # Open data: 00/12 run to 360 h (3-hourly to 144 h, then 6-hourly); 06/18 stop at 144 h.
        return list(range(0, 145, 3)) + (list(range(150, 361, 6)) if hour in (0, 12) else [])
    if model == "aifs":
        return list(range(0, 361, 6))
    if model == "gfs":
        return list(range(0, 361, 3))
    if model == "cmc":
        return list(range(0, 241, 3))
    raise ValueError(f"Meteogram has no source for {model}")


def previous_lead(model, cycle, lead):
    plan = leads(model, cycle)
    position = plan.index(lead)
    return plan[position - 1] if position else None


def _check_grid(fields):
    reference = next(iter(fields.values()))
    for key, field in fields.items():
        if not (np.array_equal(field.latitude, reference.latitude) and np.array_equal(field.longitude, reference.longitude)):
            raise ValueError(f"Inconsistent grid for {key}")
    return reference


def _box(fields):
    reference = _check_grid(fields)
    slices = box_slices(reference.latitude, reference.longitude)
    lat, lon = reference.latitude[slices[0]], reference.longitude[slices[1]]
    return lat, lon, {key: np.asarray(field.values, dtype=np.float64)[slices] for key, field in fields.items()}


def dewpoint_from_specific_humidity(q, pressure_pa):
    """Dewpoint (K) from specific humidity (kg/kg) and pressure (Pa), Magnus over water (Bolton 1980)."""
    q = np.clip(np.asarray(q, dtype=np.float64), 1e-8, None)
    vapour = q * np.asarray(pressure_pa, dtype=np.float64) / (0.622 + 0.378 * q)
    gamma = np.log(vapour / 611.2)
    return 243.5 * gamma / (17.67 - gamma) + 273.15


def bilinear(field, latitude, longitude):
    """Bilinear values of a regular lat/lon ``field`` (ascending axes) at the target axes."""
    values = np.asarray(field.values, dtype=np.float64)
    along_lon = np.stack([np.interp(longitude, field.longitude, row) for row in values])
    return np.stack([np.interp(latitude, field.latitude, column) for column in along_lon.T], axis=1)


def physical(fields):
    """Boxed source keys (K, Pa, mm) -> meteogram fields (degC, hPa, mm)."""
    result = {"t2m": fields["temperature_2m"] - 273.15, "td2m": fields["dewpoint_2m"] - 273.15,
              "u10": fields["wind_u_10m"], "v10": fields["wind_v_10m"], "mslp": fields["pressure_msl"] / 100.0,
              "precip": np.maximum(fields["precipitation"], 0.0)}
    return {name: result[name] for name in FIELD_NAMES}


class MeteogramSource:
    """Fetches one model's static fields and lead fields through the chart pipeline's HTTP cache."""

    def __init__(self, model, client):
        if model not in MODELS:
            raise ValueError(f"Meteogram has no source for {model}")
        self.model, self.client = model, client
        self.provider = base.Provider(model, client)

    def static(self, cycle):
        """(lat, lon, terrain_m, land_fraction, land_source) on the box grid."""
        if self.model in ("ecmwf", "aifs"):
            fields = self.provider.fetch(cycle, 0, {"terrain_height", "land_mask"})
            source = f"{self.model} lsm"
        elif self.model == "gfs":
            fields = self.provider.sflux_surface(cycle, 0, {"terrain_height", "land_mask"})
            source = "gfs sflux LAND"
        else:
            fields = self.provider.canada(cycle, 0, {"terrain_height"})
            land, source = self._cmc_land(cycle, fields["terrain_height"])
            fields["land_mask"] = land
        lat, lon, boxed = _box(fields)
        return lat, lon, boxed["terrain_height"], boxed["land_mask"], source

    def lead(self, cycle, lead):
        if self.model == "gfs":
            fields = self.provider.sflux_surface(cycle, lead, set(GFS_SFLUX))
        elif self.model in ("ecmwf", "aifs"):
            fields = self.provider.fetch(cycle, lead, set(SURFACE))
        else:
            fields = self.provider.canada(cycle, lead, set(SURFACE))
        reference = _check_grid(fields)
        previous = previous_lead(self.model, cycle, lead)
        if previous is None:
            rain = np.zeros_like(reference.values, dtype=np.float64)
        else:
            rain, rain_reference, _ = base.collect_rainfall(self.provider, cycle, lead, lead - previous)
            _check_grid({"surface": reference, "precipitation": rain_reference})
        if self.model == "gfs":
            fields["dewpoint_2m"] = base.Decoded(
                dewpoint_from_specific_humidity(fields.pop("specific_humidity_2m").values,
                                                fields.pop("surface_pressure").values),
                reference.latitude, reference.longitude, {})
            msl = self.pgrb2(cycle, lead, {"pressure_msl"})["pressure_msl"]
            fields["pressure_msl"] = base.Decoded(bilinear(msl, reference.latitude, reference.longitude),
                                                  reference.latitude, reference.longitude, {})
        fields["precipitation"] = base.Decoded(np.asarray(rain), reference.latitude, reference.longitude, {})
        _, _, boxed = _box(fields)
        return physical(boxed)

    def pgrb2(self, cycle, hour, wanted):
        self.client.context = {"model": "gfs", "cycle": cycle, "hour": hour, "source_kind": "meteogram"}
        relative = f"gfs.{cycle[:8]}/{cycle[8:]}/atmos/gfs.t{cycle[8:]}z.pgrb2.0p25.f{hour:03}"
        return self.provider._mirrors([f"{root}/{relative}" for root in base.GFS_BASES],
                                      lambda url: self.provider._noaa_file(url, cycle, hour, wanted))

    def _cmc_land(self, cycle, terrain):
        """GDPS land mask file; its datamart name is not confirmed, so try known spellings and fall
        back to the GFS land mask taken at the nearest GFS point."""
        relative = f"{cycle[:8]}/WXO-DD/model_gdps/15km/{cycle[8:]}/000/"
        for part in CMC_LAND_PARTS:
            name = f"{cycle[:8]}T{cycle[8:]}Z_MSC_GDPS_{part}_LatLon0.15_PT000H.grib2"
            try:
                field = self.provider._mirrors([f"{root}/{relative}{name}" for root in base.CANADA_BASES],
                                               lambda url: base.decode(self.client.get(url), cycle, 0, "land_mask"))
                return field, f"cmc {part}"
            except (base.NotReady, ValueError, requests.RequestException):
                continue
        gfs = MeteogramSource("gfs", self.client).pgrb2(cycle, 0, {"land_mask"})["land_mask"]
        values = nearest(gfs, terrain.latitude, terrain.longitude)
        return base.Decoded(values, terrain.latitude, terrain.longitude, {}), "gfs LAND nearest (cmc mask unavailable)"


def nearest(field, latitude, longitude):
    """Nearest-point values of a lat/lon ``field`` at the target axes."""
    rows = np.abs(field.latitude[:, None] - np.asarray(latitude)[None, :]).argmin(axis=0)
    cols = np.abs(field.longitude[:, None] - np.asarray(longitude)[None, :]).argmin(axis=0)
    return np.asarray(field.values)[np.ix_(rows, cols)]
