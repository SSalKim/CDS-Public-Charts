"""Precipitable water and 2 m dewpoint for the anltpw/anlsfc charts, on any model's base grid."""
import numpy as np

from .sources import GRAVITY, NATIVE_PW_MODELS, PW_LEVELS


def integrated_water(humidity, surface_pressure, levels=PW_LEVELS):
    """Column water vapour (kg/m2 = mm) from specific humidity on pressure levels.

    ``humidity`` maps a level (hPa) to kg/kg. The column runs from the surface to the top level:
    trapezoids in pressure between levels, a layer cut by the ground ends at the surface pressure
    (humidity interpolated linearly in pressure there), and where the surface lies below the lowest
    level that level's humidity fills the rest. Values on levels under the ground (NaN, or a model's
    extrapolation) are replaced by the nearest level above, so they never add water of their own.
    """
    levels = sorted(levels, reverse=True)
    surface = np.asarray(surface_pressure, dtype=np.float64)
    pressure = [level * 100. for level in levels]
    values = [np.maximum(np.asarray(humidity[level], dtype=np.float64), 0) for level in levels]
    # Fill below-ground or missing values upwards from the first valid level above them.
    for index in range(len(levels) - 2, -1, -1):
        below = ~np.isfinite(values[index]) | (pressure[index] > surface)
        values[index] = np.where(below & np.isfinite(values[index + 1]), values[index + 1], values[index])
    if not all(np.isfinite(value).all() for value in values):
        raise ValueError("Specific humidity is missing on the top integration level")
    total = np.where(surface > pressure[0], values[0] * (surface - pressure[0]), 0.)
    for lower, upper, q_lower, q_upper in zip(pressure, pressure[1:], values, values[1:]):
        bottom = np.clip(surface, upper, lower)
        q_bottom = q_upper + (q_lower - q_upper) * (bottom - upper) / (lower - upper)
        total = total + .5 * (q_bottom + q_upper) * (bottom - upper)
    return (total / GRAVITY).astype(np.float32)


# KMA's charts integrate from 1000 hPa, so high ground is shaded with the water of a column reaching
# down to 1000 hPa: on 2026121406 +48 h the column above the Tibetan Plateau (surface ~550 hPa) held
# 0.6-2.3 mm, white on the chart, while KMA's ECMWF chart shows 2-10 mm there. The
# part of that column under the ground is filled with the 2 m specific
# humidity (from the 2 m dewpoint), the same for every model: ECMWF's own below-ground humidity gave
# 3-10 mm (median 4.6) on the plateau, while GFS's extrapolation, far wetter, gave 7-24 mm.
PW_REFERENCE_PRESSURE = 100000.


def surface_specific_humidity(dewpoint, surface_pressure):
    """kg/kg from the 2 m dewpoint (K) and surface pressure (Pa), Bolton's vapour pressure over water."""
    celsius = np.asarray(dewpoint, dtype=np.float64) - 273.15
    vapour = 611.2 * np.exp(17.67 * celsius / (celsius + 243.5))
    pressure = np.asarray(surface_pressure, dtype=np.float64)
    return .622 * vapour / (pressure - .378 * vapour)


def dewpoint_from_specific_humidity(humidity, surface_pressure):
    """2 m dewpoint (K), the inverse of ``surface_specific_humidity``."""
    q = np.maximum(np.asarray(humidity, dtype=np.float64), 1e-8)
    gamma = np.log(q * np.asarray(surface_pressure, dtype=np.float64) / (.622 + .378 * q) / 611.2)
    return (243.5 * gamma / (17.67 - gamma) + 273.15).astype(np.float32)


def below_ground_water(dewpoint, surface_pressure):
    """mm of a column from the surface down to PW_REFERENCE_PRESSURE at the 2 m specific humidity."""
    pressure = np.asarray(surface_pressure, dtype=np.float64)
    depth = np.maximum(PW_REFERENCE_PRESSURE - pressure, 0)
    return (surface_specific_humidity(dewpoint, pressure) * depth / GRAVITY).astype(np.float32)


def precipitable_water(model, arrays, surface_pressure=None):
    if model in NATIVE_PW_MODELS:
        return np.asarray(arrays["precipitable_water"], dtype=np.float32)
    return integrated_water({level: arrays[f"specific_humidity_{level}"] for level in PW_LEVELS},
                            arrays["surface_pressure"] if surface_pressure is None else surface_pressure)


def dewpoint_from_rh(temperature, relative_humidity):
    """Dewpoint (K) over water, Bolton's Magnus form (as MetPy's dewpoint_from_relative_humidity)."""
    import metpy.calc as mpcalc
    from metpy.units import units
    rh = np.clip(np.asarray(relative_humidity, dtype=np.float64), .01, 100) / 100
    return mpcalc.dewpoint_from_relative_humidity(np.asarray(temperature, dtype=np.float64) * units.K,
                                                  rh).to("K").m


def aigfs_surface(cycle, arrays, hour):
    """(2 m RH %, estimated surface pressure Pa) for AIGFS; see aigfs_humidity and extended_sources.aigfs_carried_rh."""
    from .extended_sources import AIGFS_PROXY_LEVELS, aigfs_carried_rh
    from . import policy
    if policy.aigfs_learned(cycle):
        from .aigfs_humidity import surface_humidity
        return surface_humidity(cycle, hour, arrays["latitude"], arrays["longitude"], arrays["temperature_2m"],
                                arrays["pressure_msl"], arrays["terrain_height"], arrays["land_mask"],
                                {level: arrays[f"temperature_{level}"] for level in AIGFS_PROXY_LEVELS},
                                {level: arrays[f"specific_humidity_{level}"] for level in AIGFS_PROXY_LEVELS},
                                np.hypot(arrays["wind_u_10m"], arrays["wind_v_10m"]),
                                np.hypot(arrays["wind_u_925"], arrays["wind_v_925"]))
    full = policy.aigfs_sea_full(cycle)
    levels = AIGFS_PROXY_LEVELS + ((700,) if full else ())
    return aigfs_carried_rh(cycle, arrays["temperature_2m"], arrays["pressure_msl"], arrays["terrain_height"],
                            {level: arrays[f"temperature_{level}"] for level in levels},
                            {level: arrays[f"specific_humidity_{level}"] for level in AIGFS_PROXY_LEVELS},
                            sea=arrays["land_mask"] < .5 if policy.aigfs_sea_rh(cycle) else None,
                            wind_925=np.hypot(arrays["wind_u_925"], arrays["wind_v_925"]) if full else None)


# AIGFS's 2 m RH is carried down from 1000-850 hPa (aigfs_carried_rh), which can reach ~0% over
# cold, dry continents; dewpoints from that went to -100 C on 2026121406 +48 h where GFS's own 2 m
# dewpoint was about -50 C. The estimate is floored here, at about GFS's driest values.
PROXY_RH_FLOOR = 5.


def surface_dewpoint(arrays, relative_humidity=None):
    """2 m dewpoint (K), never above the 2 m temperature: the model's own, else from 2 m RH."""
    temperature = np.asarray(arrays["temperature_2m"], dtype=np.float64)
    if relative_humidity is None and "dewpoint_2m" in arrays:
        dew = np.asarray(arrays["dewpoint_2m"], dtype=np.float64)
    else:
        dew = dewpoint_from_rh(temperature, arrays["relative_humidity_2m"] if relative_humidity is None
                               else relative_humidity)
    return np.minimum(dew, temperature).astype(np.float32)


def product_arrays(model, cycle, arrays, hour=None):
    """The base arrays plus ``precipitable_water`` and ``dewpoint_2m`` as the renderer reads them. AIGFS needs
    ``hour``: its 2 m humidity depends on the time of day."""
    if model == "aigfs":
        rh, pressure = aigfs_surface(cycle, arrays, hour)
        dew = surface_dewpoint(arrays, np.maximum(rh, PROXY_RH_FLOOR))
        water = precipitable_water(model, arrays, pressure)
    else:
        pressure = arrays["surface_pressure"]
        dew = surface_dewpoint(arrays)
        water = precipitable_water(model, arrays)
    return {**arrays, "precipitable_water": water + below_ground_water(dew, pressure), "dewpoint_2m": dew}
