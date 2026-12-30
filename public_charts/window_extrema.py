"""Centres and extreme values the way KMA's charts mark them.

KMA puts a field on a square grid on the map (40 km on the Asia map, 20 km on the Korea map: the ``lc40`` and ``lc20`` of
its file names), smooths it lightly and marks every point that is the highest or lowest of a square window around it.
There is no condition on depth or spacing. The window ends at the map, whose outermost points are never marked. Read off
KMA's ECMWF charts (2026122400 and 2026122800, +24 and +96 h).
"""
from functools import lru_cache

import cartopy.crs as ccrs
import numpy as np
from scipy.ndimage import convolve, map_coordinates, maximum_filter, minimum_filter

# Map metres: spacing, first column, first row, columns, rows. KMA's own grid points.
MAP_GRIDS = {"asia": (40000., -5640000., 3800000., 241, 169), "hkor": (20000., -620000., 600000., 61, 67)}
KERNEL = np.outer([1, 2, 1], [1, 2, 1])/16.


@lru_cache(maxsize=8)
def _map_points(domain, projection_text, projection):
    step, left, top, columns, rows = MAP_GRIDS[domain]
    points = ccrs.PlateCarree().transform_points(projection, *np.meshgrid(left+step*np.arange(columns), top-step*np.arange(rows)))
    return points[..., 0], points[..., 1]


def _positions(axis, wanted):
    """Fractional index of ``wanted`` on an even or uneven axis, rising or falling, and whether it lies on it."""
    index = np.arange(len(axis), dtype=float)
    if axis[0] > axis[-1]:
        axis, index = axis[::-1], index[::-1]
    return np.interp(wanted, axis, index), (wanted >= axis[0]) & (wanted <= axis[-1])


def window_extrema(value, latitude, longitude, projection, domain, rule, high, valid_mask=None):
    """[(row, column, value)] of the model's grid points marked on the map, the strongest first."""
    cells, step = rule["cells"], MAP_GRIDS[domain][0]
    lon, lat = _map_points(domain, projection.to_wkt(), projection)
    latitude, longitude = np.asarray(latitude, dtype=float), np.asarray(longitude, dtype=float)
    west = min(longitude[0], longitude[-1])
    r, on_rows = _positions(latitude, lat)
    c, on_columns = _positions(longitude, west+(lon-west) % 360)
    value = np.asarray(value, dtype=float)
    valid = np.isfinite(value) if valid_mask is None else np.isfinite(value) & valid_mask
    weight = map_coordinates(valid.astype(float), [r, c], order=1, mode="nearest")
    known = on_rows & on_columns & (weight > .999)
    field = np.where(known, map_coordinates(np.where(valid, value, 0.), [r, c], order=1, mode="nearest"), 0.)
    share = known.astype(float)
    for _ in range(rule["passes"]):
        field, share = convolve(field, KERNEL, mode="nearest"), convolve(share, KERNEL, mode="nearest")
    field = np.divide(field, share, out=np.zeros_like(field), where=share > 1e-6)
    sign = 1. if high else -1.
    field = np.where(known, sign*field, -np.inf)
    size = 2*cells+1
    highest = ((field == maximum_filter(field, size=size, mode="constant", cval=-np.inf)) &
               (field > minimum_filter(field, size=size, mode="constant", cval=np.inf)))   # not in a flat field
    highest[[0, -1]] = highest[:, [0, -1]] = False
    found, taken = [], []
    masked = np.where(valid, sign*value, -np.inf)
    reach_rows = max(1, int(round(step/2/111000/np.median(np.abs(np.diff(latitude))))))
    for p, q in np.argwhere(highest & known):
        # Equal neighbours give one mark.
        if any(max(abs(p-a), abs(q-b)) <= cells for a, b in taken):
            continue
        # The number is the model's own extreme next to the grid point.
        reach_columns = max(1, int(round(step/2/111000/max(np.cos(np.deg2rad(lat[p, q])), .1)
                                         / np.median(np.abs(np.diff(longitude))))))
        first, left = max(int(round(r[p, q]))-reach_rows, 0), max(int(round(c[p, q]))-reach_columns, 0)
        near = masked[first:int(round(r[p, q]))+reach_rows+1, left:int(round(c[p, q]))+reach_columns+1]
        row, column = np.unravel_index(np.argmax(near), near.shape)
        actual = float(value[first+row, left+column])
        if rule["lowest"] is not None and actual < rule["lowest"]:
            continue
        taken.append((p, q))
        found.append((int(first+row), int(left+column), actual))
    return sorted(found, key=lambda item: -sign*item[2])
