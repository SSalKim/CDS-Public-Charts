"""Map furniture of KMA's KIM charts: the Asia map's coast, lakes and borders, and the longitude and latitude
names along the inside of the frame, in GrADS-like strokes of one width.

The Asia lines ship with the code (``maps/asia_kim_lines.json``, Natural Earth, public domain), so no chart run
downloads or simplifies them. KMA leaves out small islands and the borders between the former Soviet republics,
and draws Lake Baikal, Lake Balkhash and the old Aral Sea. ``python -m public_charts.kim_map`` builds the file anew.
"""
from functools import lru_cache
import json
from pathlib import Path

import numpy as np

LINES_FILE = Path(__file__).resolve().parent/"maps/asia_kim_lines.json"
LAKES = ("Lake Baikal", "Lake Balkhash")
SOVIET = "RUS KAZ UZB TKM KGZ TJK GEO ARM AZE UKR BLR MDA EST LVA LTU".split()
SMALLEST_ISLAND, SIMPLIFY = .25, .05        # degrees
LABEL_COLOR = "#555555"
_CAP = .68                                  # height of a capital, share of the type size
_O = [(.31+.31*np.sin(turn), .5-.5*np.cos(turn)) for turn in np.linspace(0, 2*np.pi, 17)]
# Pen strokes in a cell .62 wide and 1 high (y down); the next letter starts .82 further.
STROKES = {
    "0": [_O, [(.1, .12), (.52, .88)]],
    "1": [[(.12, .2), (.32, 0), (.32, 1)]],
    "2": [[(.02, .24), (.1, .06), (.31, 0), (.52, .06), (.6, .24), (.52, .46), (0, 1), (.62, 1)]],
    "3": [[(.05, 0), (.58, 0), (.28, .4), (.48, .44), (.6, .6), (.6, .78), (.48, .95), (.28, 1), (.1, .95), (0, .82)]],
    "4": [[(.45, 1), (.45, 0), (0, .68), (.62, .68)]],
    "5": [[(.55, 0), (.08, 0), (.04, .44), (.3, .36), (.52, .45), (.62, .66), (.52, .9), (.3, 1), (.1, .95), (0, .82)]],
    "6": [[(.56, .12), (.36, 0), (.14, .1), (.02, .4), (.02, .72), (.14, .94), (.32, 1), (.52, .92), (.62, .7), (.52, .48),
           (.32, .4), (.12, .48), (.02, .7)]],
    "7": [[(0, 0), (.62, 0), (.2, 1)]],
    "8": [[(.31, .45), (.08, .34), (.08, .1), (.31, 0), (.54, .1), (.54, .34), (.31, .45), (.04, .6), (.04, .88), (.31, 1),
           (.58, .88), (.58, .6), (.31, .45)]],
    "9": [[(.6, .3), (.5, .52), (.3, .6), (.1, .52), (0, .3), (.1, .08), (.3, 0), (.48, .06), (.6, .28), (.6, .6), (.48, .9),
           (.26, 1), (.06, .88)]],
    "E": [[(.6, 0), (0, 0), (0, 1), (.6, 1)], [(0, .47), (.42, .47)]],
    "W": [[(0, 0), (.15, 1), (.31, .25), (.47, 1), (.62, 0)]],
    "N": [[(0, 1), (0, 0), (.62, 1), (.62, 0)]],
    "S": [[(.6, .14), (.46, .02), (.2, 0), (.04, .12), (.06, .34), (.54, .6), (.6, .82), (.46, .98), (.16, 1), (0, .86)]],
    "Q": [_O, [(.36, .74), (.62, 1.04)]]}


def longitude_name(degrees):
    degrees %= 360
    return "0" if degrees == 0 else "180E" if degrees == 180 else f"{degrees}E" if degrees < 180 else f"{360-degrees}W"


def latitude_name(degrees):
    return "EQ" if degrees == 0 else f"{degrees}N" if degrees > 0 else f"{-degrees}S"


def _width(text, height):
    return height*(.82*(len(text)-1)+.62)


def _write(text, x, baseline, height):
    return [np.column_stack([x+height*(.82*place+np.array(stroke)[:, 0]), baseline-height+height*np.array(stroke)[:, 1]])
            for place, letter in enumerate(text) for stroke in STROKES[letter]]


def _crossings(along, across, edge):
    """Where a line passes ``edge``: its interpolated ``along`` coordinates."""
    distance = across-edge
    at = np.flatnonzero(distance[1:]*distance[:-1] < 0)
    share = distance[at]/(distance[at]-distance[at+1])
    return along[at]+(along[at+1]-along[at])*share


def edge_names(to_canvas, frame, longitudes, latitudes, size):
    """Pen strokes (canvas pixels, y down) of the names where the grid lines meet the frame: longitudes along the
    top and bottom, latitudes along the sides. ``to_canvas`` turns longitudes and latitudes into canvas pixels."""
    left, top, right, bottom = frame
    height, strokes = _CAP*size, []
    for degrees in longitudes:
        x, y = to_canvas(np.full(600, float(degrees)), np.linspace(-20, 84, 600))
        name = longitude_name(degrees)
        width = _width(name, height)
        for edge, baseline in ((top, top+height+1.5), (bottom, bottom-1.5)):
            for place in _crossings(x, y, edge):
                if left+width/2 < place < right-width/2:
                    strokes += _write(name, place-width/2, baseline, height)
    for degrees in latitudes:
        x, y = to_canvas(np.linspace(20, 220, 800), np.full(800, float(degrees)))
        name = latitude_name(degrees)
        for edge, start in ((left, left+2), (right, right-2-_width(name, height))):
            for place in _crossings(y, x, edge):
                if top+14 < place < bottom-14:
                    strokes += _write(name, start, place+height/2, height)
    return strokes


_NAMES = {}


def draw_edge_names(figure, projection, spec, layout, *, step, size, above):
    """Adds the names to the figure over the axes of zorder ``above``; they are worked out once per map."""
    from cartopy.crs import PlateCarree
    from matplotlib.collections import LineCollection
    from matplotlib.transforms import Affine2D
    frame, (width, height) = tuple(layout["frame"]), layout["canvas"]
    key = frame, spec["xlim"], spec["ylim"], step, size
    if key not in _NAMES:
        def to_canvas(longitude, latitude):
            points = projection.transform_points(PlateCarree(), longitude, latitude)
            (x0, x1), (y0, y1) = spec["xlim"], spec["ylim"]
            return (frame[0]+(points[:, 0]-x0)/(x1-x0)*(frame[2]-frame[0]),
                    frame[1]+(y1-points[:, 1])/(y1-y0)*(frame[3]-frame[1]))
        _NAMES[key] = edge_names(to_canvas, frame, range(20, 221, step), range(-10, 71, step), size)
    names = LineCollection(_NAMES[key], colors=LABEL_COLOR, linewidths=min(.85, .1*_CAP*size+.1), zorder=above+.1,
                           capstyle="projecting", joinstyle="round", clip_on=False,
                           transform=Affine2D().scale(1/width, -1/height).translate(0, 1)+figure.transFigure)
    names.set_gid("edge-names")
    figure.add_artist(names)


@lru_cache(maxsize=1)
def _stored():
    stored = json.loads(LINES_FILE.read_text(encoding="utf-8"))
    return {kind: [np.array(line, float).reshape(-1, 2) for line in lines] for kind, lines in stored["lines"].items()}


_PROJECTED = {}


def asia_lines(projection, spec):
    """{"shore": lines, "border": lines} in map coordinates."""
    from cartopy.crs import PlateCarree
    key = spec["center"], spec["parallels"], spec.get("radius")
    if key not in _PROJECTED:
        _PROJECTED[key] = {kind: [projection.transform_points(PlateCarree(), line[:, 0], line[:, 1])[:, :2] for line in lines]
                           for kind, lines in _stored().items()}
    return _PROJECTED[key]


def build(target=LINES_FILE):
    """Natural Earth's lines as KMA draws them, cut to the Asia map with a margin."""
    from cartopy.crs import PlateCarree
    from cartopy.io import shapereader
    from shapely import contains_xy
    from shapely.geometry import LineString
    from shapely.ops import unary_union
    from .chart_style import ASIA_KIM_MAP
    from .plotter import map_projection
    def records(resolution, category, name):
        return shapereader.Reader(shapereader.natural_earth(resolution, category, name)).records()
    def lines(geometry):
        if geometry.geom_type == "Polygon":
            return [np.array(ring.coords)[:, :2] for ring in (geometry.exterior, *geometry.interiors)]
        if hasattr(geometry, "geoms"):
            return [line for part in geometry.geoms for line in lines(part)]
        return [np.array(geometry.coords)[:, :2]]
    def runs(line, keep):
        cut = np.flatnonzero(np.diff(keep.astype(int)))+1
        return [part for part, inside in zip(np.split(line, cut), np.split(keep, cut)) if inside[0] and len(part) > 1]
    projection = map_projection(ASIA_KIM_MAP)
    def near(line):
        points = projection.transform_points(PlateCarree(), line[:, 0], line[:, 1])
        keep = np.isfinite(points[:, :2]).all(axis=1)
        for column, (low, high) in enumerate((ASIA_KIM_MAP["xlim"], ASIA_KIM_MAP["ylim"])):
            margin = .1*(high-low)
            keep &= (points[:, column] > low-margin) & (points[:, column] < high+margin)
        return runs(line, keep)
    shore = [np.array(LineString(line).simplify(SIMPLIFY).coords)
             for record in records("50m", "physical", "coastline") for line in lines(record.geometry)
             if not np.allclose(line[0], line[-1]) or np.ptp(line, axis=0).max() >= SMALLEST_ISLAND]
    shore += [line for record in records("50m", "physical", "lakes") if record.attributes["name"] in LAKES
              for line in lines(record.geometry)]
    shore += [line for record in records("10m", "physical", "lakes_historic")
              if 57 < record.geometry.centroid.x < 63 and 42 < record.geometry.centroid.y < 48 for line in lines(record.geometry)]
    inside = unary_union([record.geometry for record in records("50m", "cultural", "admin_0_countries")
                          if record.attributes["ADM0_A3"] in SOVIET]).buffer(.03).buffer(-.12)
    border = [part for record in records("50m", "cultural", "admin_0_boundary_lines_land") for line in lines(record.geometry)
              for part in runs(line, ~contains_xy(inside, line[:, 0], line[:, 1]))]
    stored = {kind: [[round(float(value), 3) for value in part.ravel()] for line in found for part in near(line)]
              for kind, found in (("shore", shore), ("border", border))}
    text = json.dumps({"source": "Natural Earth 1:50m and 1:10m (public domain), prepared by public_charts/kim_map.py",
                       "lines": stored}, separators=(",", ":"))
    Path(target).write_text(text.replace("],[", "],\n["), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    build()
