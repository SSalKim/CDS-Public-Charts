"""Selective display filtering of complete closed contours, never terrain holes."""
import numpy as np

from . import policy
from .fast_paths import smooth as gaussian_filter

GRAVITY = 9.80665
QUALITY_VERSION = 3
TIBET_BOUNDS = (25, 40, 70, 105)


# Reduced MSLP is unreliable where the surface is high: the reduction extrapolates through a
# fictitious air column, producing grid-scale bulls-eyes over the Tibetan Plateau. KMA charts keep
# the model's values but draw broad, smooth isobars there. Blend towards a 250 km Gaussian mean
# as terrain rises from 0.7 to 2 km (Mongolian, Qaidam and Qilian ranges included). The Korea map has no such
# plateau and is never smoothed, so its mountain isobars stay exactly as published.
TERRAIN_SMOOTH_LOW, TERRAIN_SMOOTH_HIGH, TERRAIN_SMOOTH_KM = 700., 2000., 250.

# From the smoothing cutover the extra width depends on the model. KMA draws KIM with ~30 km
# overall smoothing plus ~75 km over high terrain (line positions fitted on 12 cases, pixel-aligned).
# Each model gets the width that leaves the same small-scale roughness over Tibet as KMA's KIM
# (0.51 hPa after the 30 km contour smoothing; 2 cycles x 6 leads per model, 2026-11-19/20).
MODEL_TERRAIN_KM = {"ukmo": 75, "ecmwf": 100, "ecmwf01": 100, "aifs": 100, "icon": 100, "gfs": 175, "aigfs": 175, "cmc": 175}
# Low levels extrapolated below the terrain get the same width, fading in from 300 m above the
# level's height to 1 km below it.
BELOW_GROUND_LEVELS = (925, 850, 700)
BELOW_GROUND_MARGIN, BELOW_GROUND_RAMP = 300., 1000.
# KMA's own UKMO Korea charts (ukum_erly_hkor) draw the UM's extrapolated values under the Kaema
# Plateau and Paektu-san barely smoothed, centres included. An 11 km width reproduces KMA's 925 hPa
# plateau lows to the metre on 4 of 5 leads and within 1 m on the fifth (2026-12-01 12Z +24/+144 h,
# 2026-12-02 00Z +72/+120/+144 h); unsmoothed values are 5-10 m deeper, 75 km leaves no centre.
UKMO_KOREA_BELOW_GROUND_KM = 11


def _grid_steps(latitude, longitude):
    dy = float(np.median(np.abs(np.diff(latitude)))) * 111
    dx = float(np.median(np.abs(np.diff(longitude)))) * 111 * np.cos(np.deg2rad(35))
    return dy, dx


def _working_dtype(value):
    # Keep float32 model fields in float32: UKMO's fine grid made float64 copies cost ~250 MiB per renderer.
    value = np.asarray(value)
    return value.dtype if value.dtype in (np.float32, np.float64) else np.float64


def _smooth_finite(value, km, latitude, longitude):
    dy, dx = _grid_steps(latitude, longitude)
    value = np.asarray(value, dtype=_working_dtype(value))
    finite = np.isfinite(value)
    filled = np.where(finite, value, np.nanmean(value) if finite.any() else 0).astype(value.dtype, copy=False)
    return gaussian_filter(filled, (km / dy, km / dx), mode="nearest", output=value.dtype), finite


def terrain_weighted_pressure(pressure, terrain, latitude, longitude, km=TERRAIN_SMOOTH_KM):
    weight = np.clip((terrain - TERRAIN_SMOOTH_LOW) / (TERRAIN_SMOOTH_HIGH - TERRAIN_SMOOTH_LOW), 0, 1)
    if not np.any(weight):
        return pressure
    smooth, finite = _smooth_finite(pressure, km, latitude, longitude)
    return np.where(finite, (1 - weight) * pressure + weight * smooth, pressure)


def below_ground_levels(arrays, km):
    """Smooth every 925-700 hPa field where its level lies below the terrain."""
    terrain = arrays.get("terrain_height")
    out = arrays
    for level in BELOW_GROUND_LEVELS:
        height_key = f"geopotential_{level}"
        if terrain is None or height_key not in arrays or np.shape(arrays[height_key]) != np.shape(terrain):
            continue
        weight = np.clip((np.asarray(terrain, dtype=np.float32) - np.asarray(arrays[height_key], dtype=np.float32) / GRAVITY
                          + BELOW_GROUND_MARGIN) / BELOW_GROUND_RAMP, 0, 1)
        if not np.any(weight):
            continue
        out = dict(out) if out is arrays else out
        for key in arrays:
            if key.endswith(f"_{level}") and np.shape(arrays[key]) == np.shape(terrain):
                value = np.asarray(arrays[key], dtype=_working_dtype(arrays[key]))
                smooth, finite = _smooth_finite(value, km, arrays["latitude"], arrays["longitude"])
                mix = weight.astype(value.dtype, copy=False)
                out[key] = np.where(finite, value + mix * (smooth - value), value)
    return out


# display_fields of the last few inputs: every chart of a lead asks again with the same fields, and the
# below-ground smoothing of all 925-700 hPa fields on UKMO's fine grid took ~0.5 s each time (12-21).
_DISPLAY_CACHE = []
_DISPLAY_CACHE_SIZE = 4


def display_fields(arrays, cycle, domain="asia", model_id=None):
    """``_display_fields`` reused while the same field objects are passed again (a new dict each call)."""
    identity = (cycle, domain, model_id, tuple((key, id(value)) for key, value in arrays.items()))
    for key, _, out in _DISPLAY_CACHE:
        if key == identity:
            return arrays if out is None else dict(out)
    out = _display_fields(arrays, cycle, domain, model_id)
    # The input values are kept, so the ids above cannot be reused by other arrays meanwhile.
    _DISPLAY_CACHE.append((identity, tuple(arrays.values()), None if out is arrays else out))
    del _DISPLAY_CACHE[:-_DISPLAY_CACHE_SIZE]
    return out


def _display_fields(arrays, cycle, domain="asia", model_id=None):
    """Fields as drawn: from the KMA-style cutover, Asia MSLP is terrain-smoothed for every model.

    From the smoothing cutover the width is per model and the 925-700 hPa fields are also smoothed
    below ground. The Korea map keeps every field as published, except UKMO's levels below the
    terrain from the below-ground cutover (UKMO_KOREA_BELOW_GROUND_KM).
    """
    if "terrain_height" not in arrays:
        return arrays
    if domain != "asia":
        # UKMO's levels below the terrain were blanked until the below-ground cutover. From then the
        # UM's own extrapolated values are drawn, lightly smoothed to match KMA's UKMO Korea charts.
        # Everything above ground, and every other model, stays as published.
        if model_id == "ukmo" and policy.ukmo_below_ground(cycle):
            return below_ground_levels(arrays, UKMO_KOREA_BELOW_GROUND_KM)
        return arrays
    if not policy.kma_style(cycle):
        return arrays
    per_model = policy.model_smoothing(cycle) and model_id in MODEL_TERRAIN_KM
    km = MODEL_TERRAIN_KM[model_id] if per_model else TERRAIN_SMOOTH_KM
    out = arrays
    if "pressure_msl" in arrays and np.shape(arrays["pressure_msl"]) == np.shape(arrays["terrain_height"]):
        smoothed = terrain_weighted_pressure(arrays["pressure_msl"], arrays["terrain_height"],
                                             arrays["latitude"], arrays["longitude"], km)
        if smoothed is not arrays["pressure_msl"]:
            # The published field is kept for centre detection over lowlands, where both are identical.
            out = {**arrays, "pressure_msl": smoothed, "pressure_msl_published": arrays["pressure_msl"]}
    return below_ground_levels(out, km) if per_model else out


def terrain_masks(arrays):
    # Preserve the old call contract; no altitude or below-ground field is hidden.
    return {}


def mask_statistics(masks):
    return {str(key): {"masked_cells": int(np.count_nonzero(~value)), "total_cells": int(value.size)}
            for key,value in masks.items()}


def closed_contour_predicate(arrays, cycle=None):
    # From the smoothing cutover the smoothed fields are drawn whole, like KMA's plateau rings and centres.
    if cycle is not None and policy.model_smoothing(cycle):
        return None
    latitude,longitude=arrays["latitude"],arrays["longitude"]
    terrain=arrays["terrain_height"]
    gradients={}
    def suspicious(points,level,kind):
        if kind!="pressure" and kind not in (700,850,925):
            return False
        points=np.asarray(points)
        south,north,west,east=TIBET_BOUNDS
        inside=((points[:,1]>=south)&(points[:,1]<=north)&(points[:,0]>=west)&(points[:,0]<=east))
        rows=np.clip(np.searchsorted(latitude,points[:,1]),0,len(latitude)-1)
        cols=np.clip(np.searchsorted(longitude,points[:,0]),0,len(longitude)-1)
        highland=inside&(terrain[rows,cols]>=3000)
        if np.mean(highland)<.6:
            return False
        if kind not in gradients:
            value=arrays["pressure_msl"]/100 if kind=="pressure" else arrays[f"geopotential_{kind}"]/GRAVITY
            dy,dx=np.gradient(value,latitude*111,longitude*111)
            gradients[kind]=np.hypot(dy,dx/np.maximum(.1,np.cos(np.deg2rad(latitude[:,None]))))*100
        high_limit=1040 if kind=="pressure" else {700:3500,850:1850,925:1100}[kind]
        steep_limit=6 if kind=="pressure" else 80
        return bool(level>=high_limit or np.percentile(gradients[kind][rows,cols],90)>=steep_limit)
    return suspicious
