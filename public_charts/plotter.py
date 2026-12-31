"""Shared KIM-style charts from native public model fields."""
from contextlib import contextmanager
from datetime import timedelta
from collections import OrderedDict
from contextlib import nullcontext
from functools import lru_cache, wraps
import json
from pathlib import Path
import time

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.text
from matplotlib.backends.backend_agg import RendererAgg
import matplotlib.patheffects as effects
from scipy.interpolate import LinearNDInterpolator, RegularGridInterpolator
from scipy.spatial import Delaunay, cKDTree
from matplotlib.colors import ListedColormap, BoundaryNorm
from matplotlib.cm import ScalarMappable
from matplotlib.font_manager import FontProperties, findfont, fontManager, get_font
from matplotlib.path import Path as MplPath
from matplotlib.textpath import TextPath, TextToPath, text_to_path
from matplotlib.patches import PathPatch,FancyArrowPatch
from matplotlib.transforms import Affine2D
from matplotlib.collections import LineCollection
from matplotlib.lines import Line2D
from matplotlib.ticker import FixedLocator
import cartopy
import cartopy.crs as ccrs
import cartopy.feature as cfeature
from cartopy.io import shapereader
from shapely.ops import unary_union
from shapely.geometry import shape
import metpy.calc as mpcalc
from metpy.units import units
from pyproj import CRS
from scipy.ndimage import maximum_filter, minimum_filter, label, find_objects, binary_erosion

from .diagnostics import PURE_SNOW_SHARE
from .hatching import STRANDS, even_hatches
from .chart_style import (legend_box, map_spec, heading_style, source_note_alpha, STYLE_VERSION, CENTER_MARKER_SIZE, CENTER_MARKER_WIDTH, UPPER_CENTER_COLORS, BARB_LENGTH,
                         ISOTACH_LEVELS, ISOTACH_COLORS, THETA_LEVELS, THETA_COLORS, barb_stride,
                         center_parameters, numeric_extrema_parameters, BARB_WIDTH, BARB_SIZES, contour_steps, surface_steps, upper_level,
                         kma_center_rule, kma_numeric_rule, window_rule,
                         DEPRESSION_LEVELS, DEPRESSION_COLORS, PW_LEVELS_SHADED, PW_COLORS, PW_LINE_LEVELS,
                         MOISTURE_ISOBARS, DEWPOINT_LINES, MOISTURE_CENTER_COLORS, MOISTURE_ISOBAR_COLORS, PW_EXTREMA_COLOR,
                         DEWPOINT_SMOOTH_KM, DEPRESSION_EDGE,
                         stream_isotach_levels,stream_isotach_bold_levels,stream_shading,WIND_EXTREMA_COLORS,STREAM_DENSITY,
                         KMA_RED,KMA_BLUE,KMA_BLACK,KMA_GRAY,KMA_WET_BULB,KMA_SNOW_HATCH,LINE_THIN,LINE_THICK,
                         VORT_LEVELS,VORT_COLORS,VORT_OVER,VORT_LINE_COLOR,vorticity_smoothing_km,VORT_LABEL_SPACING,
                         barb_spacing,ISOBAR_THIN_ASIA,LABEL_MIN_LENGTH,GRID_WIDTH,GRID_COLOR,GRID_DASHES,
                         kim_layout_enabled,upper_center_colors,kma_refine_enabled,WET_BULB_WIDTH,kma_style3_enabled,THIN_LINE_SCALE,UPPER_JET_CENTER_COLORS,WINTER_925_CENTER_COLORS,STREAM_DENSITY_KOREA_DENSE,CONTOUR_LABEL_SPACING,CONTOUR_LABELS_MAX,CONTOUR_LABEL_GAP,THICKNESS_LABEL_HALO,BAR_LABEL_PAD,LEGACY_IMAGE_SIZES,LEGACY_IMAGE_TRIM,LEGACY_MAP_AXES,
                         PUBLIC_PROFILE, PUBLIC_RAIN_LEVELS, PUBLIC_RAIN_COLORS,
                         kim_layout, KIM_TYPE, KMA_SERIF, KMA_SANS, precipitation_edge_levels,precipitation_threshold,
                         PUBLIC_SNOW_LEVELS,PUBLIC_SNOW_COLORS,PUBLIC_SNOW_OVER,SNOW_THRESHOLD,WINTER_HATCH_COLOR,HATCH_WIDTH,
                         kim_look_enabled,roomy,KIM_LOOK_FRAME,KIM_LOOK_DIVIDER,KIM_LOOK_SANS,KIM_LOOK_TYPE,KIM_LOOK_MARKS,KIM_LOOK_CONTOURS,
                         KIM_LOOK_COASTS,KIM_LOOK_EDGE_NAMES,KIM_LOOK_GRID_DASHES,KIM_LOOK_HATCH_WIDTH,KIM_LOOK_STREAM_DENSITY,
                         KIM_LOOK_ARROW_LATTICE,KIM_LOOK_THETA_COLORS)
from . import kim_map
from .window_extrema import MAP_GRIDS, window_extrema
from .dates import parse_cycle
from .policy import WINTER_REGION_CUTOVER, kma_style, model_smoothing
from .streamlines import streamlines as fast_streamlines
from .fast_paths import NearestContour, path_extents, smooth as gaussian_filter
from .chart_titles import product_title

import os
cartopy.config["data_dir"] = Path(os.environ.get("PUBLIC_CHARTS_MAP_DIR", Path(__file__).resolve().parent / "maps"))
plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 8, "axes.linewidth": .6,
                     "savefig.facecolor": "white", "contour.negative_linestyle": "solid"})
fontManager.addfont(Path(__file__).resolve().parent/"fonts/texgyreheros-regular.otf")
# Settings of a chart in KMA's KIM look. Unhinted, its small numbers keep their widths.
KIM_LOOK_RC = {"font.family": KIM_LOOK_SANS, "text.hinting": "no_hinting"}
RAIN_LEVELS = [.25, 1, 2, 5, 10, 15, 20, 25, 30, 35, 40, 50, 60, 70, 80, 90, 100]
RAIN_COLORS = ["#c5c0ff", "#aaaaff", "#8ca7ef", "#75b5d9", "#79cfb3", "#8bdf94", "#a5ed75", "#c2f45f",
               "#29d835", "#ffff79", "#ffdf48", "#ffbd41", "#ff9842", "#ff7536", "#ff4d21", "#ff1515"]


def strict_display_values(value,cutoff):
    """Exclude exact cutoff plateaus without changing the continuous source field."""
    values=np.asarray(value,dtype=float)
    return np.where(values==cutoff,np.nextafter(float(cutoff),-np.inf),values)


def snow_display_values(value):
    return strict_display_values(value,SNOW_THRESHOLD)


# Fixed figure x for the public Korea threshold and diagnostic notes, between the date columns.
KOREA_NOTE_X=.515


def draw_time_footer(figure,pos,init,hour,size,*,public,korea):
    """Center proportional-font UTC/KST tokens in shared, borderless columns."""
    font=FontProperties(family="DejaVu Sans",size=size)
    renderer=figure.canvas.get_renderer()
    gap=renderer.get_text_width_height_descent(" ",font,False)[0]
    top_y=pos.y0-.023
    bottom_y=pos.y0-(.044 if public and korea else .051 if public else .043)
    blocks={}
    for key,prefix,date,forecast in (("valid","VALID",init+timedelta(hours=hour),True),("init","TIME",init,False)):
        kst=date+timedelta(hours=9)
        top=[prefix,":",date.strftime("%HUTC"),date.strftime("%d"),date.strftime("%b").upper(),date.strftime("%Y")]
        bottom=["","",kst.strftime("%HKST"),kst.strftime("%d"),kst.strftime("%b").upper(),kst.strftime("%Y")]
        roles=["prefix","colon","time","day","month","year"]
        if forecast:
            top.append(f"(+{hour:03}h)")
            bottom.append(top[-1])
            roles.append("lead")
        widths=[max(renderer.get_text_width_height_descent(text,font,False)[0] for text in pair)
                for pair in zip(top,bottom)]
        total=sum(widths)+gap*(len(widths)-1)
        start=pos.x0*figure.bbox.width if forecast else pos.x1*figure.bbox.width-total
        blocks[key]=(start/figure.bbox.width,(start+total)/figure.bbox.width)
        for row,y,color in ((top,top_y,"red"),(bottom,bottom_y,"black")):
            x=start
            for index,(text,width,role) in enumerate(zip(row,widths,roles)):
                if text:
                    suffix=("utc" if row is top else "kst") if role=="time" else role if row is top else f"kst-{role}"
                    figure.text((x+width/2)/figure.bbox.width,y,text,color=color,size=size,family="DejaVu Sans",
                                ha="center",gid=f"{key}-{suffix}")
                x+=width+gap
    return blocks


@lru_cache(maxsize=8192)
def _text_metrics(renderer_type,renderer_dpi,hinting,text,font,ismath,dpi):
    return _TEXT_RENDERERS[renderer_type,renderer_dpi].get_text_width_height_descent(text,font,ismath)


_TEXT_RENDERERS={}


def _shared_text_metrics(renderer,text,fontprop,ismath,dpi):
    """matplotlib caches text sizes per renderer, so every chart measured the same tick labels, contour
    numbers and titles again. Agg renderers of one resolution all measure a text alike."""
    if type(renderer) is not RendererAgg:
        return _matplotlib_text_metrics(renderer,text,fontprop,ismath,dpi)
    key=RendererAgg,renderer.dpi
    if key not in _TEXT_RENDERERS:
        _TEXT_RENDERERS[key]=RendererAgg(8,8,renderer.dpi)
    return _text_metrics(*key,matplotlib.rcParams["text.hinting"],text,fontprop.copy(),ismath,dpi)


_matplotlib_text_metrics=matplotlib.text._get_text_metrics_with_cache
matplotlib.text._get_text_metrics_with_cache=_shared_text_metrics


@lru_cache(maxsize=512)
def _glyph_outline(text,size,family,weight):
    """TextPath and its ink box, built once per string: the footer and titles repeat the same few
    strings on every chart, and the ink box of curved glyphs took ~0.2 s a chart (12-21)."""
    glyphs=TextPath((0,0),text,size=size,prop=FontProperties(family=family,weight=weight))
    return glyphs,path_extents(glyphs).frozen()


def kma_text(figure,canvas,text,style,family,*,baseline,color,gid,x=None,right=None,center=None,origin=None,
             limit=None,weight="normal"):
    """Glyph outlines at KMA's canvas-pixel position: x is the ink's left edge, right its right edge,
    center its middle, origin the pen position (for columns). style["yscale"] (default 1) flattens the glyphs.

    The glyphs are condensed by style["xscale"] (further, if the ink would be wider than limit pixels),
    never shrunk in height. Returns the ink's (left, right) edges and the horizontal scale used."""
    glyphs,bounds=_glyph_outline(text,style["size"],family,weight)
    xscale=style["xscale"]
    if limit is not None and bounds.width*xscale>limit:
        xscale=limit/bounds.width
    ink_left=(x if x is not None else right-bounds.width*xscale if right is not None
              else origin+bounds.x0*xscale if origin is not None else center-bounds.width*xscale/2)
    width,height=canvas
    transform=(Affine2D().scale(xscale/width,style.get("yscale",1.)/height)
               .translate((ink_left-bounds.x0*xscale)/width,(height-baseline)/height)+figure.transFigure)
    figure.add_artist(PathPatch(glyphs,transform=transform,facecolor=color,edgecolor="none",linewidth=0,
                                gid=gid,label=text,clip_on=False))
    return ink_left,ink_left+bounds.width*xscale,xscale


MONTHS=("JAN","FEB","MAR","APR","MAY","JUN","JUL","AUG","SEP","OCT","NOV","DEC")


def kma_time_footer(figure,canvas,style,init,hour):
    """KMA's two-row footer: 'VALID: 12UTC 05 DEC 2026(+ 012h)' over its KST time on the left,
    'TIME: 00UTC 05 DEC 2026' over its KST time right-aligned to the map's right edge.

    Like a table: each token is centred in a column as wide as its widest possible value (any hour,
    day, month, UTC or KST), so nothing moves from one forecast hour or date to the next.
    Returns the column left edges, in canvas pixels, by block."""
    footer=style["footer"]
    prop=FontProperties(family=KMA_SANS,size=footer["size"])
    def advance(text):
        return text_to_path.get_text_width_height_descent(text,prop,False)[0]*footer["xscale"]
    widths={"time":max(advance("00UTC"),advance("00KST")),"day":advance("00"),
            "month":max(advance(month) for month in MONTHS),"year":advance("0000"),"lead":advance("(+ 000h)")}
    space=advance(" ")
    def tokens(date,zone):
        return {"time":f"{date:%H}{zone}","day":f"{date:%d}","month":MONTHS[date.month-1],"year":f"{date:%Y}"}
    def columns(names,start):
        lefts={}
        for name in names:
            lefts[name]=start
            # The lead is written straight after the year, "2026(+ 012h)", as KMA's.
            start+=widths[name]+(0 if name=="year" and "lead" in names else space)
        return lefts
    valid=init+timedelta(hours=hour)
    top,bottom=footer["baselines"]
    lead=f"(+ {hour:03}h)"
    left_names=("time","day","month","year","lead")
    right_names=("time","day","month","year")
    left=columns(left_names,footer["date_x"]-1)
    total=sum(widths[name] for name in right_names)+space*(len(right_names)-1)
    right=columns(right_names,footer["right"]+1-total)
    kma_text(figure,canvas,"VALID:",footer,KMA_SANS,x=footer["x"],baseline=top,color="red",gid="valid-prefix")
    kma_text(figure,canvas,"TIME:",footer,KMA_SANS,origin=right["time"]-space-advance("TIME:"),baseline=top,
             color="red",gid="init-prefix")
    for lefts,date,rows in ((left,valid,(("UTC",top,"red","valid-utc"),("KST",bottom,"black","valid-kst"))),
                            (right,init,(("UTC",top,"red","init-utc"),("KST",bottom,"black","init-kst")))):
        for zone,baseline,color,gid in rows:
            values={**tokens(date+timedelta(hours=9*(zone=="KST")),zone),"lead":lead}
            for name,start in lefts.items():
                kma_text(figure,canvas,values[name],footer,KMA_SANS,origin=start+(widths[name]-advance(values[name]))/2,
                         baseline=baseline,color=color,gid=gid)
    return {"valid":left,"init":right}


def kim_time_footer(figure,canvas,style,init,hour):
    """KMA's footer as its KIM charts write it: each line is one string, its right edge at a fixed column."""
    footer=style["footer"]
    rows=footer.get("short",footer["baselines"]) if canvas[1]==660 else footer["baselines"]
    def stamp(date,zone):
        return f"{date:%H}{zone} {date:%d} {MONTHS[date.month-1]} {date:%Y}"
    kma_text(figure,canvas,"VALID:",footer,KIM_LOOK_SANS,x=footer["x"],baseline=rows[0],color="red",gid="valid-prefix")
    for zone,shift,baseline,color,prefix in (("UTC",0,rows[0],"red","TIME: "),("KST",9,rows[1],"black","")):
        start,valid=init+timedelta(hours=shift),init+timedelta(hours=shift+hour)
        kma_text(figure,canvas,f"{stamp(valid,zone)}(+ {hour:03}h)",footer,KIM_LOOK_SANS,right=footer["valid_right"]+1,
                 baseline=baseline,color=color,gid=f"valid-{zone.lower()}")
        kma_text(figure,canvas,prefix+stamp(start,zone),footer,KIM_LOOK_SANS,right=footer["right"]+1,
                 baseline=baseline,color=color,gid=f"init-{zone.lower()}")


@lru_cache(maxsize=1)
def korean_admin_boundaries():
    path=shapereader.natural_earth(resolution="10m",category="cultural",name="admin_1_states_provinces")
    source=Path(__file__).resolve().parent/"maps/korea_ctp_law.geojson"
    collection=json.loads(source.read_text(encoding="utf-8-sig"))
    south=[shape(feature["geometry"]) for feature in collection["features"]]
    if collection.get("type")!="FeatureCollection" or len(south)<2 or any(geometry.is_empty for geometry in south):
        raise ValueError("MAP Korean province boundary snapshot is incomplete")
    # KMA still draws the former Gwangju Metropolitan City (its five gu) inside the merged
    # Jeonnam-Gwangju province, so its outer boundary is drawn as one more province line.
    # It lies wholly inland, so it adds an interior line only and never touches the coast.
    former=json.loads((source.parent/"gwangju_former_boundary.geojson").read_text(encoding="utf-8"))
    former=[shape(feature["geometry"]) for feature in former.get("features",[])]
    if len(former)!=1 or former[0].is_empty:
        raise ValueError("MAP former Gwangju boundary snapshot is incomplete")
    south.extend(former)
    groups={"KOR":south,"PRK":[]}
    reader=shapereader.Reader(path)
    try:
        for record in reader.records():
            code=record.attributes.get("adm0_a3")
            if code=="PRK":
                groups[code].append(record.geometry)
    finally:
        reader.close()
    if not groups["PRK"]:
        raise ValueError("Korean first-order administrative boundary dataset is incomplete")
    return tuple(unary_union([item.boundary for item in geometries]).difference(unary_union(geometries).boundary)
                 for geometries in groups.values())


FAST_STREAMLINES = True
# Streamline arrowhead size (FancyArrowPatch mutation scale); the head's span along the line follows it.
STREAM_ARROW_SCALE = 10
# Spacing of streamline heads in canvas pixels from the KMA refinement cutover (KMA KIM: ~35-45 px).
STREAM_ARROW_LATTICE = 40
# 1281/1297 m thickness labels from the KMA refinement cutover: one per this many canvas pixels of
# line (at most THICKNESS_LABELS_MAX per line), labels at least THICKNESS_LABEL_GAP apart.
THICKNESS_LABEL_SPACING = 220
THICKNESS_LABELS_MAX = 3
THICKNESS_LABEL_GAP = 120
# Streamlines are integrated on a wind grid this many times finer than matplotlib's density grid,
# with steps this fraction of matplotlib's longest, so curves are smooth arcs, not polygons.
# The wind itself is not smoothed.
STREAM_REGRID_FACTOR = 2
STREAM_STEP_SCALE = .25
# Thin pure-blue lines antialias to pale blue; a darker blue reads like KMA's at this width.
STREAM_LINE_WIDTH = .35
STREAM_COLOR = KMA_BLUE
# From this cycle a streamline circling a low or a high ends where it comes this close (in density cells)
# to another line or to its own earlier turns, so centres are no longer filled solid. Lines gathering
# along convergence zones are untouched (user 12-22: some gathering, as on KMA's KIM charts, is wanted).
STREAM_LOOP_CUTOVER = "2026122212"
STREAM_LOOP_GAP = .04


# Delaunay triangulations of the streamline source grids, one per domain and map extent, kept for
# the life of the render process: the grid never changes between charts.
_STREAM_TRIANGULATIONS = {}


def regrid_vectors(x, y, u, v, shape, target_extent):
    """cartopy.vector_transform.vector_scalar_to_grid for a source grid already in the target
    projection, with the triangulation cached.

    cartopy calls scipy's griddata(method="linear") once per component, and griddata builds a
    Delaunay triangulation of the ~28,000 source points every time, which took about 14% of a
    lead's render. LinearNDInterpolator over the same default triangulation computes the same
    values, so the regridded field, and so the streamlines, are unchanged.
    """
    x0, x1, y0, y1 = target_extent
    xr, yr = x1 - x0, y1 - y0
    nx, ny = shape
    key = (x.tobytes(), y.tobytes(), tuple(float(value) for value in target_extent), nx, ny)
    cached = _STREAM_TRIANGULATIONS.get(key)
    if cached is None:
        gx, gy = np.meshgrid(x, y)
        points = np.column_stack([(gx.ravel() - x0) / xr, (gy.ravel() - y0) / yr])
        x_grid, y_grid = np.meshgrid(np.linspace(0, 1, nx), np.linspace(0, 1, ny))
        cached = Delaunay(points), x_grid, y_grid
        if len(_STREAM_TRIANGULATIONS) >= 8:
            _STREAM_TRIANGULATIONS.clear()
        _STREAM_TRIANGULATIONS[key] = cached
    triangulation, x_grid, y_grid = cached
    regridded = tuple(LinearNDInterpolator(triangulation, np.asanyarray(component).ravel())((x_grid, y_grid))
                      for component in (u, v))
    return (x_grid * xr + x0, y_grid * yr + y0) + regridded


def thin_screen(screen,cell=1.):
    """Keep only a line's first vertex in each cell-pixel square, plus its last vertex.

    A line that runs into a convergence centre keeps integrating on the spot, circling it in steps
    under a pixel: on ICON 2026120600 +18 h (Korea 850 hPa) nearly all of a chart's vertices piled
    up within a few pixels of one centre. Head placement queried every vertex near each of thousands
    of candidates there, which took all the runner's memory and stalled the whole run. A line that
    revisits a square adds nothing to head placement, so the pile-up collapses to a few vertices.
    """
    if len(screen)<3:
        return screen
    cells=np.floor(screen/cell).astype(np.int64)
    _,first=np.unique(cells,axis=0,return_index=True)
    keep=np.unique(np.r_[first,len(screen)-1])
    return screen[keep]


def even_head_positions(screens,box,*,lattice,half,bundle_radius=5,bundle_lines=3,step=3.):
    """(line, arc length) of each head on an even triangular lattice over box (x0, y0, x1, y1).

    Candidate points every step pixels along every line; each lattice node, lattice pixels apart,
    takes the nearest candidate within half a spacing that is not in a bundle of converging lines
    (bundle_lines or more other lines within bundle_radius) and keeps 0.6 lattice from heads
    already placed. The bundle test runs only for candidates a node reaches, nearest first, which
    gives the same heads as testing every candidate.
    """
    geometry=[];centres=[];owners=[];arcs=[]
    for index,screen in enumerate(screens):
        lengths=np.r_[0,np.cumsum(np.linalg.norm(np.diff(screen,axis=0),axis=1))]
        unique=np.r_[True,np.diff(lengths)>1e-6]
        screen,lengths=screen[unique],lengths[unique]
        geometry.append((screen,lengths))
        if len(lengths)<2 or lengths[-1]<2*half+step:
            continue
        distance=np.arange(half+step,lengths[-1]-half-step,step)
        if not len(distance):
            continue
        centres.append(np.column_stack([np.interp(distance,lengths,screen[:,axis]) for axis in (0,1)]))
        owners.append(np.full(len(distance),index));arcs.append(distance)
    if not centres:
        return geometry,[]
    centres=np.concatenate(centres);owners=np.concatenate(owners);arcs=np.concatenate(arcs)
    points=np.concatenate([screen for screen,_ in geometry])
    point_owner=np.concatenate([np.full(len(screen),number) for number,(screen,_) in enumerate(geometry)])
    point_tree=cKDTree(points)
    free={}
    def is_free(number):
        if number not in free:
            hits=point_tree.query_ball_point(centres[number],bundle_radius)
            free[number]=len(set(point_owner[hits].tolist())-{owners[number]})<bundle_lines
        return free[number]
    tree=cKDTree(centres)
    x0,y0,x1,y1=box
    rows=np.arange(y0,y1+lattice,lattice*np.sqrt(3)/2)
    chosen=[];placed=[]
    for row_number,y in enumerate(rows):
        for x in np.arange(x0+(lattice/2 if row_number%2 else 0),x1+lattice,lattice):
            near=tree.query_ball_point((x,y),lattice/2)
            if not near:
                continue
            near=np.asarray(near)
            distance=np.hypot(centres[near,0]-x,centres[near,1]-y)
            number=next((int(near[k]) for k in np.argsort(distance,kind="stable") if distance[k]<lattice/2
                         and is_free(int(near[k]))),None)
            if number is None:
                continue
            centre=centres[number]
            if placed and np.min(np.hypot(*(np.asarray(placed)-centre).T))<.6*lattice:
                continue
            placed.append(centre);chosen.append((int(owners[number]),float(arcs[number])))
    return geometry,chosen


def even_stream_arrows(ax,screens,*,lattice,color,bundle_radius=5,bundle_lines=3,step=3.):
    """Heads at an even spacing over the whole map, like KMA's KIM stream charts.

    Heads spread evenly across continuous flow instead of clustering where one line's stagger
    lines up with another's; see even_head_positions.
    """
    half=5*STREAM_ARROW_SCALE/8
    box=ax.get_window_extent()
    geometry,chosen=even_head_positions(screens,(box.x0,box.y0,box.x1,box.y1),lattice=lattice,half=half,
                                        bundle_radius=bundle_radius,bundle_lines=bundle_lines,step=step)
    arrows=[]
    to_data=ax.transData.inverted()
    for owner,arc in chosen:
        screen,lengths=geometry[owner]
        positions=np.array([np.interp((arc-half,arc+half),lengths,screen[:,axis]) for axis in (0,1)]).T
        tail,head=to_data.transform(positions)
        arrow=FancyArrowPatch(tail,head,transform=ax.transData,arrowstyle="->",mutation_scale=STREAM_ARROW_SCALE,
                             color=color,linewidth=STREAM_LINE_WIDTH+.05,fill=False,shrinkA=0,shrinkB=0,zorder=6,
                             clip_on=True,gid="stream-direction-arrow")
        # Not add_patch: the map's limits are fixed, and measuring each head for autoscaling took ~1 s a lead.
        ax.add_artist(arrow)
        arrows.append(arrow)
    return arrows


def stream_direction_arrows(ax,segments,*,color=None,spacing=150,clearance=16,bundle_radius=5,
                            bundle_lines=3,lattice=None):
    """Stagger small open heads along arc length, without changing integrated stream paths.

    Like KMA's charts, heads are thinned where lines converge: none is drawn where bundle_lines
    or more other lines pass within bundle_radius pixels, nor closer than clearance pixels to a
    head already placed.
    """
    color=STREAM_COLOR if color is None else color
    arrows=[]
    placed={}
    screens=[thin_screen(ax.transData.transform(segment)) for segment in segments
             if len(segment)>=2 and np.isfinite(segment).all()]
    if lattice is not None:
        return even_stream_arrows(ax,screens,lattice=lattice,color=color,bundle_radius=bundle_radius,
                                  bundle_lines=bundle_lines)
    owners=np.concatenate([np.full(len(screen),number) for number,screen in enumerate(screens)]) if screens else np.zeros(0,int)
    tree=cKDTree(np.concatenate(screens)) if screens else None
    def bundled(centre,own):
        if tree is None:
            return False
        return len(set(owners[tree.query_ball_point(centre,bundle_radius)].tolist())-{own})>=bundle_lines
    for index,screen in enumerate(screens):
        lengths=np.r_[0,np.cumsum(np.linalg.norm(np.diff(screen,axis=0),axis=1))]
        unique=np.r_[True,np.diff(lengths)>1e-6]
        screen,lengths=screen[unique],lengths[unique]
        if len(lengths)<2 or lengths[-1]<spacing*.3:
            continue
        offset=spacing*(.2+.65*((index*.61803398875)%1))
        half=5*STREAM_ARROW_SCALE/8
        for distance in np.arange(offset,lengths[-1]-5,spacing):
            positions=np.array([[np.interp(s,lengths,screen[:,axis]) for axis in (0,1)]
                                for s in (max(0,distance-half),min(lengths[-1],distance+half))])
            centre=positions.mean(axis=0)
            if bundled(centre,index):
                continue
            cell=tuple((centre//clearance).astype(int))
            if any(np.hypot(*(centre-other))<clearance
                   for dx in (-1,0,1) for dy in (-1,0,1) for other in placed.get((cell[0]+dx,cell[1]+dy),())):
                continue
            placed.setdefault(cell,[]).append(centre)
            tail,head=ax.transData.inverted().transform(positions)
            arrow=FancyArrowPatch(tail,head,transform=ax.transData,arrowstyle="->",mutation_scale=STREAM_ARROW_SCALE,
                                 color=color,linewidth=STREAM_LINE_WIDTH+.05,fill=False,shrinkA=0,shrinkB=0,zorder=6,
                                 clip_on=True,gid="stream-direction-arrow")
            ax.add_patch(arrow)
            arrows.append(arrow)
    return arrows


def tracked_title(text, properties, tracking):
    """Keep glyph outlines intact while adjusting their horizontal advance in points."""
    converter = TextToPath()
    font = get_font(findfont(properties))
    font.set_size(converter.FONT_SCALE, converter.DPI)
    glyphs, shapes, _ = converter.get_glyphs_with_font(font, text)
    scale = properties.get_size_in_points() / converter.FONT_SCALE
    paths = []
    for index, (name, x, y, size) in enumerate(glyphs):
        vertices, codes = shapes[name]
        if len(vertices):
            paths.append(MplPath(vertices * size * scale + (x * scale + index * tracking, y * scale), codes))
    return MplPath.make_compound_path(*paths)


def fit_heading(figure,heading,right,tracking=0,width_scale=1.,baseline_reference=None):
    """Tighten requested tracking, then condense only if the right boundary requires it."""
    box=heading.get_window_extent(figure.canvas.get_renderer())
    available=right*figure.bbox.width-box.x0
    if box.width<=available and not tracking and width_scale == 1. and baseline_reference is None:
        return 1.
    glyphs=(tracked_title(heading.get_text(),heading.get_fontproperties(),tracking) if tracking
            else TextPath((0,0),heading.get_text(),prop=heading.get_fontproperties()))
    bounds=glyphs.get_extents()
    baseline_bounds=(TextPath((0,0),baseline_reference,prop=heading.get_fontproperties()).get_extents()
                     if baseline_reference is not None else bounds)
    factor=figure.dpi/72
    scale=min(width_scale,available/(bounds.width*factor))
    left=box.x1-bounds.width*factor*scale if heading.get_ha()=="right" else box.x0
    transform=Affine2D().scale(factor*scale,factor).translate(left-bounds.x0*factor*scale,box.y0-baseline_bounds.y0*factor)
    patch=PathPatch(glyphs,transform=transform,color=heading.get_color(),linewidth=0,
                    gid="compressed-model-title" if heading.get_gid()=="model-title" else "compressed-product-title",clip_on=False)
    figure.add_artist(patch)
    heading.set_visible(False)
    return scale


def relative_vorticity(arrays, level=500):
    return mpcalc.vorticity(arrays[f"wind_u_{level}"] * units("m/s"), arrays[f"wind_v_{level}"] * units("m/s"),
                           longitude=arrays["longitude"] * units.degree, latitude=arrays["latitude"] * units.degree,
                           crs=CRS.from_epsg(4326)).to("1/s").m * 1e5


def wind_speed(arrays, level):
    """m/s; an ensemble mean brings its members' mean speed, which the mean wind vector understates."""
    own = arrays.get(f"wind_speed_{level}")
    return np.hypot(arrays[f"wind_u_{level}"], arrays[f"wind_v_{level}"]) if own is None else own


def equivalent_potential_temperature(arrays, level):
    if f"theta_e_{level}" in arrays:
        return arrays[f"theta_e_{level}"]   # an ensemble mean of the members' own values
    q = np.maximum(arrays[f"specific_humidity_{level}"], 1e-9) * units("kg/kg")
    temp = arrays[f"temperature_{level}"] * units.kelvin
    dewpoint = mpcalc.dewpoint_from_specific_humidity(level * units.hPa, q)
    return mpcalc.equivalent_potential_temperature(level * units.hPa, temp, dewpoint).to("K").m


# How far past the frame (fraction of the map) a KMA-style centre may sit and still show its cut label.
FRAME_SPILL = .02


# Contour pre-smoothing in kilometres, so fine grids (KIM-like UKMO, ICON, CMC) are drawn as smoothly
# as 0.25-degree ones; KMA's KIM charts fit ~30 km. The old cell-based widths were 1.1 / 0.7 cells.
CONTOUR_SMOOTH_KM = {"asia": 30., "hkor": 20.}


def contour_sigma(latitude, longitude, km, center_latitude):
    """Gaussian sigma in grid cells (rows, columns) for a width in kilometres."""
    dy = float(np.median(np.abs(np.diff(latitude)))) * 111
    dx = float(np.median(np.abs(np.diff(longitude)))) * 111 * np.cos(np.deg2rad(center_latitude))
    return km / dy, km / dx


def smooth_valid(value, sigma, valid_mask=None):
    if valid_mask is None:
        return gaussian_filter(value, sigma)
    weights = gaussian_filter(np.asarray(valid_mask,dtype=float),sigma)
    values = gaussian_filter(np.where(valid_mask,value,0).astype(float),sigma)
    return np.divide(values,weights,out=np.zeros_like(values),where=weights>1e-8)


def extrema_candidates(value, latitude, longitude, radius_km, prominence, high, valid_mask=None, smooth_km=None,
                       cache=None):
    """Find distinct closed extrema, rejecting flat and weak undulations.

    smooth_km sets the pre-smoothing in kilometres so every model is judged at the same
    effective resolution; without it the legacy 0.8-cell smoothing is used.

    cache: a dict kept by the caller while ``value`` and ``valid_mask`` stay alive; the two
    Gaussian smoothings and the neighbourhood extremes (none depends on prominence) are computed
    once per value, mask, smoothing and radius (12-21: a chart asked for the same ones 4-8 times).
    """
    lat_step = float(np.median(np.abs(np.diff(latitude))))
    lon_step = float(np.median(np.abs(np.diff(longitude))))
    ry = max(2, int(radius_km / (111 * lat_step)))
    rx = max(2, int(radius_km / (111 * .8 * lon_step)))
    fy, fx = np.ogrid[-ry:ry+1, -rx:rx+1]
    footprint = (fy / ry)**2 + (fx / rx)**2 <= 1
    if valid_mask is not None and not np.any(valid_mask):
        return []
    sigma = .8 if smooth_km is None else (smooth_km / (111 * lat_step), smooth_km / (111 * .8 * lon_step))
    key = None if cache is None else (id(value), id(valid_mask), sigma)
    smooth = None if key is None else cache.get(key)
    if smooth is None:
        smooth = smooth_valid(np.asarray(value, dtype=float),sigma,valid_mask)
        if key is not None:
            cache[key] = smooth
    allowed = valid_mask
    search = smooth if allowed is None else np.where(allowed,smooth,-np.inf if high else np.inf)
    background_key = None if key is None else (*key, ry, rx)
    background = None if background_key is None else cache.get(background_key)
    if background is None:
        background = smooth_valid(smooth,(max(2,ry/2),max(2,rx/2)),allowed)
        if background_key is not None:
            cache[background_key] = background
    strength = (smooth - background) * (1 if high else -1)
    tolerance = 64*np.finfo(float).eps*max(1, float(np.nanmax(np.abs(value))))
    # Every circular extreme is also extreme in this inscribed, separable rectangle.
    size = (2 * int(ry / np.sqrt(2)) + 1, 2 * int(rx / np.sqrt(2)) + 1)
    neighborhood_key = None if key is None else (*key, size, bool(high))
    neighborhood = None if neighborhood_key is None else cache.get(neighborhood_key)
    if neighborhood is None:
        neighborhood = (maximum_filter if high else minimum_filter)(search, size=size, mode="nearest")
        if neighborhood_key is not None:
            cache[neighborhood_key] = neighborhood
    peaks = (smooth == neighborhood) & (strength > max(prominence, tolerance)) & np.isfinite(value)
    if valid_mask is not None:
        peaks &= binary_erosion(valid_mask,iterations=3)
    peaks[:2] = peaks[-2:] = False
    peaks[:, :2] = peaks[:, -2:] = False
    if np.any(peaks):
        padded = np.pad(search, ((ry, ry), (rx, rx)), mode="edge")
        for row, col in np.argwhere(peaks):
            neighbors = padded[row:row+2*ry+1, col:col+2*rx+1][footprint]
            if np.any(neighbors > smooth[row,col] if high else neighbors < smooth[row,col]):
                peaks[row,col] = False
    components, _ = label(peaks)
    result = []
    for number, region in enumerate(find_objects(components), 1):
        if region is None:
            continue
        cells = np.argwhere(components[region] == number)
        row, col = cells[np.argmax(strength[region][components[region] == number])]
        row, col = row + region[0].start, col + region[1].start
        # Refine to a native-grid extreme: the cross never uses a smoothed coordinate.
        y0, x0 = row-1, col-1
        local = value[row-1:row+2, col-1:col+2]
        if allowed is not None:
            local = np.where(allowed[row-1:row+2,col-1:col+2],local,np.nan)
        index = np.nanargmax(local) if high else np.nanargmin(local)
        dy, dx = np.unravel_index(index, local.shape)
        row, col = y0 + dy, x0 + dx
        result.append((float(strength[row, col]), row, col, float(value[row, col])))
    return sorted(result, reverse=True)


def center_candidates(value, latitude, longitude, domain, kind, high, valid_mask=None, *, model_id=None):
    prominence, radius = center_parameters(domain, kind, model_id)
    radii = (radius, radius*2) if domain == "asia" and kind in ("pressure", "height") else (radius,)
    candidates = {}
    # Broad closed systems can look weak against a small-radius background.
    for scale in radii:
        for item in extrema_candidates(value, latitude, longitude, scale, prominence, high,valid_mask):
            key = (item[1], item[2])
            if key not in candidates or item[0] > candidates[key][0]:
                candidates[key] = item
    return sorted(candidates.values(), reverse=True)


def great_circle_km(lat1, lon1, lat2, lon2):
    lat1, lat2 = np.deg2rad(lat1), np.deg2rad(lat2)
    dlat, dlon = lat2-lat1, np.deg2rad(lon2-lon1)
    return 2*6371*np.arcsin(np.sqrt(np.clip(np.sin(dlat/2)**2+np.cos(lat1)*np.cos(lat2)*np.sin(dlon/2)**2,0,1)))


def spaced_centers(candidates, latitude, longitude, spacing_km, limit):
    """Strongest first; drop a centre within spacing_km of a kept centre of the same kind."""
    kept = []
    for item in sorted(candidates, reverse=True):
        _, row, col = item[:3]
        if any(great_circle_km(latitude[row], longitude[col], latitude[other[1]], longitude[other[2]]) < spacing_km
               for other in kept):
            continue
        kept.append(item)
        if len(kept) >= limit:
            break
    return kept


def merge_similar_centers(candidates,latitude,longitude,distance_km,temperature_difference=2):
    retained=[]
    for item in candidates:
        _,row,col,value=item[:4]
        duplicate=False
        for kept in retained:
            _,other_row,other_col,other_value=kept[:4]
            if abs(value-other_value)>temperature_difference:
                continue
            lat1,lat2=np.deg2rad(latitude[row]),np.deg2rad(latitude[other_row])
            dlat=lat2-lat1
            dlon=np.deg2rad(longitude[other_col]-longitude[col])
            distance=2*6371*np.arcsin(np.sqrt(np.clip(np.sin(dlat/2)**2+np.cos(lat1)*np.cos(lat2)*np.sin(dlon/2)**2,0,1)))
            if distance<distance_km:
                duplicate=True
                break
        if not duplicate:
            retained.append(item)
    return retained


def prune_closed_paths(paths,levels,predicate,inverse):
    """Remove entire suspect rings, preserving every vertex of every open contour."""
    result=[]
    for path,level in zip(paths,levels):
        if path.codes is None or not len(path.vertices):
            result.append(path)
            continue
        starts=np.flatnonzero(path.codes==MplPath.MOVETO)
        vertices,codes=[],[]
        for start,end in zip(starts,np.r_[starts[1:],len(path.vertices)]):
            ring=path.vertices[start:end]
            closed=path.codes[end-1]==MplPath.CLOSEPOLY or (len(ring)>2 and np.allclose(ring[0],ring[-1]))
            if closed and predicate(inverse(ring),float(level)):
                continue
            vertices.append(ring)
            codes.append(path.codes[start:end])
        result.append(MplPath(np.concatenate(vertices) if vertices else np.empty((0,2)),
                              np.concatenate(codes) if codes else np.empty(0,dtype=np.uint8)))
    return result


# Map projections and projected model grids, kept for the life of the render process: a lead draws ~25
# charts on two maps and one or two grids, and each chart projected the whole grid again.
_PROJECTIONS={}
_GRIDS=OrderedDict()
_GRIDS_KEPT=4


def map_projection(spec):
    key=(tuple(spec["center"]),tuple(spec["parallels"]),spec.get("radius"))
    projection=_PROJECTIONS.get(key)
    if projection is None:
        globe=ccrs.Globe(ellipse=None,semimajor_axis=spec["radius"],semiminor_axis=spec["radius"]) if "radius" in spec else None
        projection=ccrs.LambertConformal(central_longitude=spec["center"][0],central_latitude=spec["center"][1],
                                         standard_parallels=spec["parallels"],globe=globe)
        projection.project_geometry=remembered_geometry(projection.project_geometry)
        _PROJECTIONS[key]=projection
    return projection


def remembered_geometry(project):
    """project_geometry that keeps the last few hundred results: every chart projects the same
    gridlines and map outline again."""
    results=OrderedDict()
    def remembered(geometry,src_crs=None):
        key=(geometry.geom_type,geometry.wkb,src_crs)
        if key not in results:
            results[key]=project(geometry,src_crs)
            while len(results)>400:
                results.popitem(last=False)
        results.move_to_end(key)
        return results[key]
    return remembered


def projected_grid(projection,spec,border,latitude,longitude):
    """A model grid on the map: coordinates, projected coordinates, the points on or near the map and
    the row and column window holding them. Callers never change the arrays, which are shared."""
    latitude,longitude=np.asarray(latitude),np.asarray(longitude)
    key=(projection.proj4_init,tuple(spec["xlim"]),tuple(spec["ylim"]),border,latitude.dtype.str,longitude.dtype.str,
         latitude.tobytes(),longitude.tobytes())
    grid=_GRIDS.get(key)
    if grid is None:
        gx,gy=np.meshgrid(longitude,latitude)
        coordinates=projection.transform_points(ccrs.PlateCarree(),gx,gy)
        inside=((coordinates[:,:,0]>=spec["xlim"][0]-border*np.ptp(spec["xlim"])) &
                (coordinates[:,:,0]<=spec["xlim"][1]+border*np.ptp(spec["xlim"])) &
                (coordinates[:,:,1]>=spec["ylim"][0]-border*np.ptp(spec["ylim"])) &
                (coordinates[:,:,1]<=spec["ylim"][1]+border*np.ptp(spec["ylim"])))
        window=[]
        for axis in (1,0):
            # Two more cells on each side, so the window's edge is never next to a drawn cell.
            shown=np.flatnonzero(inside.any(axis=axis))
            window.append(slice(max(shown[0]-2,0),shown[-1]+3) if len(shown) else slice(None))
        grid={"latitude":latitude,"longitude":longitude,"xx":gx,"yy":gy,
              "projected":coordinates,"visible":inside,"window":tuple(window)}
        _GRIDS[key]=grid
        while len(_GRIDS)>_GRIDS_KEPT:
            _GRIDS.popitem(last=False)
    _GRIDS.move_to_end(key)
    return grid


def on_map(grid,value):
    """x, y and value of a field for contouring, cut to the window around the map: contouring walks
    every cell of the grid for every level, and half of the Asia grid lies outside the map."""
    window=grid["window"]
    points=grid["projected"][window]
    return points[:,:,0],points[:,:,1],value[window]


def chart_settings(cycle, profile=None):
    """matplotlib settings of KMA's KIM look; earlier cycles keep the ones they were drawn with."""
    return matplotlib.rc_context(KIM_LOOK_RC) if kim_look_enabled(cycle, profile) else nullcontext()


def in_chart_settings(draw):
    @wraps(draw)
    def drawn(arrays, cycle, *arguments, **options):
        with chart_settings(cycle, options.get("profile")):
            return draw(arrays, cycle, *arguments, **options)
    return drawn


@in_chart_settings
def render(arrays, cycle, hour, product, domain, target, accumulation=None, *,
           model_name="Public model", precipitation_hours=3,
           precipitation_field="total_precipitation_3h", source_note=None,
           pressure_only=False, upper_level_override=None, physical_barb_spacing=False,
           profile=None, model_id=None, field_masks=None,contour_filter=None,diagnostic_snowfall=False,
           diagnostic_label=None,interpolated_label=None,return_frame=False,panel=False):
    started = time.perf_counter()
    xx, yy = np.meshgrid(arrays["longitude"], arrays["latitude"])
    plate = ccrs.PlateCarree()
    spec = map_spec(domain, cycle, profile)
    korea = domain == "hkor"
    public=profile==PUBLIC_PROFILE
    shared_rain_boundary=public and cycle>=WINTER_REGION_CUTOVER
    font_scale=(1.25 if korea else 1.35) if public else 1
    def fs(size):
        return size*font_scale
    field_masks = field_masks or {}
    kma_drawing = public and kma_style(cycle)
    center_colors = upper_center_colors(cycle, profile)
    kma_refine = kma_refine_enabled(cycle, profile)
    style3 = kma_style3_enabled(cycle, profile)
    look = kim_look_enabled(cycle, profile)
    line_thin = LINE_THIN*THIN_LINE_SCALE if style3 else LINE_THIN
    thin_scale = THIN_LINE_SCALE if style3 else 1.
    figure = None
    try:
        # Public charts are drawn on KMA's KIM canvas for this product, the map inside KMA's frame.
        layout = kim_layout(domain, product, panel, look) if kim_layout_enabled(cycle, profile) else None
        if layout:
            canvas = layout["canvas"]
            # Points per canvas pixel.
            pixel = 72/layout["dpi"]
            # Drawn at 160 dpi on a whole number of pixels, then resampled to the canvas, so figure
            # fractions land on the same canvas pixels (a fractional size put the frame 0.6 px off).
            figure = plt.figure(figsize=tuple(round(size*160/layout["dpi"])/160 for size in canvas), dpi=160)
            left, top, right, bottom = layout["frame"]
            map_axes = (left/canvas[0], 1-bottom/canvas[1], (right-left)/canvas[0], (bottom-top)/canvas[1])
        else:
            figure = plt.figure(figsize=spec["figsize"], dpi=160)
            map_axes = LEGACY_MAP_AXES.get(domain, spec["axes"]) if public else spec["axes"]
        projection = map_projection(spec)
        ax = figure.add_axes(map_axes, projection=projection)
        ax.set_xlim(*spec["xlim"])
        ax.set_ylim(*spec["ylim"])
        if layout:
            # KMA's maps are not quite equal-aspect; the extent fills KMA's frame exactly.
            ax.set_aspect("auto")
            for spine in ax.spines.values():
                # Unsnapped, the frame line stays centred on KMA's frame (snapping moved it ~0.3 px);
                # drawn over everything inside, so hatching and labels never cover the frame.
                spine.set_snap(False)
                spine.set_zorder(50)
                if look:
                    spine.set_color(KIM_LOOK_FRAME)
                    spine.set_linewidth(pixel)
        # KMA: 1 px black coasts and borders on the Korea map, 2 px gray ones on the Asia map.
        coast = (KMA_BLACK if korea else KMA_GRAY) if public else ("#252525" if korea else "#666666")
        coast_width = (.5 if korea else .9) if public else .5
        if look:
            coast_width = KIM_LOOK_COASTS["panel" if panel else domain]["shore"]*pixel
        if look and not korea:
            for kind, lines in kim_map.asia_lines(projection, spec).items():
                ax.add_collection(LineCollection(lines, colors=coast, linewidths=KIM_LOOK_COASTS[domain][kind]*pixel, zorder=4,
                                                 capstyle="round"), autolim=False)
        else:
            ax.add_feature(cfeature.NaturalEarthFeature("physical", "coastline" if korea else "land", "10m" if korea else "50m",
                                                      edgecolor=coast, facecolor="none"), linewidth=coast_width, zorder=4)
            ax.add_feature(cfeature.NaturalEarthFeature("cultural", "admin_0_boundary_lines_land", "50m", edgecolor=coast, facecolor="none"), linewidth=.5 if public else .3, zorder=4)
        if korea:
            boundaries=ax.add_geometries(korean_admin_boundaries(),crs=plate,
                                         edgecolor=KMA_BLACK if public else "#666666",facecolor="none",
                                         linewidth=coast_width if look else .45 if public else .35,zorder=4.2)
            boundaries.set_gid("korean-admin-boundaries")
        # KMA: 1 px mid-gray dashes about 3 px on, 2.5 px off; the old .35 pt dots were barely visible.
        # KMA labels longitudes on the top and bottom edges and latitudes on the sides only; a parallel
        # leaving through the top edge (60N on the Asia map) is not labelled there.
        sides = {"top": "x", "bottom": "x", "left": "y", "right": "y"} if layout else True
        if look:
            sides = False
            kim_map.draw_edge_names(figure, projection, spec, layout, step=5 if korea else 10,
                                    size=KIM_LOOK_EDGE_NAMES["panel" if panel else domain], above=ax.get_zorder())
        grid = ax.gridlines(crs=plate, draw_labels=sides, linewidth=GRID_WIDTH if layout else .35,
                           color=GRID_COLOR if layout else "#777777",
                           linestyle=KIM_LOOK_GRID_DASHES if look else GRID_DASHES if layout else (0, (2, 4)), x_inline=False, y_inline=False)
        grid.xlocator = FixedLocator(np.arange(30, 211, 5 if korea else 10))
        grid.ylocator = FixedLocator(np.arange(-20, 91, 5 if korea else 10))
        grid.xlabel_style = grid.ylabel_style = {"size": fs(5.4), "color": "#555555"}
        if not layout:
            grid.top_labels = grid.right_labels = True
        grid.rotate_labels = False
        grid.xpadding = grid.ypadding = -3
        # Only the map's final position is needed here (for the colour bar); a full draw of the
        # map, features and grid labels cost about 0.15 s per Asia chart and gave the same position.
        ax.apply_aspect()
        pos = ax.get_position()
        if layout:
            bar_left, bar_top, bar_right, bar_bottom = layout["bar"]
            cax = figure.add_axes([bar_left/canvas[0], 1-bar_bottom/canvas[1], (bar_right-bar_left)/canvas[0],
                                   (bar_bottom-bar_top)/canvas[1]])
        else:
            cax = figure.add_axes([pos.x1 + (.004 if public and korea else .012), pos.y0, .013, pos.height])
        if public and model_smoothing(cycle):
            sigma = contour_sigma(arrays["latitude"], arrays["longitude"], CONTOUR_SMOOTH_KM[domain], spec["center"][1])
        else:
            sigma = .7 if korea else 1.1
        border = .04 if public and korea else .006
        def map_grid(latitude,longitude):
            return projected_grid(projection,spec,border,latitude,longitude)
        base_grid=map_grid(arrays["latitude"],arrays["longitude"])
        projected,visible=base_grid["projected"],base_grid["visible"]
        rain_grid=(map_grid(arrays["precipitation_latitude"],arrays["precipitation_longitude"])
                   if product in {"surfce","acrain","acptot"} and "precipitation_latitude" in arrays else None)
        rain_path=rain_cut=None
        def precipitation_region():
            nonlocal rain_path,rain_cut
            if rain_path is not None:
                return rain_path
            cumulative=product.startswith("acrain")
            rain=accumulation if cumulative else arrays.get(precipitation_field,arrays.get("precipitation"))
            if rain is None:
                raise ValueError("Snow panels require matching interval or cumulative precipitation")
            grid=(map_grid(arrays["precipitation_latitude"],arrays["precipitation_longitude"])
                  if "precipitation_latitude" in arrays else base_grid)
            if np.shape(rain)!=grid["visible"].shape:
                raise ValueError("Snow precipitation boundary grid differs")
            valid=field_masks.get("total_precipitation" if cumulative else precipitation_field)
            allowed=grid["visible"] if valid is None else grid["visible"]&valid
            cutoff=precipitation_threshold(cycle)
            value=np.ma.masked_where(~allowed,strict_display_values(rain,cutoff))
            rain_cut=(*on_map(grid,value),cutoff)
            region=ax.contourf(*rain_cut[:3],
                               levels=[cutoff,max(float(np.max(rain))+1,1)],colors="none",
                               transform=projection,corner_mask=True)
            rain_path=MplPath.make_compound_path(*region.get_paths())
            region.remove()
            return rain_path

        def clip_snow_to_rain(artist):
            artist.set_clip_path(precipitation_region(),ax.transData)
            artist.set_clip_box(ax.bbox)

        def outline_rain_cut(fill):
            # 강수 영역에서 잘려 나간 눈 영역의 가장자리에도 테두리를 긋는다.
            # 강수 경계선을 눈이 칠해진 곳에만 남긴다. 눈 등치선 자체가 바깥에 있는 작은 영역도 이 선이 두른다.
            shaded=MplPath.make_compound_path(*fill.get_paths())
            # Agg 는 빈 클립 경로를 '자르지 않음'으로 처리하므로, 눈이 없으면 긋지 않는다.
            if not len(shaded.vertices):
                return
            precipitation_region()
            line=ax.contour(*rain_cut[:3],levels=[rain_cut[3]],colors="#282828",
                            linewidths=.35,transform=projection,zorder=3,corner_mask=True)
            line.set_gid("precipitation-cut-edge")
            # 선 반 폭만큼 넓힌 영역으로 자른다. 눈과 비의 경계가 겹치는 곳도 강수 테두리와 같은 굵기가 된다.
            half=.35/2/72*np.ptp(spec["xlim"])/(ax.get_position().width*figure.get_figwidth())
            widened=MplPath.make_compound_path(*(MplPath(shaded.vertices+offset,shaded.codes)
                                                 for offset in ((half,0),(-half,0),(0,half),(0,-half))))
            line.set_clip_path(widened,ax.transData)
            line.set_clip_box(ax.bbox)
        if not korea and not look:
            ax.text(120, 70, "70N", transform=plate, fontsize=fs(5.4), color="#555555", ha="center", va="bottom",
                    bbox={"facecolor":"white", "edgecolor":"none", "alpha":.65, "pad":.3}, zorder=7)

        @contextmanager
        def coarse_fields():
            """Draw from ``arrays["coarse"]`` on its own grid: the fields (MSLP, pressure levels) a model has
            only on a coarser grid than its surface fields (policy.gfs_own_grids)."""
            nonlocal arrays,base_grid,projected,visible,sigma
            if "coarse" not in arrays:
                yield
                return
            kept=arrays,base_grid,projected,visible,sigma
            arrays=arrays["coarse"]
            base_grid=map_grid(arrays["latitude"],arrays["longitude"])
            projected,visible=base_grid["projected"],base_grid["visible"]
            sigma=contour_sigma(arrays["latitude"],arrays["longitude"],CONTOUR_SMOOTH_KM[domain],spec["center"][1])
            try:
                yield
            finally:
                arrays,base_grid,projected,visible,sigma=kept

        def contour(value, levels, color="black", width=.55, text_size=7.7, smooth=True, label_levels=None, label_color=None,valid_mask=None,quality_kind=None,sparse_zero=False,zorder=5,label_spacing=None,dense_labels=False):
            if look and np.ndim(width):
                weights=KIM_LOOK_CONTOURS["panel" if panel else "hkor_light" if korea and product=="anlsfc" else domain]
                width=np.where(np.asarray(width)>=LINE_THICK,weights["thick"],weights["thin"])*pixel
            values = smooth_valid(value,sigma,valid_mask) if smooth else value
            allowed = visible if valid_mask is None else visible & valid_mask
            obj = ax.contour(*on_map(base_grid, np.ma.masked_where(~allowed, values)),
                             levels=levels, colors=color, linewidths=width, linestyles="solid", transform=projection, zorder=zorder,corner_mask=True)
            if contour_filter is not None and quality_kind is not None:
                inverse=lambda points:plate.transform_points(projection,points[:,0],points[:,1])[:,:2]
                obj.set_paths(prune_closed_paths(obj.get_paths(),obj.levels,
                                                lambda points,level:contour_filter(points,level,quality_kind),inverse))
            labels = obj.levels if label_levels is None else np.intersect1d(obj.levels, label_levels)
            manual=None
            if sparse_zero and 0 in labels:
                segments=obj.allsegs[list(obj.levels).index(0)]
                choices=[]
                for segment in segments:
                    if len(segment)<3:
                        continue
                    screen=ax.transData.transform(segment)
                    length=np.sum(np.linalg.norm(np.diff(screen,axis=0),axis=1))
                    if length>350:
                        middle=segment[len(segment)//2]
                        nx=(middle[0]-spec["xlim"][0])/np.ptp(spec["xlim"])
                        ny=(middle[1]-spec["ylim"][0])/np.ptp(spec["ylim"])
                        if .04<nx<.96 and .04<ny<.96:
                            choices.append((length,middle))
                manual=[]
                for _,point in sorted(choices,key=lambda item:item[0],reverse=True):
                    if all(np.linalg.norm(ax.transData.transform(point)-ax.transData.transform(other))>300 for other in manual):
                        manual.append(point)
                    if len(manual)==3:
                        break
                if not manual:
                    labels=[]
            if look and len(labels):
                pending.append((obj,labels,label_color,label_spacing,dense_labels))
                return obj
            if len(labels):
                if dense_labels:
                    # thin_labels places these itself, so let clabel only set the labels' style.
                    obj.labels = lambda inline, inline_spacing: None
                ax.clabel(obj, levels=labels, fmt="%.0f", fontsize=fs(text_size), inline=False, inline_spacing=2,
                          colors=label_color,manual=False)
                if sparse_zero:
                    retained=[]
                    for point in manual or []:
                        candidates=[text for text in obj.labelTexts if text not in retained]
                        if candidates:
                            retained.append(min(candidates,key=lambda text:np.linalg.norm(
                                ax.transData.transform(text.get_position())-ax.transData.transform(point))))
                    for text in obj.labelTexts:
                        if text not in retained:
                            text.remove()
                    obj.labelTexts=retained
                else:
                    thin_labels(obj,label_spacing,LABEL_MIN_LENGTH[domain] if public else 0,dense=dense_labels)
            return obj

        def blocked(point,direction=(0.,0.)):
            """Whether a contour number at the screen point, written along direction, would touch a centre, an extreme
            value or a number already there."""
            size=marks["contour"]*figure.dpi/layout["dpi"]
            along=size*np.array((-1,-.5,0,.5,1))
            x,y=point[0]+along*direction[0],point[1]+along*direction[1]
            gap=.42*size
            return any(((left-gap<x)&(x<right+gap)&(bottom-gap<y)&(y<top+gap)).any() for left,bottom,right,top in taken)

        def flush_labels():
            """KMA's order: centres first, then the extreme values that do not cover them, then the contour numbers
            in the room that is left."""
            renderer=figure.canvas.get_renderer()
            def box(text):
                return text.get_window_extent(renderer).extents
            def overlap(a,b):
                return max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
            taken[:]=[box(text) for text in ax.texts if str(text.get_gid()).startswith("center-")]
            highest=max((value for *_,value in extremes),default=None)
            for note,pins,value in sorted(extremes,key=lambda item:-abs(item[2])):
                own=box(note)
                if value!=highest and any(overlap(own,other)>.12*(own[2]-own[0])*(own[3]-own[1]) for other in taken):
                    for artist in (note,*pins):
                        artist.remove()
                else:
                    taken.append(own)
            extremes.clear()
            for obj,labels,label_color,label_spacing,dense in pending:
                if dense:
                    obj.labels = lambda inline, inline_spacing: None
                ax.clabel(obj,levels=labels,fmt="%.0f",fontsize=marks["contour"]*pixel,inline=False,inline_spacing=2,
                          colors=label_color,manual=False)
                thin_labels(obj,label_spacing,LABEL_MIN_LENGTH[domain],dense=dense)
                taken.extend(box(text) for text in obj.labelTexts)
            pending.clear()

        def dense_label_points(obj,min_length):
            """Label points along each labelled line: one per CONTOUR_LABEL_SPACING canvas pixels, at
            most CONTOUR_LABELS_MAX per line, CONTOUR_LABEL_GAP apart on a line and a third of that
            from other lines' labels. Longer lines are labelled first; a line shorter than
            min_length gets none."""
            scale=figure.dpi/layout["dpi"]
            box=ax.get_window_extent()
            margin=12*scale
            lines=[]
            allsegs,levels=obj.allsegs,list(obj.levels)  # allsegs is rebuilt on every access
            for level in sorted(set(obj.labelLevelList)):
                for segment in allsegs[levels.index(level)]:
                    if len(segment)<2:
                        continue
                    screen=ax.transData.transform(segment)
                    if look and not roomy(screen,scale):
                        continue
                    arc=np.r_[0,np.cumsum(np.hypot(*np.diff(screen,axis=0).T))]
                    lines.append((arc[-1]/scale,segment,screen,arc))
            lines.sort(key=lambda item:-item[0])
            chosen=[];chosen_screen=[]
            for length,segment,screen,arc in lines:
                if length<min_length:
                    continue
                count=max(1,min(CONTOUR_LABELS_MAX,int(length//CONTOUR_LABEL_SPACING)))
                own=[]
                for k in range(count):
                    # A number whose place is taken moves up to 75 px along its line, or is left out.
                    for shift in (0,25,-25,50,-50,75,-75) if look else (0,):
                        at=int(np.argmin(np.abs(arc-arc[-1]*(k+.5)/count-shift*scale)))
                        point=screen[at]
                        if not look:
                            break
                        way=screen[min(at+3,len(screen)-1)]-screen[max(at-3,0)]
                        if not blocked(point,way/(np.hypot(*way)+1e-9)):
                            break
                    else:
                        continue
                    if not (box.x0+margin<point[0]<box.x1-margin and box.y0+margin<point[1]<box.y1-margin):
                        continue
                    if any(np.hypot(*(point-other))<CONTOUR_LABEL_GAP*scale for other in own):
                        continue
                    if any(np.hypot(*(point-other))<CONTOUR_LABEL_GAP*scale/3 for other in chosen_screen):
                        continue
                    own.append(point);chosen_screen.append(point);chosen.append(segment[at])
            return chosen

        def thin_labels(obj,spacing,min_length,dense=False):
            """Keep labels on long enough lines and apart from each other, then cut the line only
            under the labels that stay: labels are first placed without cutting, chosen, and re-added.
            dense: labels at dense_label_points instead of matplotlib's one per line."""
            if dense:
                # clabel's own rule: no labels at all if no line is long enough to hold one.
                to_screen=obj.get_transform()
                if not any(obj.print_label(to_screen.transform(line.vertices),width)
                           for index,width in ((index,obj._get_nth_label_width(nth)) for nth,index in enumerate(obj.labelIndiceList))
                           for line in obj._paths[index]._iter_connected_components()):
                    return
            elif not obj.labelTexts:
                return
            points=(dense_label_points(obj,min_length) if dense else
                    [np.asarray(text.get_position()) for text in obj.labelTexts])
            while obj.labelTexts:
                obj.pop_label()
            obj.labelXYs=[]
            segments=[ax.transData.transform(segment) for segments in obj.allsegs for segment in segments if len(segment)>1]
            lengths=np.array([np.sum(np.hypot(*np.diff(segment,axis=0).T)) for segment in segments])
            if look:
                scale=figure.dpi/layout["dpi"]
                lengths=np.where([roomy(segment,scale) for segment in segments],lengths,-1.)
            owner=np.concatenate([np.full(len(segment),number) for number,segment in enumerate(segments)])
            tree=cKDTree(np.concatenate(segments))
            kept=[]
            nearest,label_widths=NearestContour(obj,obj.labelIndiceList),{}
            for point in points:
                screen=ax.transData.transform(point)
                if lengths[owner[tree.query(screen)[1]]]<min_length:
                    continue
                if spacing and any(np.hypot(*(screen-other))<spacing for other in kept):
                    continue
                if look and not dense and blocked(screen):
                    continue
                kept.append(screen)
                # ContourSet.add_label_near (matplotlib 3.10) looks the level up by contour index
                # instead of label index, so do its three steps here.
                index,vertex,projected_point=nearest.find(screen)
                nth=obj.labelIndiceList.index(index)
                if nth not in label_widths:
                    label_widths[nth]=obj._get_nth_label_width(nth)
                rotation,path=obj._split_path_and_get_label_rotation(obj._paths[index],vertex,projected_point,
                                                                     label_widths[nth],2)
                obj.add_label(*projected_point,rotation,obj.labelLevelList[nth],obj.labelCValueList[nth])
                obj._paths[index]=path

        def height_contour(value, level, color=None, major_every=None):
            steps = contour_steps(domain, level,profile,kma=kma_drawing,refine=kma_refine,look=look)
            if major_every is not None:
                steps.update(height_major=steps["height"]*major_every,
                             height_anchor={850:1500,925:810}[level])
            levels = np.arange(0, 15001 if level in (200, 300, 500) else 4501, steps["height"])
            major = (levels-steps["height_anchor"]) % steps["height_major"] == 0
            labelled = (levels-steps["height_anchor"]) % steps["height_label"] == 0
            obj = contour(value, levels, color or steps["height_color"], np.where(major, LINE_THICK, line_thin), label_levels=levels[labelled],valid_mask=field_masks.get(level),quality_kind=level,dense_labels=style3 and layout is not None)
            obj.set_gid("height-contours")

        def temperature_contour(value, level, major_every=None):
            steps = contour_steps(domain, level,profile,kma=kma_drawing,refine=kma_refine,look=look)
            levels = np.arange(-99 if level < 700 else -60, 51, steps["temperature"])
            major = steps["temperature"]*major_every if major_every is not None else steps["temperature_major"]
            widths = np.where((levels-steps.get("temperature_anchor",0)) % major == 0, LINE_THICK, line_thin) if major else line_thin
            labels = levels[levels%steps["temperature_label"]==0] if product=="gph500" and "temperature_label" in steps else None
            if kma_drawing and korea and steps["temperature"] == 1:
                labels = None if look and level == 500 else levels[levels % 2 == 0]  # KIM Korea charts: 1 C isotherms, numbers every 2 C
            # KMA style: isotherms sit under the height contours.
            obj = contour(value, levels, KMA_RED, widths, 7 if level >= 700 else 7.7,
                          label_levels=labels,valid_mask=field_masks.get(level),zorder=4.8 if kma_drawing else 5,
                          dense_labels=style3 and layout is not None)
            obj.set_gid("temperature-contours")

        def filled(value, levels, colors, over,valid_mask=None,grid=None,colorbar_levels=None,colorbar_extendfrac=0,tick_format="%g"):
            cmap = ListedColormap(colors)
            cmap.set_over(over)
            # Contour in projected coordinates so distant polygons cannot wrap across the map.
            allowed=visible if grid is None else grid["visible"]
            values = value if valid_mask is None and grid is None and colorbar_levels is None else np.ma.masked_where(~(allowed if valid_mask is None else allowed&valid_mask),value)
            fill = ax.contourf(*on_map(base_grid if grid is None else grid, values), levels=levels, cmap=cmap,
                               norm=BoundaryNorm(levels, cmap.N), extend="max", transform=projection, zorder=1,corner_mask=True)
            fill.set_gid("shaded-field")
            legend=fill if colorbar_levels is None else ScalarMappable(norm=BoundaryNorm(colorbar_levels,cmap.N),cmap=cmap)
            bar = figure.colorbar(legend, cax=cax, ticks=levels if colorbar_levels is None else colorbar_levels,
                                 format=tick_format, extend="max",extendrect=True, extendfrac=colorbar_extendfrac)
            if layout:
                # KMA: bold serif numbers 10 px tall, 3 px right of the bar; on the Korea canvas 1 px, so
                # three-digit numbers end 1-2 px inside the image edge as on KMA's chart instead of being cut.
                type_style=KIM_TYPE["panel" if panel else domain]
                bar.ax.tick_params(length=0, pad=BAR_LABEL_PAD["panel" if panel else domain]*72/layout["dpi"])
                for tick in bar.ax.get_yticklabels():
                    tick.set_fontproperties(FontProperties(family=KMA_SERIF, weight="bold",
                                                           size=type_style["bar"]*72/layout["dpi"]))
            else:
                bar.ax.tick_params(labelsize=fs(7), length=0, pad=3)
            bar.outline.set_linewidth(pixel if look else .4)
            if look:
                bar.outline.set_edgecolor(KIM_LOOK_FRAME)
                ticks=levels if colorbar_levels is None else colorbar_levels
                bar.ax.hlines(list(ticks)[1:] if colorbar_extendfrac else list(ticks)[1:-1],0,1,transform=bar.ax.get_yaxis_transform(),
                              colors=KIM_LOOK_DIVIDER,linewidth=pixel,zorder=20)
            return fill

        def barbs(level, minimum):
            factor = units("m/s").to("knots").m
            u_all, v_all = arrays[f"wind_u_{level}"], arrays[f"wind_v_{level}"]
            allowed = visible & field_masks[level] if level in field_masks else visible
            if physical_barb_spacing:
                # Like KMA, barbs sit in straight image rows and columns: a lattice in map (projection)
                # coordinates, spaced by BARB_SPACING degrees measured at the map's centre latitude.
                # The wind is interpolated there, so spacing is the same on every model grid.
                latitude, longitude = np.asarray(arrays["latitude"]), np.asarray(arrays["longitude"])
                row_degrees, column_degrees = barb_spacing(domain, cycle)
                metres = np.pi*spec.get("radius", 6371229)/180
                row_step = row_degrees*metres
                column_step = column_degrees*metres*np.cos(np.deg2rad(spec["center"][1]))
                xs = np.arange(np.ceil(spec["xlim"][0]/column_step)*column_step, spec["xlim"][1], column_step)
                ys = np.arange(np.ceil(spec["ylim"][0]/row_step)*row_step, spec["ylim"][1], row_step)
                gx, gy = np.meshgrid(xs, ys)
                geographic = plate.transform_points(projection, gx.ravel(), gy.ravel())
                bx, by = geographic[:, 0], geographic[:, 1]
                if longitude.max() > 180:
                    bx = np.where(bx < longitude.min(), bx+360, bx)
                points = np.column_stack((by, bx))
                grid = (latitude, longitude)
                u = RegularGridInterpolator(grid, u_all, bounds_error=False, fill_value=np.nan)(points)*factor
                v = RegularGridInterpolator(grid, v_all, bounds_error=False, fill_value=np.nan)(points)*factor
                rows = np.abs(latitude[:, None]-by[None, :]).argmin(axis=0)
                columns = np.abs(longitude[:, None]-bx[None, :]).argmin(axis=0)
                inside = allowed[rows, columns]
            else:
                row_stride, column_stride = barb_stride(domain)
                cut = (slice(None, None, row_stride), slice(None, None, column_stride))
                u, v = u_all[cut]*factor, v_all[cut]*factor
                inside, bx, by = allowed[cut], xx[cut], yy[cut]
            chosen = inside & (np.hypot(u, v) >= minimum) & np.isfinite(u) & np.isfinite(v)
            artist = ax.barbs(bx[chosen], by[chosen], u[chosen], v[chosen],
                             transform=plate, length=BARB_LENGTH[domain], linewidth=BARB_WIDTH, color=KMA_BLACK, zorder=6,
                             sizes=BARB_SIZES)
            artist.set_gid("wind-barbs")

        def hatch(value,low,high,color,*,clip_to=None,gid="hatched-field",pattern="|||",valid_mask=None):
            allowed=visible if valid_mask is None else visible&valid_mask
            # KMA's hatching is a thin 1 px line; matplotlib's default 1 pt hatch drew it twice as dark.
            weight=KIM_LOOK_HATCH_WIDTH/STRANDS if look else HATCH_WIDTH
            with matplotlib.rc_context({"hatch.linewidth":weight if layout else 1.}):
                artist=ax.contourf(*on_map(base_grid,np.ma.masked_where(~allowed,value)),
                                   levels=[low,high],colors="none",hatches=[pattern],transform=projection,zorder=3,
                                   corner_mask=True)
            if layout and hasattr(artist,"set_hatch_linewidth"):
                artist.set_hatch_linewidth(weight)
            artist.set_edgecolor(color)
            artist.set_linewidth(.2)
            artist.set_gid(gid)
            if clip_to is not None:
                path=clip_to if isinstance(clip_to,MplPath) else MplPath.make_compound_path(*clip_to.get_paths())
                artist.set_clip_path(path,ax.transData)
                artist.set_clip_box(ax.bbox)
            return artist

        def streamlines(level):
            # Integrate on an even projected display grid; shading stays on the native source grid.
            x=np.linspace(*spec["xlim"],145 if korea else 200)
            y=np.linspace(*spec["ylim"],160 if korea else 140)
            gx,gy=np.meshgrid(x,y)
            geographic=plate.transform_points(projection,gx,gy)
            points=np.stack((geographic[:,:,1],geographic[:,:,0]%360),axis=-1)
            u=RegularGridInterpolator((arrays["latitude"],arrays["longitude"]),arrays[f"wind_u_{level}"],bounds_error=False,fill_value=np.nan)(points)
            v=RegularGridInterpolator((arrays["latitude"],arrays["longitude"]),arrays[f"wind_v_{level}"],bounds_error=False,fill_value=np.nan)(points)
            ru,rv=projection.transform_vectors(plate,geographic[:,:,0],geographic[:,:,1],u,v)
            # The Asia map packs a larger area into a similar frame; KMA draws more lines there.
            lattice=((KIM_LOOK_ARROW_LATTICE if look and korea else STREAM_ARROW_LATTICE)*figure.dpi/layout["dpi"]
                     if kma_refine and layout else None)
            density=KIM_LOOK_STREAM_DENSITY if look and korea else STREAM_DENSITY_KOREA_DENSE if korea and style3 else STREAM_DENSITY["hkor" if korea else "asia"]
            if FAST_STREAMLINES:
                # Same trajectories as cartopy's GeoAxes.streamplot: regrid to the density grid over
                # the map extent exactly as cartopy does, then integrate every seed at once.
                gx,gy,gu,gv=regrid_vectors(x,y,ru,rv,[int(30*density)*STREAM_REGRID_FACTOR]*2,ax.get_extent(projection))
                paths=fast_streamlines(gx,gy,np.ma.filled(np.ma.masked_invalid(gu),np.nan),
                                       np.ma.filled(np.ma.masked_invalid(gv),np.nan),
                                       density=density,minlength=.08,maxlength=8,step_scale=STREAM_STEP_SCALE,
                                       loop_gap=STREAM_LOOP_GAP if cycle>=STREAM_LOOP_CUTOVER else None)
                lines=LineCollection(paths,colors=STREAM_COLOR,linewidths=STREAM_LINE_WIDTH,zorder=6,transform=ax.transData,
                                    joinstyle="round",capstyle="round")
                ax.add_collection(lines,autolim=False)
                lines.set_gid("streamlines")
                stream_direction_arrows(ax,paths,lattice=lattice)
                return
            existing={id(patch) for patch in ax.patches}
            stream=ax.streamplot(x,y,ru,rv,density=density,color=STREAM_COLOR,linewidth=STREAM_LINE_WIDTH,arrowsize=.65,zorder=6,
                                 broken_streamlines=False,minlength=.08,maxlength=8)
            stream.lines.set_gid("streamlines")
            for patch in list(ax.patches):
                if id(patch) not in existing:
                    patch.remove()
            stream_direction_arrows(ax,stream.lines.get_segments(),lattice=lattice)

        def annotation_point(row, col,grid=None,edge=False):
            selected=base_grid if grid is None else grid
            lon, lat = selected["xx"][row, col], selected["yy"][row, col]
            px, py = selected["projected"][row, col, :2]
            nx = (px-spec["xlim"][0]) / np.ptp(spec["xlim"])
            ny = (py-spec["ylim"][0]) / np.ptp(spec["ylim"])
            # KMA keeps a centre at (or just past) the frame and lets the frame cut its mark or value.
            if not ((-FRAME_SPILL <= nx <= 1+FRAME_SPILL and -FRAME_SPILL <= ny <= 1+FRAME_SPILL) if edge else (.025 < nx < .975 and .045 < ny < .955)):
                return None
            sx, sy = ax.transData.transform((px, py))
            return lon, lat, px, py, sx, sy

        # KMA's KIM look: marks and numbers in its sizes. The contour numbers wait in pending and the extreme values
        # in extremes until flush_labels finds them room; taken holds the boxes of the text already placed.
        marks=KIM_LOOK_MARKS["panel" if panel else domain]
        pending,extremes,taken=[],[],[]
        def pin(lon, lat, color, zorder=9):
            if look:
                return [ax.add_artist(Line2D([lon], [lat], color=color, marker="o", markersize=size*pixel, markerfacecolor=face,
                                             markeredgewidth=edge*pixel, transform=plate._as_mpl_transform(ax), zorder=zorder))
                        for size, face, edge in ((marks["ring"], "none", .5), (marks["dot"], color, 0))]
            # add_artist, not plot: the map's limits are fixed, so no mark needs measuring for autoscaling.
            for style in ({"marker":"o","markersize":CENTER_MARKER_SIZE,"markerfacecolor":"none"},
                          {"marker":"x","markersize":CENTER_MARKER_SIZE*.7}):
                ax.add_artist(Line2D([lon], [lat], color=color, markeredgewidth=CENTER_MARKER_WIDTH,
                                     transform=plate._as_mpl_transform(ax), zorder=zorder, **style))

        def kma_centers(value, modes, kind, valid_mask=None, *, strict=False, level=None):
            rule = kma_center_rule(domain, "temperature_strict" if strict and kind == "temperature" else kind)
            radii = (rule["radius"], rule["radius"]*2) if domain == "asia" and kind in ("pressure", "height") else (rule["radius"],)
            quality_kind = "pressure" if kind == "pressure" else (level or int(product[-3:])) if kind == "height" and not product.startswith("thk") else None
            # The fields stay alive for this call, so their ids name them in the smoothing cache.
            smoothed = {}
            published_hpa = (arrays["pressure_msl_published"]/100 if kind == "pressure"
                             and "pressure_msl_published" in arrays else None)

            def usable(high, prominence):
                found = {}
                for radius in radii:
                    for item in extrema_candidates(value, arrays["latitude"], arrays["longitude"], radius,
                                                   prominence, high, valid_mask, smooth_km=rule["smooth_km"],
                                                   cache=smoothed):
                        if (item[1], item[2]) not in found or item[0] > found[(item[1], item[2])][0]:
                            found[(item[1], item[2])] = item
                if kind == "pressure" and "pressure_msl_published" in arrays and "terrain_height" in arrays:
                    # Terrain smoothing of nearby mountains can hide a genuine lowland centre (e.g. a
                    # Caspian low beside the Caucasus). Below the smoothing threshold the published and
                    # drawn values are identical, so lowland centres found there are added too.
                    from .quality import TERRAIN_SMOOTH_LOW
                    published = published_hpa
                    for radius in radii:
                        for item in extrema_candidates(published, arrays["latitude"], arrays["longitude"], radius,
                                                       prominence, high, valid_mask, smooth_km=rule["smooth_km"],
                                                       cache=smoothed):
                            if arrays["terrain_height"][item[1], item[2]] < TERRAIN_SMOOTH_LOW and (
                                    (item[1], item[2]) not in found or item[0] > found[(item[1], item[2])][0]):
                                found[(item[1], item[2])] = item
                result = []
                for item in found.values():
                    point = annotation_point(item[1], item[2], edge=True)
                    if point is None:
                        continue
                    if (contour_filter is not None and quality_kind is not None
                            and contour_filter(np.array([[point[0], point[1]]]), item[3], quality_kind)):
                        continue
                    result.append(item)
                return result

            shown = []
            window = window_rule(domain, kind, cycle, profile, model_id)
            while window:
                for mark, high, color in modes:
                    for row, col, actual in window_extrema(value, arrays["latitude"], arrays["longitude"], projection, domain,
                                                           window, high, valid_mask):
                        point = annotation_point(row, col, edge=True)
                        if point is None or (contour_filter is not None and quality_kind is not None and
                                             contour_filter(np.array([[point[0], point[1]]]), actual, quality_kind)):
                            continue
                        shown.append((mark, color, (0., row, col, actual)))
                # A crowded map is searched again with a wider window; one as wide as the map leaves a high and a low.
                if len(shown) <= window.get("limit", len(shown)) or window["cells"] >= max(MAP_GRIDS[domain][3:]):
                    break
                window, shown = {**window, "cells": window["cells"]+1}, []
            for mark, high, color in () if window else modes:
                found = usable(high, rule["prominence"])
                kept = spaced_centers(found, arrays["latitude"], arrays["longitude"], rule["spacing_km"], rule["limit"])
                if kind == "pressure" and not high:
                    # A deep, sharply defined low keeps its own label even beside a deeper one
                    # (e.g. a Sakhalin low next to a Kuril low); weaker lows still obey the spacing.
                    for item in sorted(found, reverse=True):
                        if item[0] >= rule["strong_low"] and item not in kept and all(
                                great_circle_km(arrays["latitude"][item[1]], arrays["longitude"][item[2]],
                                                arrays["latitude"][other[1]], arrays["longitude"][other[2]])
                                >= rule["strong_low_spacing_km"] for other in kept):
                            kept.append(item)
                shown += [(mark, color, item) for item in kept]
            # A region with no centre at all may show up to two weaker ones (half the prominence),
            # but only far from every centre already drawn, of either kind.
            extras = [] if window else sorted(((item, mark, color) for mark, high, color in modes
                             for item in usable(high, rule["prominence"] * rule["sparse_relief"])),
                            key=lambda entry: entry[0][0], reverse=True)
            added = 0
            for item, mark, color in extras:
                if added >= rule["sparse_limit"]:
                    break
                if any((other[1], other[2]) == (item[1], item[2]) for _, _, other in shown):
                    continue
                if all(great_circle_km(arrays["latitude"][item[1]], arrays["longitude"][item[2]],
                                       arrays["latitude"][other[1]], arrays["longitude"][other[2]]) >= rule["sparse_km"]
                       for _, _, other in shown):
                    shown.append((mark, color, item))
                    added += 1
            for mark, color, (_, row, col, actual) in shown:
                lon, lat, px, py, _, _ = annotation_point(row, col, edge=True)
                pin(lon, lat, color)
                if look:
                    for text, offset, size, family in ((mark, marks["mark_up"], marks["mark"], KMA_SERIF),
                                                       (f"{actual:.0f}", -marks["value_down"], marks["value"], KIM_LOOK_SANS)):
                        ax.annotate(text, (px, py), xytext=(0, offset*pixel), textcoords="offset points", color=color, family=family,
                                    fontsize=size*pixel, ha="center", va="baseline", zorder=9, annotation_clip=False, clip_on=True,
                                    gid=f"center-{kind}-{mark}").set_clip_box(ax.bbox)
                    continue
                stroke = [effects.withStroke(linewidth=1.2, foreground=(1, 1, 1, .7))]
                for text, offset, size, va in ((mark, 5, 10.5, "bottom"), (f"{actual:.0f}", -5, 8.7, "top")):
                    # The map outline cuts a label that spills past the frame, as on KMA charts.
                    ax.annotate(text, (px, py), xytext=(0, offset), textcoords="offset points", color=color,
                                fontsize=fs(size), ha="center", va=va, zorder=9, annotation_clip=False,
                                path_effects=stroke, clip_on=True, gid=f"center-{kind}-{mark}").set_clip_path(ax.patch)

        def centers(value, modes, kind,valid_mask=None,*,strict=False,level=None):
            if public and kma_style(cycle):
                return kma_centers(value, modes, kind, valid_mask, strict=strict, level=level)
            merged=None
            def candidates_for(high):
                if strict:
                    radius,prominence=180 if korea else 500,1 if korea else 1.5
                    if public and model_id in {"gfs","icon"}:
                        selected_prominence,selected_radius=center_parameters(domain,kind,model_id)
                        radius,prominence=max(radius,selected_radius),max(prominence,selected_prominence)
                    return extrema_candidates(value,arrays["latitude"],arrays["longitude"],radius,
                                              prominence,high,valid_mask)
                if public and model_id=="aigfs" and kind=="temperature":
                    radius=220 if korea else 500
                    prominence=.45 if korea else .65
                    return extrema_candidates(value,arrays["latitude"],arrays["longitude"],radius,prominence,high,valid_mask)
                if public and model_id=="aigfs" and korea and kind in ("height","pressure"):
                    return extrema_candidates(value,arrays["latitude"],arrays["longitude"],180,8 if kind=="height" else .7,high,valid_mask)
                return center_candidates(value,arrays["latitude"],arrays["longitude"],domain,kind,high,valid_mask,
                                         model_id=model_id if public else None)
            if strict or public and (model_id in {"ukmo","gfs","icon"} or (kind=="temperature" and model_id=="aigfs")
                    or (model_id=="aigfs" and korea and kind in ("height","pressure"))):
                all_candidates=[]
                for mark,high,color in modes:
                    all_candidates.extend((*item,mark,color) for item in candidates_for(high)
                        if annotation_point(item[1],item[2]) is not None)
                # Large low-latitude smooth cores should not get repeated near-identical labels.
                limit=2 if kind=="temperature" else (16 if kind=="height" else 2)
                merged=merge_similar_centers(sorted(all_candidates,reverse=True),arrays["latitude"],arrays["longitude"],250 if korea else 1000,limit)
            for mark, high, color in modes:
                candidates=([item[:4] for item in merged if item[4]==mark] if merged is not None else
                            candidates_for(high))
                for _, row, col, actual in candidates:
                    point = annotation_point(row, col)
                    if point is None:
                        continue
                    lon, lat, px, py, _, _ = point
                    quality_kind="pressure" if kind=="pressure" else (level or int(product[-3:])) if kind=="height" and not product.startswith("thk") else None
                    if contour_filter is not None and quality_kind is not None and contour_filter(np.array([[lon,lat]]),actual,quality_kind):
                        continue
                    pin(lon, lat, color)
                    stroke = [effects.withStroke(linewidth=1.2, foreground=(1, 1, 1, .7))]
                    for text, offset, size, va in ((mark, 5, 10.5, "bottom"), (f"{actual:.0f}", -5, 8.7, "top")):
                        ax.annotate(text, (px, py), xytext=(0, offset), textcoords="offset points", color=color,
                                    fontsize=fs(size), ha="center", va=va, zorder=9, annotation_clip=True,
                                    path_effects=stroke, clip_on=True, gid=f"center-{kind}-{mark}")

        def numeric_extrema(value, kind, threshold=0,valid_mask=None,grid=None,color="black"):
            kma = public and kma_style(cycle)
            settings = kma_numeric_rule(domain, kind, look) if kma else numeric_extrema_parameters(domain, kind, model_id if public else None)
            selected=base_grid if grid is None else grid
            modes = (True,) if kind in ("precipitation", "precipitable_water") else (True, False)
            window = window_rule(domain, kind, cycle, profile, model_id)
            if window:
                settings = {"minimum": 0, "spacing_px": 0}
            candidates = [(abs(item[2]), *item, high) for high in modes for item in
                          window_extrema(value, selected["latitude"], selected["longitude"], projection, domain, window,
                                         high, valid_mask)] if window else [(*item, high) for high in modes for item in
                          extrema_candidates(value, selected["latitude"], selected["longitude"],
                                             settings["radius"], settings["prominence"], high,valid_mask,
                                             smooth_km=settings.get("smooth_km") if kma else None)]
            floor = max(threshold, settings["minimum"])
            nearby = None
            if kind == "precipitation" and settings.get("relative_minimum"):
                # Trace amounts at the rim of a heavy area are not shown. The floor is relative to the
                # heaviest amount within relative_radius_km, so a lone light maximum far from it stays.
                field = np.where(np.isfinite(value), np.asarray(value, dtype=float), 0)
                if settings.get("relative_radius_km"):
                    lat_step = float(np.median(np.abs(np.diff(selected["latitude"]))))
                    lon_step = float(np.median(np.abs(np.diff(selected["longitude"]))))
                    ry = max(1, int(settings["relative_radius_km"] / (111 * lat_step)))
                    rx = max(1, int(settings["relative_radius_km"] / (111 * .8 * lon_step)))
                    fy, fx = np.ogrid[-ry:ry+1, -rx:rx+1]
                    disc_rows, disc_columns = np.nonzero((fy/ry)**2 + (fx/rx)**2 <= 1)
                    def nearby(row, col):
                        return field[np.clip(row+disc_rows-ry, 0, field.shape[0]-1),
                                     np.clip(col+disc_columns-rx, 0, field.shape[1]-1)].max()
                else:
                    nx = (selected["projected"][:,:,0]-spec["xlim"][0]) / np.ptp(spec["xlim"])
                    ny = (selected["projected"][:,:,1]-spec["ylim"][0]) / np.ptp(spec["ylim"])
                    shown_values = field[(nx >= 0) & (nx <= 1) & (ny >= 0) & (ny <= 1)]
                    if shown_values.size:
                        floor = max(floor, settings["relative_minimum"] * float(np.max(shown_values)))
            eligible = []
            for _, row, col, actual, high in sorted(candidates, reverse=True):
                if kind == "precipitation" and actual < floor:
                    continue
                if kind == "precipitation" and nearby is not None and actual < settings["relative_minimum"] * nearby(row, col):
                    continue
                if kind in ("vorticity", "precipitable_water") and abs(actual) < settings["minimum"]:
                    continue
                # KMA-style maxima may sit on the frame, cut by it like KMA's own charts.
                point = annotation_point(row, col,grid,edge=kma)
                if point is not None:
                    eligible.append((actual, point, high))
            if kind == "precipitation" and settings.get("limit"):
                # The heaviest amounts claim their place first, so the map maximum is always labelled.
                eligible.sort(key=lambda item: -item[0])

            def spaced(spacing):
                chosen = []
                for actual, point, high in eligible:
                    if all(np.hypot(point[4]-other[4], point[5]-other[5]) >= spacing for _, other, _ in chosen):
                        chosen.append((actual, point, high))
                return chosen

            spacing = settings.get("spacing_px", 48 if korea else 70) if kma else (48 if korea else 70)
            chosen = spaced(spacing)
            # Long accumulations break into many small maxima: widen the spacing evenly over the map
            # rather than dropping whole regions, until the count fits.
            while settings.get("limit") and len(chosen) > settings["limit"]:
                spacing *= 1.1
                chosen = spaced(spacing)
            for actual, (lon, lat, px, py, sx, sy), high in chosen:
                text = str(int(np.rint(actual)))
                # color may be one colour, or a (maximum, minimum) pair.
                shade = color if isinstance(color, str) else color[0 if high else 1]
                pins=pin(lon, lat, shade, 8)
                if look:
                    note=ax.annotate(text, (px, py), xytext=(0, -marks["number_down"]*pixel), textcoords="offset points", color=shade,
                                     family=KIM_LOOK_SANS, fontsize=marks["number"]*pixel, ha="center", va="baseline", zorder=8,
                                     annotation_clip=False, clip_on=True, gid=f"{kind}-extreme")
                    note.set_clip_box(ax.bbox)
                    extremes.append((note, pins, actual))
                    continue
                ax.annotate(text, (px, py), xytext=(0, -4), textcoords="offset points", color=shade,
                            fontsize=fs(7), ha="center", va="top", zorder=8, annotation_clip=not kma, clip_on=True,
                            path_effects=[effects.withStroke(linewidth=1, foreground=(1, 1, 1, .7))],
                            gid=f"{kind}-extreme").set_clip_path(ax.patch)

        def pressure_centers():
            centers(arrays["pressure_msl"]/100,(("H",True,"blue"),("L",False,"red")),
                    "pressure",field_masks.get("pressure_msl"))

        footer = ""
        snow_products={"acptot_snow","acptot_snowdepth","acrain_snow","acrain_snowdepth"}
        if product in {"surfce","acrain","acptot",*snow_products}:
            precip_valid=None
            if product in snow_products:
                key=("total_" if product.startswith("acrain") else "")+("snowfall_depth_diagnostic" if product.endswith("snowdepth") else "snowfall_water_equivalent")
                precip=arrays[key]
                precip_valid=field_masks.get(key)
            else:
                precip = accumulation if product == "acrain" else (None if pressure_only else arrays[precipitation_field])
                precip_valid=field_masks.get("total_precipitation" if product=="acrain" else precipitation_field)
            if precip is None and not pressure_only:
                raise ValueError("Missing accumulated precipitation")
            levels = RAIN_LEVELS if product == "surfce" else [.25, 1, 5, 10, 20, 30, 50, 75, 100, 150, 200, 250, 300, 400, 500, 750, 1000]
            threshold = (SNOW_THRESHOLD if product in snow_products else precipitation_threshold(cycle)) if public else (.25 if int(cycle[4:6]) in (10,11,12,1,2,3,4) else .5)
            levels = [threshold, *levels[1:]]
            if not pressure_only:
                if public:
                    snow_panel=product in snow_products
                    legend_levels=PUBLIC_SNOW_LEVELS if snow_panel else tuple(range(0,201,10)) if product=="acrain" else PUBLIC_RAIN_LEVELS
                    rain_levels=(threshold,*legend_levels[1:])
                    palette=PUBLIC_SNOW_COLORS if snow_panel else PUBLIC_RAIN_COLORS
                    # contourf closes its top interval on the right; 100 belongs to the green overflow here.
                    shade=(snow_display_values(precip) if snow_panel else
                           strict_display_values(precip,threshold) if shared_rain_boundary else precip)
                    shade=np.where(shade==100,np.nextafter(100.,np.inf),shade) if snow_panel else shade
                    rain_fill=filled(shade,rain_levels,palette,PUBLIC_SNOW_OVER if snow_panel else palette[-1],
                                     grid=rain_grid,valid_mask=precip_valid,colorbar_levels=legend_levels,colorbar_extendfrac=.045 if snow_panel else 0)
                    selected=base_grid if rain_grid is None else rain_grid
                    rain_values=np.ma.masked_where(~(selected["visible"] if precip_valid is None else selected["visible"]&precip_valid),precip)
                    edge=ax.contour(*on_map(selected,rain_values),
                                    levels=precipitation_edge_levels(float(np.max(precip)),threshold),colors="#282828",
                                    linewidths=.35,transform=projection,zorder=3,corner_mask=True)
                    edge.set_gid("precipitation-edge")
                    if snow_panel and shared_rain_boundary:
                        clip_snow_to_rain(rain_fill)
                        clip_snow_to_rain(edge)
                        outline_rain_cut(rain_fill)
                else:
                    filled(np.maximum(precip, 0), levels, RAIN_COLORS, "#c00000",grid=rain_grid)
            else:
                cax.set_axis_off()
            numeric_valid=precip_valid
            if shared_rain_boundary and product in snow_products:
                rain_valid=precipitation_region().contains_points(projected[:,:,:2].reshape(-1,2)).reshape(visible.shape)
                numeric_valid=rain_valid if numeric_valid is None else numeric_valid&rain_valid
            if product in {"surfce","acptot","acptot_snowdepth"} or (public and product in {"acrain","acrain_snow","acrain_snowdepth"}):
                steps = surface_steps(domain,profile)
                levels = np.arange(880, 1083, steps["minor"])
                with coarse_fields():
                    pressure = arrays["pressure_msl"] / 100
                    obj = contour(pressure, levels, KMA_BLACK, width=np.where((levels-steps.get("anchor",0)) % steps["major"] == 0, LINE_THICK, line_thin if korea else ISOBAR_THIN_ASIA*thin_scale),
                                  label_levels=levels[levels % steps["label"] == 0],valid_mask=field_masks.get("pressure_msl"),quality_kind="pressure",
                                  dense_labels=style3 and layout is not None)
                obj.set_gid("pressure-contours")
                if not pressure_only:
                    numeric_extrema(np.maximum(precip, 0), "precipitation", threshold,grid=rain_grid,valid_mask=numeric_valid)
                with coarse_fields():
                    pressure_centers()
                title = "MSLP(hPa)" if pressure_only else f"MSLP(hPa) and Accum. Precip(mm)[{hour-precipitation_hours:03}-{hour:03}]"
                if product=="acrain":
                    title=f"MSLP(hPa) and Total Accum. Precip(mm)[000-{hour:03}]"
                elif product=="acrain_snow":
                    title=f"MSLP(hPa) and Total Accum. Snow(kg/m2)[000-{hour:03}]"
                elif product=="acrain_snowdepth":
                    title=f"MSLP, Total Accum. Snow Amount(cm) by SR Ratio[000-{hour:03}]"
                elif product=="acptot_snowdepth":
                    title=f"MSLP, Accum.Snow Amount(cm) by SR Ratio and Precip.Area[{hour-precipitation_hours:03}-{hour:03}]"
                    rain=arrays["precipitation"]
                    cutoff=precipitation_threshold(cycle)
                    hatch(strict_display_values(rain,cutoff) if shared_rain_boundary else rain,cutoff,max(float(np.max(rain))+1,1),
                          WINTER_HATCH_COLOR,gid="rain-area-hatch")
                if public and not pressure_only and product=="acptot":
                    snow_key="snowfall_water_equivalent"
                    if snow_key in arrays:
                        snow=snow_display_values(arrays[snow_key])
                        hatch(snow,SNOW_THRESHOLD,max(float(np.max(snow))+1,1),KMA_SNOW_HATCH,
                              gid="snow-area-hatch",valid_mask=field_masks.get(snow_key),
                              clip_to=precipitation_region() if shared_rain_boundary else None)
                        if "pure_snow_share" in arrays:
                            # KMA's green lines (KIM, 2026122800 on): nearly pure snow within the magenta area. KMA draws the
                            # same snowfall with the mixed cells missing, so both hatches share one edge where the snow is pure.
                            pure=(arrays["pure_snow_share"]>=PURE_SNOW_SHARE)|(snow<SNOW_THRESHOLD)
                            snow_valid=field_masks.get(snow_key)
                            hatch(snow,SNOW_THRESHOLD,max(float(np.max(snow))+1,1),WINTER_HATCH_COLOR,gid="pure-snow-hatch",
                                  pattern="---",valid_mask=pure if snow_valid is None else pure&snow_valid,
                                  clip_to=precipitation_region() if shared_rain_boundary else None)
                elif not public and product=="acptot" and "snow_expected" in arrays:
                    hatch(arrays["snow_expected"],.5,1.5,KMA_SNOW_HATCH,gid="snow-area-hatch")
            elif product=="acptot_snow":
                numeric_extrema(np.maximum(precip, 0), "precipitation", threshold, grid=rain_grid,valid_mask=numeric_valid)
                heights=np.arange(0,4501,30)
                temperatures=np.arange(-60,4,3)
                with coarse_fields():
                    obj=contour(arrays["geopotential_925"]/9.80665,heights,KMA_BLACK,np.where((heights-810)%60==0,LINE_THICK,line_thin),quality_kind=925)
                    obj.set_gid("snow-height-contours")
                    obj=contour(arrays["temperature_925"]-273.15,temperatures,KMA_RED,np.where(temperatures%6==0,LINE_THICK,line_thin),dense_labels=style3 and layout is not None)
                    obj.set_gid("snow-temperature-contours")
                obj=contour(arrays["wet_bulb_2m"],[1.2],KMA_WET_BULB,WET_BULB_WIDTH[kma_refine],label_levels=[],valid_mask=field_masks.get("wet_bulb_2m"))
                obj.set_gid("wet-bulb-contour")
                with coarse_fields():
                    thickness=(arrays["geopotential_850"]-arrays["geopotential_1000"])/9.80665
                    hatch(thickness,1281,1297,WINTER_HATCH_COLOR,gid="thickness-hatch")
                    obj=contour(thickness,[1281,1297],WINTER_HATCH_COLOR,.4,smooth=False,text_size=7,label_levels=[])
                obj.set_gid("snow-thickness-boundaries")
                label_points=[]
                for level,segments in zip(obj.levels,obj.allsegs):
                    choices=[]
                    for segment in segments:
                        if look and not roomy(ax.transData.transform(segment),figure.dpi/layout["dpi"]):
                            continue
                        inside=segment[(segment[:,0]>spec["xlim"][0]+.06*np.ptp(spec["xlim"])) &
                                       (segment[:,0]<spec["xlim"][1]-.06*np.ptp(spec["xlim"])) &
                                       (segment[:,1]>spec["ylim"][0]+.06*np.ptp(spec["ylim"])) &
                                       (segment[:,1]<spec["ylim"][1]-.06*np.ptp(spec["ylim"]))]
                        if len(inside)>2:
                            choices.append(inside)
                    if not choices:
                        continue
                    if not (kma_refine and layout):
                        segment=max(choices,key=len)
                        label_points.append(segment[len(segment)//2])
                        continue
                    # One label per THICKNESS_LABEL_SPACING canvas pixels of line, at most
                    # THICKNESS_LABELS_MAX per line, so a long boundary carries several and a short one only one.
                    scale=figure.dpi/layout["dpi"]
                    measured=[]
                    for segment in choices:
                        screen=ax.transData.transform(segment)
                        arc=np.r_[0,np.cumsum(np.hypot(*np.diff(screen,axis=0).T))]/scale
                        measured.append((arc[-1],segment,arc))
                    measured.sort(key=lambda item:-item[0])
                    level_start=len(label_points)
                    for number,(length,segment,arc) in enumerate(measured):
                        count=min(THICKNESS_LABELS_MAX,int(length//THICKNESS_LABEL_SPACING))
                        if number==0:
                            count=max(count,1)
                        for k in range(count):
                            target=arc[-1]*(k+.5)/count
                            point=segment[int(np.argmin(np.abs(arc-target)))]
                            screen_point=ax.transData.transform(point)/scale
                            if all(np.hypot(*(screen_point-ax.transData.transform(other)/scale))>=
                                   (THICKNESS_LABEL_GAP if index>=level_start else THICKNESS_LABEL_GAP/3)
                                   for index,other in enumerate(label_points)):
                                label_points.append(point)
                if label_points:
                    texts=ax.clabel(obj,manual=label_points,fmt="%.0f",inline=True,inline_spacing=2,
                                    fontsize=fs(7),colors=WINTER_HATCH_COLOR)
                    for text in texts:
                        if layout:
                            # KMA writes these thickness labels in the serif of its header.
                            text.set_fontfamily(KMA_SERIF)
                        text.set_zorder(8)
                        # Over the pale hatch a white halo vanished; a dark green rim keeps the label readable.
                        halo=THICKNESS_LABEL_HALO if kma_refine else "white"
                        text.set_path_effects([effects.withStroke(linewidth=1. if kma_refine else 1.5,foreground=halo)])
                with coarse_fields():
                    barbs(925,5)
                    if style3:
                        # 925 hPa H/L and W/C found as on the ept925 Korea chart, in KMA's winter-panel colours.
                        colors925=WINTER_925_CENTER_COLORS
                        centers(arrays["geopotential_925"]/9.80665,(("H",True,colors925["H"]),("L",False,colors925["L"])),
                                "height",field_masks.get(925),level=925)
                        centers(arrays["temperature_925"]-273.15,(("W",True,colors925["W"]),("C",False,colors925["C"])),
                                "temperature",field_masks.get(925))
                title=f"925hPa CHT, 1000-850 Thick.(m), sfc_Tw(1.2C) and Accum.Snow(kg/m2)[{hour-precipitation_hours:03}-{hour:03}]"
            else:
                title = f"Total Accumulated Precip(mm)[000-{hour:03}]"
                if product=="acrain_snow":
                    title=f"Total {'Diagnostic ' if diagnostic_snowfall else ''}Snowfall WE(kg/m2)[000-{hour:03}]"
                elif product=="acrain_snowdepth":
                    title=f"Total Snowfall Depth by SLR(cm)[000-{hour:03}]"
            footer = "" if pressure_only and hour==0 else "Precipitation is not provided by this source" if pressure_only else f"Precip. > {threshold:g} mm"
            if product in snow_products:
                footer=f"Snow > {SNOW_THRESHOLD:g} {'cm' if product.endswith('snowdepth') else 'kg/m2'}"
        elif product.startswith("wnd"):
            level=int(product[-3:])
            speed=wind_speed(arrays, level)*units("m/s").to("knots").m
            levels,colors=stream_shading(level)
            filled(speed,levels,colors,colors[-1],visible)
            isotachs=stream_isotach_levels(domain,level)
            bold=stream_isotach_bold_levels(isotachs,level)
            obj=contour(speed,isotachs,KMA_RED,[LINE_THICK if value in bold else line_thin for value in isotachs],smooth=False)
            obj.set_gid("stream-isotach-contours")
            if look:
                if korea:
                    numeric_extrema(speed,"wind",color=WIND_EXTREMA_COLORS)
                flush_labels()
            # As on KMA's charts the streamlines (zorder 6) pass over the isotach labels, which
            # matplotlib would otherwise put two levels above their contours.
            for label in obj.labelTexts:
                label.set_zorder(5.5)
            streamlines(level)
            if korea and not look:
                # KMA: wind maxima in red, minima in blue.
                numeric_extrema(speed,"wind",color=WIND_EXTREMA_COLORS)
            title=f"{level}hPa Stream Line and Isotach(>{50 if level in (200,300) else 25}kt)"
        elif product.startswith("thk"):
            level=int(product[-3:])
            thickness=(arrays[f"geopotential_{level}"]-arrays["geopotential_1000"])/9.80665
            if level==500:
                if "vertical_velocity_700" in arrays:
                    omega=arrays["vertical_velocity_700"]*36
                    colors=tuple(matplotlib.colors.to_hex(color) for color in plt.get_cmap("YlOrRd_r")(np.linspace(0,1,15)))
                    display_omega=np.maximum(omega,-75)
                    filled(display_omega,np.arange(-75,1,5),colors,"white",visible)
                    contour(display_omega,np.arange(-75,1,5),"#666666",.25,6.5,smooth=False)
                else:
                    cax.set_axis_off()
                levels=np.arange(3000,6601,30 if korea else 60)
                obj=contour(thickness,levels,"blue",np.where((levels-5580)%((30 if korea else 60)*4)==0,.95,.4*thin_scale))
                obj.set_gid("thickness-contours")
                centers(thickness,(("H",True,center_colors["H"]),("L",False,center_colors["L"])),"height")
                barbs(700,5 if korea else 20)
                title=("1000-500hPa Thickness(m), 700hPa P-Velocity(hPa/hr) & Wind(>5kt)"
                       if "vertical_velocity_700" in arrays else "1000-500hPa Thickness(m), 700hPa Wind(>5kt)")
            elif level==700:
                theta=equivalent_potential_temperature(arrays,850)
                colors=KIM_LOOK_THETA_COLORS if look else THETA_COLORS[domain]
                filled(theta,THETA_LEVELS,colors,colors[-1])
                contour(theta,np.arange(240,421,3 if korea else 6),"#666666",.25,6.5,smooth=False)
                levels=np.arange(1800,4201,30 if korea else 60)
                obj=contour(thickness,levels,"black",np.where((levels-3000)%((30 if korea else 60)*4)==0,.95,.4*thin_scale))
                obj.set_gid("thickness-contours")
                hatch(thickness,2760,2820,"red")
                centers(thickness,(("H",True,center_colors["H"]),("L",False,center_colors["L"])),"height")
                centers(theta,(("W",True,"red"),("C",False,"blue")),"temperature",strict=True)
                barbs(850,5 if korea else 20)
                title="1000-700hPa Thickness(m), 850hPa Equiv.-P.Temp(K) & Wind(>5kt)"
            else:
                dew=mpcalc.dewpoint_from_specific_humidity(850*units.hPa,np.maximum(arrays["specific_humidity_850"],1e-9)*units("kg/kg")).to("K").m
                depression=arrays["temperature_850"]-dew
                filled(np.maximum(depression,0),[0,1,2,3,4],["#228b22","#66c266","#a6dba0","#d9f0d3"],"white")
                hatch(thickness,1281,1297,"blue")
                temperature=arrays["temperature_925"]-273.15
                levels=np.arange(-60,51,1 if korea else 3)
                obj=contour(temperature,levels,"red",np.where(levels%4==0,.85,.35))
                obj.set_gid("thickness-temperature-contours")
                centers(temperature,(("W",True,"red"),("C",False,"blue")),"temperature",strict=True)
                if "snowfall_water_equivalent" in arrays:
                    snow=snow_display_values(arrays["snowfall_water_equivalent"]) if public else arrays["snowfall_water_equivalent"]
                    hatch(snow,SNOW_THRESHOLD,max(float(np.max(snow))+1,1),KMA_SNOW_HATCH,gid="thickness-snow-hatch",pattern="---")
                    footer=f"Snow > {SNOW_THRESHOLD:g} kg/m2"
                else:
                    footer="Snow unavailable"
                barbs(925,5)
                title="925hPa Temp.(C), Wind(>5kt), 1000-850hPa Thick.(m) & 850hPa T-Td(C)"
        elif product in {"anlsfc","anltpw"}:
            # KMA's KIM surface moisture charts (measured on 2026121406 +48 h, both maps).
            def isobars():
                steps=MOISTURE_ISOBARS[domain]
                levels=np.arange(880,1085,steps["minor"])
                obj=contour(arrays["pressure_msl"]/100,levels,MOISTURE_ISOBAR_COLORS[product],
                            width=np.where((levels-1000)%steps["major"]==0,LINE_THICK,line_thin),
                            label_levels=levels[levels%steps["label"]==0],valid_mask=field_masks.get("pressure_msl"),
                            quality_kind="pressure",dense_labels=style3 and layout is not None)
                obj.set_gid("pressure-contours")
                colors=MOISTURE_CENTER_COLORS[product]
                centers(arrays["pressure_msl"]/100,(("H",True,colors["H"]),("L",False,colors["L"])),
                        "pressure",field_masks.get("pressure_msl"))
            if product=="anlsfc":
                temperature=np.asarray(arrays["temperature_2m"],dtype=float)
                dew=np.minimum(np.asarray(arrays["dewpoint_2m"],dtype=float),temperature)
                depression=np.maximum(temperature-dew,0)
                dew_lines=dew-273.15
                smoothing=DEWPOINT_SMOOTH_KM[domain]
                if smoothing:
                    def smoothed(value,km):
                        return smooth_valid(value,contour_sigma(arrays["latitude"],arrays["longitude"],km,spec["center"][1]))
                    depression=smoothed(depression,smoothing["shading"])
                    dew_lines=smoothed(dew_lines,smoothing["lines"])
                levels=DEPRESSION_LEVELS[domain]
                shade=filled(depression,levels,DEPRESSION_COLORS[domain],"white",
                             colorbar_levels=levels,tick_format="%.1f" if korea else "%g")
                shade.set_gid("dewpoint-depression-shading")
                edge=ax.contour(*on_map(base_grid,np.ma.masked_where(~visible,depression)),levels=[levels[-1]],
                                colors=DEPRESSION_EDGE["color"],linewidths=DEPRESSION_EDGE["width"],transform=projection,
                                zorder=3,corner_mask=True)
                edge.set_gid("dewpoint-depression-edge")
                lines=DEWPOINT_LINES[domain]
                levels=np.arange(-80,51,lines["minor"])
                obj=contour(dew_lines,levels,KMA_RED,np.where(levels%lines["major"]==0,LINE_THICK,line_thin),
                            smooth=not smoothing,label_levels=levels[levels%lines["label"]==0],label_color=KMA_RED)
                obj.set_gid("dewpoint-contours")
                with coarse_fields():
                    isobars()
                centers(dew-273.15,(("W",True,KMA_RED),("C",False,KMA_BLUE)),"temperature",strict=True)
                barbs("10m",5 if korea else 15)
                title=f"Surface T-Td(C), Td(C) and Wind(>{5 if korea else 15}kt)"
            else:
                water=np.asarray(arrays["precipitable_water"],dtype=float)
                # Shading and the 10 mm lines come from one smoothed field, so every line runs exactly
                # along a colour boundary (10, 30, 40 ... mm) as on KMA's charts.
                drawn=smooth_valid(water,sigma)
                shade=filled(drawn,PW_LEVELS_SHADED,PW_COLORS,PW_COLORS[-1],colorbar_levels=PW_LEVELS_SHADED)
                shade.set_gid("precipitable-water-shading")
                obj=contour(drawn,np.array(PW_LINE_LEVELS),KMA_RED,line_thin,smooth=False,label_color=KMA_RED)
                obj.set_gid("precipitable-water-contours")
                with coarse_fields():
                    isobars()
                numeric_extrema(water,"precipitable_water",color=PW_EXTREMA_COLOR)
                with coarse_fields():
                    barbs(500,5 if korea else 25)
                title=f"Precipitation Water(mm), MSLP and 500hPa Wind(>{5 if korea else 25}kt)"
        elif product in {"ttd700","anl850","anl925","anlsfc"}:
            level={"ttd700":700,"anl850":850,"anl925":925,"anlsfc":"sfc"}[product]
            if level=="sfc":
                temperature=arrays["temperature_2m"]
                dew=np.minimum(arrays["dewpoint_2m"],temperature)
            else:
                temperature=arrays[f"temperature_{level}"]
                dew=mpcalc.dewpoint_from_specific_humidity(level*units.hPa,
                    np.maximum(arrays[f"specific_humidity_{level}"],1e-9)*units("kg/kg")).to("K").m
                dew=np.minimum(dew,temperature)
            depression=np.maximum(temperature-dew,0)
            shade=filled(depression,[0,1,2,3,4],["#228b22","#66c266","#a6dba0","#d9f0d3"],"white")
            shade.set_gid("dewpoint-depression-shading")
            if level==700:
                temperature=arrays["temperature_500"]-273.15
                temperature_contour(temperature,500,major_every=4)
                centers(temperature,(("W",True,"red"),("C",False,"blue")),"temperature",strict=True)
                title="500hPa Temperature(C), 700hPa T-Td(C)"
            else:
                levels=np.arange(-80,51,5)
                obj=contour(dew-273.15,levels,"red",np.where(levels%20==0,.85,.35),
                            label_levels=None if korea else levels[levels%10==0])
                obj.set_gid("dewpoint-contours")
                if level=="sfc":
                    steps=surface_steps(domain,profile)
                    levels=np.arange(880,1085,1 if korea else 4)
                    obj=contour(arrays["pressure_msl"]/100,levels,"blue",
                                np.where((levels-1000)%((1 if korea else 4)*4)==0,.9,.42),
                                label_levels=levels[levels%steps["label"]==0],quality_kind="pressure")
                    obj.set_gid("pressure-contours")
                    pressure_centers()
                    minimum=5 if korea else 15
                    barbs("10m",minimum)
                    title=f"MSLP(hPa), T-Td(C), Td(C) and Wind(>{minimum}kt)"
                else:
                    height_contour(arrays[f"geopotential_{level}"]/9.80665,level,"blue",major_every=4)
                    minimum=5 if korea else 20
                    barbs(level,minimum)
                    centers(arrays[f"geopotential_{level}"]/9.80665,
                            (("H",True,center_colors["H"]),("L",False,center_colors["L"])),"height")
                    title=f"{level}hPa T-Td(C), Td(C) and Wind(>{minimum}kt)"
                centers(dew-273.15,(("W",True,"red"),("C",False,"blue")),"temperature",strict=True)
        elif product in {"gph500", "gph200", "gph300"}:
            level = 500 if product == "gph500" else (upper_level_override or (300 if product == "gph300" else upper_level(cycle)))
            height = arrays[f"geopotential_{level}"] / 9.80665
            temp = arrays[f"temperature_{level}"] - 273.15
            steps = contour_steps(domain, level,profile,kma=kma_drawing,refine=kma_refine,look=look)
            valid_mask=field_masks.get(level)
            if level == 500:
                vort_valid=binary_erosion(valid_mask) if valid_mask is not None else None
                vort_km = vorticity_smoothing_km(domain, model_id) if public and model_smoothing(cycle) else None
                vort_sigma = sigma if vort_km is None else contour_sigma(arrays["latitude"], arrays["longitude"], vort_km, spec["center"][1])
                vort = smooth_valid(relative_vorticity(arrays),vort_sigma,vort_valid)
                filled(vort, VORT_LEVELS, VORT_COLORS, VORT_OVER,vort_valid)
                # KMA draws only positive vorticity: thin black lines every 4, numbered every 8.
                vort_levels=np.arange(0,61,4)
                obj=contour(vort,vort_levels,VORT_LINE_COLOR,.3,7,smooth=False,label_color=VORT_LINE_COLOR,
                            label_levels=vort_levels[vort_levels%8==0],valid_mask=vort_valid,
                            label_spacing=VORT_LABEL_SPACING[domain])
                obj.set_gid("vorticity-contours")
                numeric_extrema(vort, "vorticity",valid_mask=vort_valid)
                title = "500hPa GPH(m), Temp(C), Relative Vorticity(E-5/s)"
            else:
                speed = wind_speed(arrays, level) * units("m/s").to("knots").m
                colors = list(ISOTACH_COLORS)
                if korea:
                    colors[0] = "#7ef3f3"
                filled(speed, ISOTACH_LEVELS, colors, colors[-1],visible if valid_mask is None else valid_mask)
                speed_contours=contour(speed, np.arange(50 if public else 25, 251, 25), KMA_BLACK, .3*thin_scale, 7,valid_mask=valid_mask,smooth=False)
                speed_contours.set_gid("isotach-contours")
                title = f"{level}hPa GPH(m), Temp(C), Isotach(>50kt)" if public else f"{level}hPa GPH(m), Temp(C), Wind Speed(kt)"
            height_contour(height, level)
            temperature_contour(temp, level)
            level_colors = {**center_colors, **UPPER_JET_CENTER_COLORS} if style3 and level in (200, 300) else center_colors
            centers(height, (("H", True, level_colors["H"]), ("L", False, level_colors["L"])), "height",valid_mask)
            centers(temp, (("W", True, level_colors["W"]), ("C", False, level_colors["C"])), "temperature",valid_mask)
        else:
            level = int(product[-3:])
            theta = equivalent_potential_temperature(arrays, level)
            colors = KIM_LOOK_THETA_COLORS if look else THETA_COLORS[domain]
            valid_mask=field_masks.get(level)
            filled(theta, THETA_LEVELS, colors, colors[-1],valid_mask)
            steps = contour_steps(domain, level,profile,kma=kma_drawing,refine=kma_refine,look=look)
            anchor=steps.get("theta_anchor",240)
            first=240+(anchor-240)%steps["theta_e"]
            levels=np.arange(first,421,steps["theta_e"])
            labels=levels[(levels-anchor)%steps["theta_label"]==0] if "theta_label" in steps else None
            # Public shading uses native theta; its contours must use the same field.
            obj=contour(theta,levels,"#666666",.3,6.7,label_color="black",valid_mask=valid_mask,
                        smooth=not public,label_levels=labels)
            obj.set_gid("theta-e-contours")
            height = arrays[f"geopotential_{level}"] / 9.80665
            height_contour(height, level)
            temp = arrays[f"temperature_{level}"] - 273.15
            if korea:
                temperature_contour(temp, level)
            minimum = 5 if korea else (20 if level == 700 else 10)
            barbs(level, minimum)
            # KMA: L is bright red at 700, 850 and 925 hPa, dark red at 500 hPa.
            centers(height, (("H", True, center_colors["H"]), ("L", False, KMA_RED if look else center_colors["L"])), "height",valid_mask)
            if korea:
                centers(temp, (("W", True, center_colors["W"]), ("C", False, center_colors["C"])), "temperature",valid_mask)
            title = f"{level}hPa GPH(m), " + ("Temp(C), " if korea else "") + f"Equiv.P.Temp(K), Wind(>{minimum}kt)"

        if look:
            flush_labels()
        if public:
            title=product_title(product,domain,hour,precipitation_hours,
                                upper=upper_level_override or upper_level(cycle),
                                has_omega="vertical_velocity_700" in arrays,pressure_only=pressure_only)
        init = parse_cycle(cycle)
        title_scale=1.
        if layout:
            type_style=(KIM_LOOK_TYPE if look else KIM_TYPE)["panel" if panel else domain]
            if korea:
                kma_text(figure,canvas,model_name,type_style["model"],KMA_SERIF,weight="bold",x=type_style["model"]["x"],
                         baseline=type_style["model"]["baseline"],color="#0000ff",gid="model-title",
                         limit=canvas[0]-2*type_style["model"]["x"])
                title_limit=canvas[0]-2*type_style["title"]["x"]
            else:
                model_left,_,_=kma_text(figure,canvas,model_name,type_style["model"],KMA_SERIF,weight="bold",
                                        right=type_style["model"]["right"],baseline=type_style["model"]["baseline"],
                                        color="#0000ff",gid="model-title")
                title_limit=model_left-10-type_style["title"]["x"]
            _,_,title_xscale=kma_text(figure,canvas,title,type_style["title"],KMA_SERIF,weight="bold",
                                      x=type_style["title"]["x"],baseline=type_style["title"]["baseline"],
                                      color="black",gid="product-title",limit=title_limit)
            title_scale=title_xscale/type_style["title"]["xscale"]
            (kim_time_footer if look else kma_time_footer)(figure,canvas,type_style,init,hour)
            if footer:
                # KMA: the threshold note in navy bold serif on the first footer row, between the times;
                # a diagnostic label sits under it on the second row. Fixed in pixels, whatever the dates.
                note=type_style["note"]
                top_row=type_style["footer"]["baselines"][0]-note.get("up",0)
                kma_text(figure,canvas,footer,note,KMA_SERIF,weight="bold",center=note["x"],baseline=top_row,
                         color="navy",gid="rain-threshold-note")
                if diagnostic_label and product in snow_products:
                    kma_text(figure,canvas,diagnostic_label,note,KMA_SERIF,weight="bold",center=note["x"],
                             baseline=top_row+note["line"],color="navy",gid="diagnostic-snow-note")
        else:
            title_y = pos.y1 + .005
            typography = heading_style(domain, cycle, profile)
            heading=figure.text(pos.x0,title_y,title,size=typography["title"],weight="bold",family="DejaVu Serif",va="bottom")
            model_text=figure.text(pos.x0 if korea else pos.x1,title_y+(.024 if korea and public else .020 if korea else 0),model_name,size=typography["model"],
                                   color="#0000ff",ha="left" if korea else "right",weight="bold",family="DejaVu Serif",va="bottom")
            heading.set_gid("product-title")
            model_text.set_gid("model-title")
            if public:
                model_box=model_text.get_window_extent(figure.canvas.get_renderer())
                if typography["width_scale"] < 1.:
                    fit_heading(figure,model_text,pos.x1,width_scale=typography["width_scale"],
                                baseline_reference="NCEP GFS (C768 L127)")
                    model_box=figure.artists[-1].get_window_extent(figure.canvas.get_renderer())
                right=pos.x1 if korea else model_box.x0/figure.bbox.width-.005
                title_scale=fit_heading(figure,heading,right,tracking=typography["tracking"],width_scale=typography["width_scale"])
            size = fs(7.5 if korea else 9)
            draw_time_footer(figure,pos,init,hour,size,public=public,korea=korea)
            if footer:
                note_x=(pos.x0+pos.x1)/2
                if public and korea:
                    # Date tokens have proportional widths; notes that followed the gap between them
                    # moved by a pixel from one forecast hour to the next.
                    note_x=KOREA_NOTE_X
                note_y=pos.y0-(.019 if public else .010)
                if diagnostic_label and product in snow_products:
                    if public and korea:
                        label_x,label_y=KOREA_NOTE_X,.033
                        note_y=.015
                    else:
                        label_x,label_y=note_x,note_y
                        note_y-=.015
                    figure.text(label_x,label_y,diagnostic_label,size=fs(5.5 if korea else 7),color="navy",ha="center",gid="diagnostic-snow-note")
                figure.text(note_x,note_y,footer,size=fs(5.5 if korea else 7),color="navy",ha="center",gid="rain-threshold-note")
        if source_note:
            note_y=.008 if korea else .012
            source_note="Plotted by WooJin Kim\n"+source_note.replace("Data Sourced from","Data sourced from",1)
            if interpolated_label:
                source_note=interpolated_label+"\n"+source_note      # first line of the box (user, 12-29)
            ax.text(.01, note_y, source_note, transform=ax.transAxes, family="DejaVu Sans", fontsize=fs(4.7 if korea else 5.6),
                    color="#333333", ha="left", va="bottom", zorder=10, gid="source-note",
                    bbox={"facecolor":"white", "edgecolor":"none", "alpha":source_note_alpha(cycle,profile), "pad":1})
            ax.text(.99,note_y,"Chart style inspired by KMA",transform=ax.transAxes,family="DejaVu Sans",fontsize=fs(4.7 if korea else 5.6),
                    color="#333333",ha="right",va="bottom",zorder=10,gid="style-inspiration-note",
                    bbox={"facecolor":"white","edgecolor":"none","alpha":source_note_alpha(cycle,profile),"pad":1})
        from PIL import Image
        figure.set_dpi(160)
        with even_hatches() if look else nullcontext():
            figure.canvas.draw()
        frame=Image.fromarray(np.asarray(figure.canvas.buffer_rgba())).convert("RGB")
        if layout:
            frame=frame.resize(canvas,Image.Resampling.LANCZOS)
            frame.info["legends"]=[legend_box(layout)]
        elif public:
            frame=frame.resize(LEGACY_IMAGE_SIZES[domain],Image.Resampling.LANCZOS)
            if domain in LEGACY_IMAGE_TRIM:
                left,top,right,bottom=LEGACY_IMAGE_TRIM[domain]
                frame=frame.crop((left,top,frame.width-right,frame.height-bottom))
        if return_frame:
            return frame
        target = Path(target)
        target.parent.mkdir(parents=True,exist_ok=True)
        temporary = target.with_suffix(".tmp")
        if target.suffix.lower()==".webp":
            frame.save(temporary,format="WEBP",lossless=True,quality=80,method=4)
        else:
            frame.save(temporary,format="PNG")
        temporary.replace(target)
        stamp = target.with_suffix(".style.tmp")
        stamp.write_text(json.dumps({"version": STYLE_VERSION, "profile":profile,"bytes": target.stat().st_size}), encoding="utf-8")
        stamp.replace(target.with_suffix(".style.json"))
        result={"seconds": round(time.perf_counter()-started, 3), "bytes": target.stat().st_size,
                "title":title,"title_width_scale":round(title_scale,4)}
        if product.startswith("wnd"):
            result["wind_extrema_count"]=sum(text.get_gid()=="wind-extreme" for text in ax.texts)
        return result
    finally:
        if figure is not None:
            plt.close(figure)
