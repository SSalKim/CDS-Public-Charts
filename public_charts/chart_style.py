"""Lightweight rendering contract, shared with the image cache."""

STYLE_VERSION = 17
PUBLIC_PROFILE = "cds-public-v6"
ASIA_LAYOUT_CUTOVER = "2026111606"
KOREA_LAYOUT_CUTOVER = "2026111606"
# KMA's KIM canvas, frame, extents, type, grid, hatching, L colour and barb spacing start with this cycle
# (all at once); earlier cycles keep the layout they were first published with.
KIM_LAYOUT_CUTOVER = "2026120518"
# KMA KIM chart layout in canvas pixels, measured on KMA's own KIM PNGs (2026-12-03..05 cycles).
# canvas: image (width, height); frame: map edges (left, top, right, bottom) at the centre of KMA's
# frame line (pixel i spans [i, i+1)); bar: colour bar box (left, top, right, bottom); dpi: canvas
# pixels per inch, so line weights and point sizes look as they did on the resampled 910x660 / 640x730 images.
# "panel" is one of the three maps in a winter precipitation composite (KMA: 1752x666, 584 px each).
KIM_LAYOUT = {
    "asia": {"canvas": (906, 661), "frame": (1.5, 20.5, 856.5, 619.5), "bar": (867, 22, 881, 618), "dpi": 91.},
    "hkor": {"canvas": (645, 735), "frame": (.5, 34.1, 604.1, 697.9), "bar": (611, 35, 621, 697), "dpi": 100.},
    "panel": {"canvas": (584, 666), "frame": (2.5, 32.9, 545.8, 630.6), "bar": (553, 33, 561, 630), "dpi": 90.},
}
# KMA's canvas follows its colour bar labels, so a few products are narrower.
# Gap between the colour bar and its numbers, canvas pixels.
BAR_LABEL_PAD = {"asia": 3, "hkor": 1, "panel": 3}
_NARROW_ASIA = {"canvas": (902, 661), "bar": (870, 22, 885, 618)}
_NARROW_KOREA = {"canvas": (638, 735), "bar": (612, 35, 622, 697)}
_ASIA_WIND = {"canvas": (902, 660), "frame": (1.5, 19.5, 856.5, 618.5), "bar": (870, 21, 885, 617)}
KIM_PRODUCT_LAYOUT = {
    ("asia", "gph500"): _NARROW_ASIA,
    ("asia", "wnd850"): _ASIA_WIND,
    ("asia", "wnd925"): _ASIA_WIND,
    ("hkor", "gph200"): {"canvas": (644, 735)},
    ("hkor", "gph300"): {"canvas": (644, 735)},
    ("hkor", "gph500"): _NARROW_KOREA,
    ("hkor", "wnd850"): _NARROW_KOREA,
    ("hkor", "wnd925"): _NARROW_KOREA,
    # Measured on KMA's KIM anlsfc/anltpw PNGs of 2026121406 +48 h.
    ("asia", "anlsfc"): {"canvas": (899, 660), "frame": (1.5, 19.5, 856.5, 618.5), "bar": (874, 21, 887, 617)},
    ("hkor", "anlsfc"): {"canvas": (641, 735)},
    ("hkor", "anltpw"): {"canvas": (644, 735)},
}
WINTER_PANELS = 3
# Latitude/longitude lines like KMA's: 1 px mid-gray dashes, about 3 px on and 2.5 px off.
# matplotlib multiplies dash lengths by the line width, so these are 2.4 pt on / 2 pt off.
GRID_WIDTH = .6
GRID_COLOR = "#4a4a4a"
GRID_DASHES = (0, (4., 3.3))


def kim_layout_enabled(cycle, profile=PUBLIC_PROFILE):
    return profile == PUBLIC_PROFILE and cycle >= KIM_LAYOUT_CUTOVER


# Second KMA refinement: KMA-weight wet-bulb line, Asia 200/300 hPa heights every 120 gpm,
# evenly spaced streamline heads and more readable thickness labels. Whole cycles only.
KMA_REFINE_CUTOVER = "2026120600"


def kma_refine_enabled(cycle, profile=PUBLIC_PROFILE):
    return profile == PUBLIC_PROFILE and cycle is not None and cycle >= KMA_REFINE_CUTOVER


# KMA's 1.2 C wet-bulb line is ~2.5 px wide on its KIM canvas (ours at 1.2 pt was ~1.5 px).
WET_BULB_WIDTH = {False: 1.2, True: 2.0}
# Third KMA refinement (whole cycles): 200/300 hPa W dark red and L red, denser Korea streamlines,
# thinner ordinary (not every-4th bold) contour lines, 2-3 labels on long height and isotherm lines.
KMA_STYLE3_CUTOVER = "2026120812"


def kma_style3_enabled(cycle, profile=PUBLIC_PROFILE):
    return profile == PUBLIC_PROFILE and cycle is not None and cycle >= KMA_STYLE3_CUTOVER


# Ordinary contour lines: anti-aliased they read a little heavier than KMA's crisp 1 px lines.
THIN_LINE_SCALE = .85
# KMA's 200/300 hPa charts: W (warm centre) dark red, L plain red.
UPPER_JET_CENTER_COLORS = {"W": "#8b0000", "L": "red"}
STREAM_DENSITY_KOREA_DENSE = 1.6
# Height and isotherm labels like the thickness labels: one per this many canvas pixels of line,
# at most CONTOUR_LABELS_MAX per line, CONTOUR_LABEL_GAP apart on one line and a third of it across lines.
CONTOUR_LABEL_SPACING = 220
CONTOUR_LABELS_MAX = 3
CONTOUR_LABEL_GAP = 120
# Rim of the 1281/1297 m thickness labels (a white halo was lost on the pale green hatch).
THICKNESS_LABEL_HALO = "#005000"


# Before KIM_LAYOUT_CUTOVER: drawn on 10 x 7.282 / 6.4 x 7.35 in figures, resampled and trimmed.
LEGACY_IMAGE_SIZES = {"asia": (910, 660), "hkor": (640, 730)}
LEGACY_IMAGE_TRIM = {"hkor": (0, 2, 6, 3)}
LEGACY_MAP_AXES = {"hkor": (.004, .052, .926, .896)}
LEGACY_WINTER_COMPOSITE_SIZES = {False: (1750, 660), True: (600, 2000)}


# From this cycle the colour bar and its numbers get palette colours of their own (12-29, user): as on KMA's charts
# they are then the same picture in every lead time. Before, each chart chose colours for their soft edges.
STEADY_LEGEND_CUTOVER = "2026122812"


def legend_box(layout, scale=1):
    """The pixels of the colour bar and its numbers on a finished chart: (left, top, right, bottom)."""
    left, top, _, bottom = layout["bar"]
    return (int(left)-2)*scale, (int(top)-1)*scale, layout["canvas"][0]*scale, (int(bottom)+3)*scale


def kim_layout(domain, product, panel=False, look=False):
    layout = KIM_LAYOUT["panel"] if panel else {**KIM_LAYOUT[domain], **KIM_PRODUCT_LAYOUT.get((domain, product), {})}
    return {**layout, "bar": KIM_LOOK_BARS[layout["bar"]]} if look else layout


def public_image_size(domain, product=None, cycle=KIM_LAYOUT_CUTOVER):
    if not kim_layout_enabled(cycle):
        width, height = LEGACY_IMAGE_SIZES[domain]
        left, top, right, bottom = LEGACY_IMAGE_TRIM.get(domain, (0, 0, 0, 0))
        return width-left-right, height-top-bottom
    return kim_layout(domain, product)["canvas"]


def winter_composite_size(vertical, cycle=KIM_LAYOUT_CUTOVER):
    if not kim_layout_enabled(cycle):
        return LEGACY_WINTER_COMPOSITE_SIZES[vertical]
    width, height = KIM_LAYOUT["panel"]["canvas"]
    return (width, height*WINTER_PANELS) if vertical else (width*WINTER_PANELS, height)


# KMA header and footer type, fitted to KMA's KIM PNGs. Sizes are em sizes in canvas pixels
# (cap heights 12/13-14/11 px), xscale condenses glyphs to KMA's string widths, baselines are canvas rows.
# Notes (thresholds) are navy bold serif, centred at x on the first footer row, as KMA's,
# a little smaller and flatter than KMA's (user's choice, 2026-12-06); a diagnostic label sits
# line px under it (about 3 px of space, as the old charts had).
# Header: Times-like bold serif (bundled STIX); footer: Helvetica-like sans (bundled DejaVu Sans,
# condensed to Helvetica's widths).
KMA_SERIF = "STIXGeneral"
KMA_SANS = "DejaVu Sans"
KIM_TYPE = {
    "hkor": {"model": {"size": 17.75, "xscale": .98, "baseline": 13, "x": 1},
             "title": {"size": 17.75, "xscale": .98, "baseline": 29, "x": 1},
             "footer": {"size": 16.46, "xscale": .765, "baselines": (714, 731), "x": 1, "date_x": 49, "right": 604},
             "bar": 14.8, "note": {"size": 11., "xscale": 1., "yscale": .88, "x": 331, "line": 10}},
    "asia": {"model": {"size": 19.23, "xscale": .80, "baseline": 15, "right": 856},
             "title": {"size": 20.71, "xscale": .84, "baseline": 15, "x": 2},
             "footer": {"size": 19.2, "xscale": .749, "baselines": (638, 657), "x": 2, "date_x": 57, "right": 856},
             "bar": 14.8, "note": {"size": 12., "xscale": 1., "yscale": .88, "x": 462, "line": 10}},
    "panel": {"model": {"size": 16.27, "xscale": .966, "baseline": 14, "x": 3},
              "title": {"size": 16.27, "xscale": .966, "baseline": 28, "x": 4},
              "footer": {"size": 15.09, "xscale": .752, "baselines": (645, 660), "x": 3, "date_x": 47, "right": 546},
              "bar": 13.3, "note": {"size": 11., "xscale": 1., "yscale": .88, "x": 307, "line": 10}},
}


# KMA's KIM look (user, 2026-12-28), whole cycles only: measured on KMA's KIM charts of 2026122700, all sizes in
# canvas pixels. Wind barbs and the streamline method stay as they were, and so does the last dark green of the
# snow panels (user).
KIM_LOOK_CUTOVER = "2026122812"


def kim_look_enabled(cycle, profile=PUBLIC_PROFILE):
    return profile == PUBLIC_PROFILE and cycle is not None and cycle >= KIM_LOOK_CUTOVER


# Helvetica's metrics, as KMA's footer and numbers (bundled in public_charts/fonts, GUST Font License).
KIM_LOOK_SANS = "TeX Gyre Heros"
# Colour bars: KMA's outline is one gray pixel and its divisions one black pixel, so the boxes sit on pixel centres.
KIM_LOOK_BARS = {(867, 22, 881, 618): (867.5, 23.1, 880.5, 617.2), (870, 22, 885, 618): (871.5, 23.1, 883.5, 617.4),
                 (870, 21, 885, 617): (871.5, 22.1, 883.5, 616.4), (874, 21, 887, 617): (874.5, 22.1, 887.5, 616.5),
                 (611, 35, 621, 697): (611.5, 35.5, 620.5, 696.7), (612, 35, 622, 697): (612.5, 35.7, 621.5, 696.7),
                 (553, 33, 561, 630): (552.5, 33.5, 560.5, 629.2)}
KIM_LOOK_FRAME, KIM_LOOK_DIVIDER = "#7e7e7e", "#202020"
# Footer: each block is one string that ends at a fixed column ("valid_right", "right"), as KMA's.
# "short" replaces the baselines on 660 px canvases; "up" lifts the threshold note above the first footer row.
KIM_LOOK_TYPE = {
    "hkor": {**KIM_TYPE["hkor"], "footer": {"size": 16.6, "xscale": .8308, "baselines": (714, 731), "x": 1,
                                            "valid_right": 229, "right": 603}},
    "asia": {**KIM_TYPE["asia"], "footer": {"size": 19., "xscale": .8351, "baselines": (638, 657), "short": (637, 656),
                                            "x": 2, "valid_right": 263, "right": 856},
             "note": {**KIM_TYPE["asia"]["note"], "x": 448, "up": 8}},
    "panel": {**KIM_TYPE["panel"], "footer": {"size": 15.4, "xscale": .8113, "baselines": (645, 660), "x": 3,
                                              "valid_right": 208, "right": 545},
              "note": {**KIM_TYPE["panel"]["note"], "up": 5}},
}
# Centres (letter above, value below a ring with a dot), extreme values and contour numbers.
KIM_LOOK_MARKS = {
    "asia": {"mark": 25.7, "mark_up": 3.6, "value": 19.5, "value_down": 22.5, "number": 19.5, "number_down": 19.,
             "contour": 15.5, "ring": 4., "dot": 1.2},
    "hkor": {"mark": 18., "mark_up": 2.3, "value": 16., "value_down": 19.2, "number": 16., "number_down": 19.2,
             "contour": 14., "ring": 3., "dot": .9},
    "panel": {"mark": 16.2, "mark_up": 2., "value": 14.4, "value_down": 17., "number": 14.4, "number_down": 17.,
              "contour": 12.6, "ring": 2.7, "dot": .8},
}
# Contour widths in canvas pixels, measured on KMA's charts (2026122700 +120 h). "hkor_light": anlsfc and
# the isentropic charts, whose thin lines KMA draws lighter; "panel": the winter precipitation panels.
KIM_LOOK_CONTOURS = {"asia": {"thin": .6, "thick": 1.35}, "hkor": {"thin": .9, "thick": 1.75},
                     "hkor_light": {"thin": .67, "thick": 1.75}, "panel": {"thin": .67, "thick": 1.6}}
KIM_LOOK_COASTS = {"asia": {"shore": 1.75, "border": .85}, "hkor": {"shore": .8}, "panel": {"shore": 1.}}
KIM_LOOK_EDGE_NAMES = {"asia": 9.5, "hkor": 9.5, "panel": 8.8}
KIM_LOOK_GRID_DASHES = (0, (3., 4.2))
KIM_LOOK_HATCH_WIDTH = .4
# Korea streamlines: line density, and spacing of their heads (Asia keeps both).
KIM_LOOK_STREAM_DENSITY = 2.8
KIM_LOOK_ARROW_LATTICE = 24
# Theta-e colour bar, averaged over six KIM charts.
KIM_LOOK_THETA_COLORS = (
    "#8166ff", "#9981ff", "#b39bff", "#cdb5ff", "#e5cbff", "#5ae54c", "#66f366", "#9bff81", "#cdffb3", "#4cb5ff",
    "#66cdff", "#99e5ff", "#cdf3ff", "#99b3f9", "#b2c6ff", "#c7d9ff", "#d9ebff", "#b5e581", "#cff38d", "#e5ff99",
    "#ffff91", "#ffef90", "#fbdd83", "#fdd482", "#fec483", "#ffaf6b", "#ff8b4d", "#fe883f", "#fe6222")
# No number on a contour that rings a smaller area than this (square pixels, about 35 x 35), nor on an open one
# shorter than the ring around such an area (user, 2026-12-28: every labelled field).
LABEL_MIN_AREA = 1200


def roomy(line, scale=1.):
    """Whether a contour line (screen points, ``scale`` of them to a canvas pixel) has room for a number."""
    import numpy as np  # here only: policy imports this module before the run has installed numpy
    points = np.asarray(line, float)/scale
    if len(points) < 3:
        return False
    x, y = (points-points[0]).T
    if np.hypot(x[-1], y[-1]) > 1.:
        return bool(np.hypot(np.diff(x), np.diff(y)).sum() >= 2*np.sqrt(np.pi*LABEL_MIN_AREA))
    return bool(abs(np.dot(x[:-1], y[1:])-np.dot(x[1:], y[:-1]))/2 >= LABEL_MIN_AREA)


def precipitation_threshold(cycle,hours=3):
    return .5 if 5<=int(cycle[4:6])<=10 else .25


def winter_season(cycle):
    return int(cycle[4:6]) in (10,11,12,1,2,3,4)
PUBLIC_RAIN_LEVELS = tuple(range(0,101,5))
# Flat colorbar samples from the user-supplied operational KIM surface chart.
PUBLIC_RAIN_COLORS = ("#b8b8ff", "#7e99e4", "#7eb4d2", "#7ed2b4", "#c7ff95",
                      "#95ff78", "#63f963", "#31ef31", "#ffffb4", "#ffff82",
                      "#fff950", "#ffef31", "#ffd295", "#ffb478", "#ff955a",
                      "#ff6331", "#ff4a28", "#ff311e", "#ff1813", "#f90000")
# Flat colorbar pixels from the user's original KIM winter PNG, not its PDF copy.
PUBLIC_SNOW_LEVELS = (0,1,2,3,4,5,6,8,10,12,15,18,20,25,30,40,50,60,70,80,100)
PUBLIC_SNOW_COLORS = ("#b3b4de","#ffea6e","#ffdc1f","#e0b900","#ccaa00",
                      "#cdffb4","#68f24e","#35cc1b","#87d9ff","#07abff",
                      "#008dde","#0077b3","#da87ff","#c23eff","#ad07ff",
                      "#7f00bf","#fa8585","#f63e3e","#d50000","#bf0000")
PUBLIC_SNOW_OVER = "#0c6615"
SNOW_THRESHOLD = .25
WINTER_HATCH_COLOR = "#00cd00"
# Hatch line width (pt): KMA's 1 px hatching is about half as dark as matplotlib's default 1 pt.
HATCH_WIDTH = .5

MAPS = {
    "asia": {"figsize": (10, 7.3), "center": (127.5, 38), "parallels": (40, 40),
             "xlim": (-5.9e6, 3.8e6), "ylim": (-2.8e6, 4.0e6),
             "axes": (.001, .063, .944, .904)},
    "hkor": {"figsize": (6.4, 7.35), "center": (126, 38), "parallels": (30, 60),
             "xlim": (-600000, 570000), "ylim": (-730000, 560000),
             "axes": (.001, .050, .944, .902)},
}

# Map extents (map edges at KMA's frame lines) fitted to the coastlines of KMA's own KIM charts
# (Asia: 5 charts; Korea: 5 single charts and 6 winter panels, 2026-12-03..05). KMA's maps are
# 0.6% taller per metre than wide, so the frame is filled without forcing an equal aspect.
ASIA_KIM_MAP = {
    "figsize": (10, 7.282), "center": (126, 38), "parallels": (30, 60),
    "radius": 6371229,
    "xlim": (-5621673, 3939543), "ylim": (-2906560, 3830507),
    "axes": (.001, 41 / 660, .944, 599 / 660),
    "kim": True,
}

# Korea map: one extent for the single charts and the winter panels (KMA draws both from it).
KOREA_KIM_MAP = {
    "figsize": (6.4, 7.35), "center": (126, 38), "parallels": (30, 60),
    "radius": 6371229,
    "xlim": (-618048, 578290), "ylim": (-700169, 624081),
    "axes": (.001, .050, .944, .902),
    "kim": True,
}

# Extents before KIM_LAYOUT_CUTOVER (equal-aspect maps in the old frames).
LEGACY_ASIA_KIM_MAP = {**ASIA_KIM_MAP, "xlim": (-5637502, 3965042), "ylim": (-2919176, 3803683), "kim": False}
LEGACY_KOREA_KIM_MAP = {**KOREA_KIM_MAP, "xlim": (-619431, 583701), "ylim": (-721281, 601288), "kim": False}


def revised_asia(domain, cycle, profile):
    return profile == PUBLIC_PROFILE and domain == "asia" and cycle >= ASIA_LAYOUT_CUTOVER


def map_spec(domain, cycle, profile=None):
    if revised_asia(domain, cycle, profile):
        return ASIA_KIM_MAP if kim_layout_enabled(cycle, profile) else LEGACY_ASIA_KIM_MAP
    if profile == PUBLIC_PROFILE and domain == "hkor" and cycle >= KOREA_LAYOUT_CUTOVER:
        return KOREA_KIM_MAP if kim_layout_enabled(cycle, profile) else LEGACY_KOREA_KIM_MAP
    return MAPS[domain]


def heading_style(domain, cycle, profile=None):
    if revised_asia(domain, cycle, profile):
        return {"title": 12., "model": 11.5, "tracking": -.12, "width_scale": .96}
    korea = domain == "hkor"
    scale = (1.25 if korea else 1.35) if profile == PUBLIC_PROFILE else 1
    return {"title": (8.6 if korea else 10.1) * scale, "model": 9 * scale, "tracking": 0., "width_scale": 1.}


def source_note_alpha(cycle, profile=None):
    return .65 if profile == PUBLIC_PROFILE and cycle >= ASIA_LAYOUT_CUTOVER else .9

# Covers the northern Asia view as well as its curved western/eastern corners.
GRID_BOUNDS = {"asia": (-5, 85, 20, 220), "hkor": (29, 45, 115, 138)}
CENTER_MARKER_SIZE = 2.2
CENTER_MARKER_WIDTH = .25
# Barbs are the original 4.4 length scaled per map, with matplotlib's own feather proportions.
# Spacing (rows, columns) in degrees at the map's centre latitude; barbs sit in straight image rows
# and columns like KMA's. The Korea map was 0.25 x 0.5 on the lat/lon grid and Asia 2 x 2.
BARB_SCALE = {"hkor": 1.1, "asia": 1.2}
BARB_LENGTH = {domain: 4.4*scale for domain, scale in BARB_SCALE.items()}
BARB_WIDTH = .4
BARB_SIZES = {"emptybarb": .15, "spacing": .14, "height": .4}
BARB_SPACING = {"hkor": (.35, .5), "asia": (2.4, 2.4)}
LEGACY_BARB_SPACING = {"hkor": (.35, .6), "asia": (2.4, 2.4)}


def barb_spacing(domain, cycle):
    return (BARB_SPACING if kim_layout_enabled(cycle) else LEGACY_BARB_SPACING)[domain]
# Contour labels are left off lines shorter than this on screen (pixels), e.g. small closed loops.
LABEL_MIN_LENGTH = {"hkor": 150, "asia": 100}
# KMA: L in dark red #8b0000, clearly darker than the pure red W.
UPPER_CENTER_COLORS = {"H": "black", "L": "#8b0000", "W": "red", "C": "blue"}
LEGACY_UPPER_CENTER_COLORS = {**UPPER_CENTER_COLORS, "L": "#b00000"}
# Colours first used by the KIM layout; the palette quantizer does not reserve them before the cutover,
# so earlier cycles keep their old palette.
KIM_LAYOUT_COLORS = (GRID_COLOR, UPPER_CENTER_COLORS["L"])


def upper_center_colors(cycle, profile=PUBLIC_PROFILE):
    return UPPER_CENTER_COLORS if kim_layout_enabled(cycle, profile) else LEGACY_UPPER_CENTER_COLORS
# Line colours and weights read from KMA's own KIM/UM PNGs (2026120500 +12 h, both maps): the
# core pixel of every contour is one of these, thin lines about 1 px and bold ones about 2 px.
# Kept in this module so the palette quantizer reserves them exactly.
KMA_RED = "#ff0000"
KMA_BLUE = "#0000cd"
# KMA winter 925 hPa panel: H and C blue, L red, W dark red (unlike the upper-air charts).
WINTER_925_CENTER_COLORS = {"H": KMA_BLUE, "L": KMA_RED, "W": "#8b0000", "C": KMA_BLUE}
KMA_BLACK = "#000000"
KMA_GRAY = "#666666"
KMA_WET_BULB = "#ffa300"
KMA_SNOW_HATCH = "#ff00ff"
LINE_THIN = .65
LINE_THICK = 1.
# Thin isobars on the Asia map, between the old .42 and LINE_THIN.
ISOBAR_THIN_ASIA = .49
# 500 hPa relative vorticity (E-5/s) shading, 0-20 by 2 and above, from KIM/UM's colourbar.
VORT_LEVELS = tuple(range(0, 21, 2))
VORT_COLORS = ("#ffff9b", "#fff18f", "#ffe181", "#ffd166", "#ffb34c",
               "#ff994c", "#ff814c", "#f36634", "#e9321a", "#cd0000")
VORT_OVER = "#cd0000"
VORT_LINE_COLOR = KMA_BLACK
# Smoothing (km) of the vorticity field per map; None uses the contour smoothing (20 km on Korea,
# which already matches KMA's Korea charts). On the Asia map KMA's UM chart matches about 60 km on
# every 0.25-degree model; AIFS is natively about twice as smooth and reaches the same look at 40 km.
VORT_SMOOTH_KM = {"hkor": None, "asia": 60.}
VORT_SMOOTH_KM_BY_MODEL = {"aifs": {"asia": 40.}}


def vorticity_smoothing_km(domain, model_id=None):
    return VORT_SMOOTH_KM_BY_MODEL.get(model_id, {}).get(domain, VORT_SMOOTH_KM[domain])
# Minimum distance in pixels between two vorticity line labels.
VORT_LABEL_SPACING = {"hkor": 70, "asia": 120}
# Wind-speed extrema on stream charts: maxima red, minima blue, as on KMA charts.
WIND_EXTREMA_COLORS = (KMA_RED, "#0000ff")
# Streamline density (matplotlib streamplot units) per map.
STREAM_DENSITY = {"hkor": 1.35, "asia": 1.8}
ISOTACH_LEVELS = tuple(range(50, 151, 10))
# Flat colorbar pixels from the KIM operational 200/300hPa charts.
ISOTACH_COLORS = ("#7ef3f3", "#66e5fb", "#4ccdff", "#32b5ff", "#189bff",
                  "#cdffb5", "#81ff81", "#68f34e", "#34cd1a", "#18b300")
# Streamline colorbars sampled from the user's original KIM PNGs, separately
# from the geopotential/isotach palette above.
STREAM_UPPER_COLORS = ("#7ef3f3", "#66e5fb", "#4ccdff", "#32b5ff", "#189bff",
                       "#cdffb5", "#81ff81", "#68f34e", "#34cd1a", "#18b300")
STREAM_LOWER_COLORS = ("#cdffb5", "#81ff81", "#68f34e", "#34cd1a", "#18b300",
                       "#ffffc1", "#fbfb91", "#f3eb68", "#e5d934", "#d9b300")
THETA_LEVELS = tuple(range(282, 370, 3))
THETA_COLORS = {
    "asia": ("#8166ff", "#9981ff", "#b39bff", "#cdb5ff", "#e5cbff", "#5ae54c", "#66f366",
             "#9bff81", "#cdffb3", "#4cb5ff", "#66cdff", "#99e5ff", "#cdf3ff", "#99b3f9",
             "#b3c7ff", "#c7d9ff", "#d9ebff", "#b5e581", "#cff38d", "#e5ff99", "#ffff91",
             "#ffeb8b", "#ffeb8b", "#fbcb80", "#fbcb80", "#fbaf6f", "#ff8e40", "#ff8e40", "#f96229"),
    "hkor": ("#8166ff", "#9981ff", "#b39bff", "#cdb5ff", "#e5cbff", "#5ae54c", "#66f366",
             "#9bff81", "#cdffb3", "#4cb5ff", "#66cdff", "#99e5ff", "#cdf3ff", "#a9bcfd",
             "#a9bcfd", "#c9cefc", "#dce7fe", "#c2ea85", "#c2ea85", "#e5ff99", "#fff791",
             "#fff791", "#ffd881", "#ffd881", "#ffc181", "#ffa559", "#ffa559", "#f88134", "#ff5734"),
}


def surface_steps(domain, profile=None):
    minor = 1 if domain == "hkor" else 2
    steps={"minor":minor,"major":4,"label":2}
    if profile==PUBLIC_PROFILE:
        # KMA numbers every other isobar: 4 hPa on the Asia map, 2 hPa on the Korea map.
        steps.update(major=minor*4,anchor=1000,label=minor*2)
    return steps


def barb_stride(domain):
    return (1, 2) if domain == "hkor" else (8, 8)


def center_parameters(domain, kind, model_id=None):
    if model_id in {"gfs","icon"}:
        return ({"pressure":(.7,180),"height":(4,180),"temperature":(.6,250)} if domain=="hkor" else
                {"pressure":(1,650),"height":(8,550),"temperature":(1,650)})[kind]
    if model_id=="ukmo":
        return ({"pressure":(.25,180),"height":(5,180),"temperature":(.4,180)} if domain=="hkor" else
                {"pressure":(1,650),"height":(8,550),"temperature":(1,600)})[kind]
    if model_id=="cmc" and kind == "temperature":
        return (.2, 100) if domain == "hkor" else (.55, 450)
    if domain == "hkor":
        return 0, 60 if kind in ("temperature", "height") else 75
    return {"pressure": (.6, 500), "height": (4, 400), "temperature": (.35, 350)}[kind]


# KMA-style extrema (cycles from policy.KMA_STYLE_CUTOVER): one table for every model.
# smooth_km makes detection independent of the native grid; spacing_km keeps centres of the same
# kind apart (H from H, L from L) while opposite kinds may sit close; limit caps each kind.
# Korea is a zoomed map, so it resolves smaller features with a shorter spacing.
KMA_CENTER_RULES = {
    "asia": {"pressure": {"prominence": .8, "radius": 550, "smooth_km": 45, "spacing_km": 1000, "limit": 8, "strong_low": 4, "strong_low_spacing_km": 600, "sparse_km": 1500, "sparse_relief": .5, "sparse_limit": 2},
             "height": {"prominence": 5, "radius": 500, "smooth_km": 45, "spacing_km": 1000, "limit": 7, "sparse_km": 1500, "sparse_relief": .5, "sparse_limit": 2},
             "temperature": {"prominence": 1, "radius": 550, "smooth_km": 45, "spacing_km": 1000, "limit": 6, "sparse_km": 1500, "sparse_relief": .5, "sparse_limit": 2},
             "temperature_strict": {"prominence": 1.5, "radius": 550, "smooth_km": 45, "spacing_km": 1100, "limit": 6, "sparse_km": 1500, "sparse_relief": .5, "sparse_limit": 2}},
    "hkor": {"pressure": {"prominence": .5, "radius": 170, "smooth_km": 22, "spacing_km": 330, "limit": 4, "strong_low": 2.5, "strong_low_spacing_km": 200, "sparse_km": 500, "sparse_relief": .5, "sparse_limit": 2},
             "height": {"prominence": 3, "radius": 170, "smooth_km": 22, "spacing_km": 330, "limit": 4, "sparse_km": 500, "sparse_relief": .5, "sparse_limit": 2},
             "temperature": {"prominence": .5, "radius": 200, "smooth_km": 22, "spacing_km": 330, "limit": 4, "sparse_km": 500, "sparse_relief": .5, "sparse_limit": 2},
             "temperature_strict": {"prominence": 1, "radius": 200, "smooth_km": 22, "spacing_km": 360, "limit": 3, "sparse_km": 500, "sparse_relief": .5, "sparse_limit": 2}},
}
# Korean precipitation: the 30% floor is taken against the heaviest amount within 300 km, so a lone
# light maximum far from a heavy area is still labelled; at most 26 labels, spread by widening the spacing.
KMA_NUMERIC_RULES = {
    "asia": {"precipitable_water": {"radius": 600, "prominence": 3, "minimum": 20, "smooth_km": 60, "spacing_px": 90},"precipitation": {"radius": 260, "prominence": .4, "minimum": 1, "smooth_km": 45},
             "wind": {"radius": 450, "prominence": 4, "minimum": 0, "smooth_km": 45},
             "vorticity": {"radius": 500, "prominence": 2, "minimum": 5, "smooth_km": 45}},
    "hkor": {"precipitable_water": {"radius": 220, "prominence": 2, "minimum": 20, "smooth_km": 22, "spacing_px": 70},
             "precipitation": {"radius": 60, "prominence": .15, "minimum": 1, "smooth_km": 10, "spacing_px": 60, "relative_minimum": .3, "relative_radius_km": 300, "limit": 26},
             "wind": {"radius": 200, "prominence": 2.5, "minimum": 0, "smooth_km": 22},
             "vorticity": {"radius": 220, "prominence": 1.2, "minimum": 4, "smooth_km": 22}},
}


# Surface moisture charts, colour bars sampled from KMA's KIM anlsfc/anltpw PNGs (2026121406 +48 h).
# Dewpoint depression (C): the Asia map shades 0-4 by 1, the Korea map 0, .2, .5, 1, 2, 3, 4.
DEPRESSION_LEVELS = {"asia": (0, 1, 2, 3, 4), "hkor": (0, .2, .5, 1, 2, 3, 4)}
DEPRESSION_COLORS = {"asia": ("#5a995a", "#70b170", "#b1d1b1", "#e1f1e1"),
                     "hkor": ("#007200", "#008900", "#5a9b5a", "#70b170", "#b1d1b1", "#e1f1e1")}
# Precipitable water (mm): green under 10, blue 10-30, pink to dark brown from 30; white under 2.
PW_LEVELS_SHADED = (2, 5, 10, 15, 20, 25, 30, 40, 50, 60, 70, 80, 90, 100, 150)
PW_COLORS = ("#cdffb5", "#9bff81", "#d9ebff", "#c7d9ff", "#b3c7ff", "#99b3fb", "#f1e1e1",
             "#dfcfd1", "#d1b1b1", "#c19191", "#b26f6e", "#8f4043", "#710100", "#4c0203")
PW_LINE_LEVELS = tuple(range(10, 151, 10))
# KMA's surface moisture charts: isobars every 4 hPa (bold every 16 from 1000, numbered every 8) on
# the Asia map and every 2 hPa (bold every 4, all numbered) on the Korea map; dewpoint every 5 C, bold
# every 20 C (0, +-20), numbered every 10 C on the Asia map and every 5 C on the Korea map.
MOISTURE_ISOBARS = {"asia": {"minor": 4, "major": 16, "label": 8}, "hkor": {"minor": 2, "major": 4, "label": 2}}
DEWPOINT_LINES = {"asia": {"minor": 5, "major": 20, "label": 10}, "hkor": {"minor": 5, "major": 20, "label": 5}}
# KMA's Asia dewpoint field is far smoother than a 0.25-degree model's 2 m dewpoint over terrain:
# lines and shading are smoothed this much (km) on the Asia map; the Korea map keeps the usual 20 km.
DEWPOINT_SMOOTH_KM = {"asia": {"lines": 75., "shading": 40.}, "hkor": None}
# Thin gray outline of the shaded area (T-Td <= 4 C), as on KMA's charts.
DEPRESSION_EDGE = {"color": "#808080", "width": .35}
# anlsfc: blue #0000cd isobars, H black, L dark red; anltpw: pure blue isobars, H black, L red,
# precipitable water maxima in blue.
MOISTURE_CENTER_COLORS = {"anlsfc": {"H": "#000000", "L": "#8b0000"}, "anltpw": {"H": "#000000", "L": "#ff0000"}}
MOISTURE_ISOBAR_COLORS = {"anlsfc": "#0000cd", "anltpw": "#0000ff"}
PW_EXTREMA_COLOR = "#0000ff"


# KMA's own rule (user, 2026-12-31): the highest or lowest point of a square window on KMA's map grid, see window_extrema.
# cells is the window's half width (40 km a cell on the Asia map, 20 km on the Korea map), passes the light smoothing
# before it, lowest the smallest number printed.
WINDOW_RULES_CUTOVER = "2026123018"
# A typhoon keeps its L on the Asia map although a deeper low lies in its window (user, 2026-12-31): the whole circle of
# ring_km around it is depth hPa above it. apart_km: not beside an L that is there already. inland: no such low north of 25N and west of 105E, where the
# pressure over Tibet and the Tien Shan, reduced to sea level, has closed lows of its own.
CLOSED_LOW = {"ring_km": 300, "depth": 5, "latitudes": (5, 45), "inland": (25, 105), "apart_km": 200}
WINDOW_RULES = {
    "asia": {"pressure": {"cells": 17, "passes": 12, "lowest": None, "closed_low": CLOSED_LOW}, "height": {"cells": 21, "passes": 12, "lowest": None},
             "temperature": {"cells": 21, "passes": 12, "lowest": None}, "vorticity": {"cells": 17, "passes": 6, "lowest": None},
             "precipitation": {"cells": 9, "passes": 0, "lowest": .75}},
    "hkor": {"pressure": {"cells": 4, "passes": 1, "lowest": None}, "height": {"cells": 4, "passes": 1, "lowest": None},
             "temperature": {"cells": 4, "passes": 1, "lowest": None}, "vorticity": {"cells": 5, "passes": 1, "lowest": None},
             "wind": {"cells": 5, "passes": 1, "lowest": None}, "precipitation": {"cells": 4, "passes": 0, "lowest": .5}},
}


# The Korea map carries about 1.2 times KMA's letters (user, 2026-12-31). The finer a model's field, the wider its window:
# cells for pressure and height, and for temperature; the other models keep the 4 cells of WINDOW_RULES. Where a field would
# still get more than limit letters, highs and lows together, its window grows a cell at a time until it does not.
# Counted against KMA's ECMWF charts of 2026122400, 2026122800 and 2026123012, +24 to +240 h.
KOREA_LETTERS_CUTOVER = "2026123106"
KOREA_LETTERS_LIMIT = 8
KOREA_WINDOW_CELLS = {"gfs": (5, 4), "aigfs": (6, 5), "aifs": (3, 2)}


def window_rule(domain, kind, cycle, profile=PUBLIC_PROFILE, model=None):
    """The window rule of a field, or None where the older rules below stay in use."""
    if profile != PUBLIC_PROFILE or cycle is None or cycle < WINDOW_RULES_CUTOVER:
        return None
    rule = WINDOW_RULES[domain].get(kind)
    if domain == "hkor" and kind in ("pressure", "height", "temperature") and cycle >= KOREA_LETTERS_CUTOVER:
        cells = KOREA_WINDOW_CELLS.get(model, (rule["cells"],)*2)[kind == "temperature"]
        return {**rule, "cells": cells, "limit": KOREA_LETTERS_LIMIT}
    return rule


def kma_center_rule(domain, kind):
    return KMA_CENTER_RULES[domain][kind]


def kma_numeric_rule(domain, kind, look=False):
    rule = KMA_NUMERIC_RULES[domain][kind]
    # KMA's Korea vorticity values have no lower limit.
    return {**rule, "minimum": 0} if look and (domain, kind) == ("hkor", "vorticity") else rule


def numeric_extrema_parameters(domain, kind, model_id=None):
    korea = domain == "hkor"
    if model_id in {"gfs","icon"}:
        return {
            "precipitation":{"radius":130 if korea else 260,"prominence":.2 if korea else .4,"minimum":1},
            "wind":{"radius":200 if korea else 450,"prominence":2.5 if korea else 4,"minimum":0},
            "vorticity":{"radius":220 if korea else 500,"prominence":1.2 if korea else 2,"minimum":4 if korea else 5},
        }[kind]
    if model_id=="ukmo":
        return {
            "precipitation":{"radius":140 if korea else 260,"prominence":.35 if korea else .6,"minimum":1},
            "wind":{"radius":200 if korea else 450,"prominence":2.5 if korea else 4,"minimum":0},
            "vorticity":{"radius":220 if korea else 600,"prominence":1.5 if korea else 3,"minimum":4 if korea else 5},
        }[kind]
    if kind == "precipitation":
        return {"radius": 90 if korea else 180, "prominence": .075 if korea else .2, "minimum": 1}
    if kind == "wind":
        return {"radius": 150 if korea else 350, "prominence": 1.5 if korea else 2.5, "minimum": 0}
    if model_id=="cmc" and kind == "vorticity":
        return {"radius": 150 if korea else 300, "prominence": .8 if korea else 1.5,
                "minimum": 3 if korea else 4}
    return {"radius": 125 if korea else 250, "prominence": .5 if korea else 1, "minimum": 2}


def stream_isotach_levels(domain, level):
    if level in (200, 300):
        return tuple(range(50, 251, 25))
    return tuple(range(5, 251, 5)) if domain == "hkor" else tuple(range(25, 251, 25))


def stream_isotach_bold_levels(levels, level):
    """Heavier isotachs, as on KMA's stream charts: from the shading threshold, 25, 50, 75 kt
    below 500hPa with four thin 5 kt lines between them, and 50, 150, 250 kt aloft."""
    start, step = (50, 100) if level in (200, 300) else (25, 25)
    return tuple(value for value in levels if value >= start and (value-start) % step == 0)


def stream_shading(level):
    return (ISOTACH_LEVELS, STREAM_UPPER_COLORS) if level in (200,300) else (tuple(range(25,76,5)), STREAM_LOWER_COLORS)


def precipitation_edge_levels(maximum,threshold):
    upper=max(100,int(maximum//20)*20)
    return (threshold,*range(20,upper+1,20))


def upper_level(cycle):
    return 200 if 5 <= int(cycle[4:6]) <= 10 else 300


def seasonal_products(products,cycle):
    selected=upper_level(cycle)
    return tuple(product for product in products if product not in {"gph200","gph300","wnd200","wnd300"}
                 or product in {f"gph{selected}",f"wnd{selected}"})


# Bold-line anchors that match KMA's KIM global charts (every 4th contour), checked on
# 2026111900 KIM images for both maps. Used from the KMA-style cutover.
KIM_HEIGHT_ANCHORS = {700: 3000, 850: 1500, 925: 810}


def contour_steps(domain, level, profile=None, kma=False, refine=False, look=False):
    korea = domain == "hkor"
    height = (30 if korea else 60) if level == 500 else (60 if level in (200, 300) else 30)
    steps = {"height": height,
            "height_label": (120 if level in (200, 300) else height) if korea else 120,
            "height_major": (height*4 if level == 500 else height*2) if korea else 120,
            "height_anchor": 60 if not korea and level == 500 else 0,
            "temperature_major": 6 if level == 500 else (4 if korea and level in (700, 850, 925) else None),
            "temperature": 1 if korea else 3, "theta_e": 3 if korea else 6,
            "height_color": KMA_BLUE if korea else KMA_BLACK}
    if profile == PUBLIC_PROFILE and level in (200, 300, 500):
        steps.update(height_major=240, height_anchor=5580 if level == 500 else 9120,
                     temperature_major=12, temperature_anchor=0 if level == 500 else -48)
    if profile == PUBLIC_PROFILE and not korea:
        if level == 500:
            steps.update(temperature_label=6)
        elif level in (700,850,925):
            steps.update(theta_anchor=333,theta_label=12)
    if profile == PUBLIC_PROFILE and korea:
        if level in (200,300):
            steps.update(temperature_major=4,temperature_anchor=-40)
        elif level==500:
            steps.update(height_major=60,height_anchor=5580,temperature_major=2,temperature_anchor=0)
        elif level in (700,850,925):
            steps.update(height_major=120,height_anchor={700:3060,850:1500,925:810}[level])
    if profile == PUBLIC_PROFILE and refine and not korea and level in (200, 300):
        # KMA KIM Asia 200/300 hPa: heights every 120 gpm, bold every 4th (8640, 9120, 9600 ...),
        # numbered every 240 gpm (8640, 8880, 9120 ...).
        steps.update(height=120, height_major=480, height_label=240, height_anchor=9120)
    if profile == PUBLIC_PROFILE and kma:
        if level in KIM_HEIGHT_ANCHORS:
            # Asia used anchor 0 (bold 1440/1560 m at 850 hPa) and Korea 3060 m at 700 hPa.
            steps.update(height_major=steps["height"]*4,height_anchor=KIM_HEIGHT_ANCHORS[level])
        elif level==500 and korea:
            # KIM Korea 500 hPa: 30 m contours bold every 120 m from 5580 m; isotherms bold every 4 C.
            steps.update(height_major=120,temperature_major=4,temperature_anchor=0)
            if look:        # KIM 2026122700: bold every 60 m and 2 C
                steps.update(height_major=60,height_anchor=5580,temperature_major=2)
    return steps
