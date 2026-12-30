"""Centres and extreme values the way KMA's charts mark them.

KMA puts a field on a square grid on the map (40 km on the Asia map, 20 km on the Korea map: the ``lc40`` and ``lc20`` of
its file names), smooths it lightly and marks every point that is the highest or lowest of a square window around it.
There is no condition on depth or spacing. The window ends at the map, whose outermost points are never marked. Read off
KMA's ECMWF charts (2026122400 and 2026122800, +24 and +96 h).

closed_lows is ours, not KMA's: a typhoon beside a deeper low keeps its L.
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
    if "closed_low" in rule and not high:
        found += closed_lows(np.where(valid, value, np.nan), latitude, longitude, rule["closed_low"], found)
    return sorted(found, key=lambda item: -sign*item[2])


def _distance_km(lat, lon, lats, lons):
    lat, lats = np.deg2rad(lat), np.deg2rad(lats)
    part = np.sin((lats-lat)/2)**2+np.cos(lat)*np.cos(lats)*np.sin(np.deg2rad(lons-lon)/2)**2
    return 2*6371*np.arcsin(np.sqrt(np.clip(part, 0, 1)))


def closed_lows(value, latitude, longitude, rule, marked):
    """[(row, column, value)] of small deep lows, such as typhoons, that ``marked`` leaves out."""
    south, north = rule["latitudes"]
    # Only the rows that count, with room for the circle.
    rows = np.flatnonzero((latitude >= south-4) & (latitude <= north+4))
    if not len(rows):
        return []
    first, value = rows[0], value[rows[0]:rows[-1]+1]
    marked = [(row-first, column, actual) for row, column, actual in marked if rows[0] <= row <= rows[-1]]
    latitude = latitude[rows[0]:rows[-1]+1]
    reach = [max(1, int(round(1.5/np.median(np.abs(np.diff(axis)))))) for axis in (latitude, longitude)]
    size = [2*n+1 for n in reach]
    filled = np.where(np.isfinite(value), value, np.inf)
    lowest = (np.isfinite(value) & (filled == minimum_filter(filled, size=size, mode="nearest")) &
              (filled < maximum_filter(filled, size=size, mode="nearest")))   # not in a flat field
    lowest &= ((latitude >= south) & (latitude <= north))[:, None]
    lowest &= ~((latitude > rule["inland"][0])[:, None] & (longitude % 360 < rule["inland"][1])[None, :])
    bearing = np.deg2rad(np.arange(0, 360, 15))
    kept = list(marked)
    for row, column in sorted(np.argwhere(lowest).tolist(), key=lambda cell: value[cell[0], cell[1]]):
        lat, lon, actual = latitude[row], longitude[column], float(value[row, column])
        if any(_distance_km(lat, lon, latitude[r], longitude[c]) < rule["apart_km"] for r, c, _ in kept):
            continue
        degrees = np.rad2deg(rule["ring_km"]/6371)
        r, inside_rows = _positions(latitude, lat+degrees*np.cos(bearing))
        c, inside_columns = _positions(longitude, lon+degrees*np.sin(bearing)/np.cos(np.deg2rad(lat)))
        # A missing value on the circle makes the comparison false.
        if (inside_rows & inside_columns).all() and np.min(map_coordinates(value, [r, c], order=1)) >= actual+rule["depth"]:
            kept.append((row, column, actual))
    return [(int(first+row), column, actual) for row, column, actual in kept[len(marked):]]
