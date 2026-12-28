"""Isentropic charts: potential vorticity, pressure and wind on a potential temperature surface.

ECMWF 00/12 UTC, Korea map only, from the APIHUB 0.1 deg Asia files (user, 12-24; ``policy.isentropic_products``)
or, for ``policy.ECMWF_OPEN_CYCLES``, the open data's 0.1 deg files, which lack 950, 900 and 800 hPa.
The ingest cuts the inputs once per lead (``stage_fields``) and the chart runs draw them
(``producer.produce_isentropic``). PV is computed on the pressure levels
(``-g[(f + zeta) dtheta/dp - dv/dp dtheta/dx + du/dp dtheta/dy]``) and interpolated in ln p to the
highest crossing of the surface. Where the surface lies below the model's ground it is left out (white,
as on KMA's charts).
"""
import os
from pathlib import Path
import time

import eccodes
import numpy as np

from . import policy

EARTH_RADIUS, OMEGA, GRAVITY, KAPPA = 6371229., 7.292115e-5, 9.80665, 287.04/1004.64
BOX = (28., 46., 114., 139.)     # south, north, west, east: the Korea map with a margin
TOP_HPA = 150
SOURCE_NOTE = "Data sourced from ECMWF (CC BY 4.0)"
KNOT = .514444
PRESSURE_SMOOTH_KM = 25
BARB_COLOR = "#8b0000"
# Pressure contours by surface (lowest theta: line step, bold step, label step in hPa). The upper surfaces are
# nearly level, so KMA draws them more closely; read off its KIM charts (265-300 K and 345 K).
CONTOURS = ((330, (4, 16, 8)), (315, (10, 40, 20)), (0, (20, 80, 40)))
# KIM charts of 2026122700: 320 K still has the wider step.
KIM_LOOK_CONTOURS = ((330, (4, 16, 8)), (325, (10, 40, 20)), (0, (20, 80, 40)))
KIM_LOOK_CANVAS = (648, 735)
# H and L: highest and lowest pressure within the radius, standing out by this share of the line step.
CENTER_RADIUS_KM, CENTER_PROMINENCE, CENTER_SPACING_KM, CENTER_LIMIT = 110, .3, 200, 5
PV_LEVELS = np.arange(0, 10.01, .5)
# Colour bar pixels of KMA's KIM isentropic chart, low to high.
PV_COLORS = ("#e5e5ff", "#ccccff", "#b2b2ff", "#7f7fff", "#ccff7f", "#99ff66", "#66f24c", "#33e533", "#ffffcd", "#ffff9b",
             "#eeef6a", "#e5e54b", "#ffe599", "#ffcc7f", "#f2b266", "#e5994c", "#ff804c", "#ff4c33", "#ee1818", "#b20000")


def read(path, box=BOX, top=TOP_HPA):
    """Latitudes (south first), longitudes, {t|u|v: {hPa: field}} and surface pressure (Pa), cut to ``box``."""
    fields, surface = {}, None
    with open(path, "rb") as stream:
        while (handle := eccodes.codes_grib_new_from_file(stream)) is not None:
            try:
                def get(name):
                    return eccodes.codes_get(handle, name)
                name, level = get("shortName"), get("level")
                upper = get("typeOfLevel") == "isobaricInhPa" and name in ("t", "u", "v") and level >= top
                if not upper and name != "sp":
                    continue
                columns, rows = get("Ni"), get("Nj")
                latitude = np.linspace(get("latitudeOfFirstGridPointInDegrees"), get("latitudeOfLastGridPointInDegrees"), rows)
                longitude = (get("longitudeOfFirstGridPointInDegrees")+get("iDirectionIncrementInDegrees")*np.arange(columns)) % 360
                j = np.flatnonzero((latitude >= box[0]-1e-6) & (latitude <= box[1]+1e-6))
                i = np.flatnonzero((longitude >= box[2]-1e-6) & (longitude <= box[3]+1e-6))
                if latitude[0] > latitude[-1]:
                    j = j[::-1]
                value = eccodes.codes_get_values(handle).reshape(rows, columns)[np.ix_(j, i)]
                axes = latitude[j], longitude[i]
                if upper:
                    fields.setdefault(name, {})[level] = value
                else:
                    surface = value
            finally:
                eccodes.codes_release(handle)
    if surface is None or set(fields) != {"t", "u", "v"}:
        raise ValueError("Isentropic inputs are incomplete")
    return *axes, fields, surface


def stage_fields(path):
    """The inputs of ``on_surface`` from one APIHUB Asia file, as the ingest stages them (ecmwf_stage.pack)."""
    from .sources import Decoded
    latitude, longitude, fields, surface = read(path)
    flat = {"sp": surface, **{f"{name}{level}": value for name, levels in fields.items() for level, value in levels.items()}}
    return {key: Decoded(np.asarray(value, np.float32), latitude, longitude, {}) for key, value in flat.items()}


OPEN_LEVELS = (1000, 925, 850, 700, 600, 500, 400, 300, 250, 200, 150)


def open_fields(cycle, hour, root):
    """``stage_fields`` from the open data's 0.1 deg files; NotReady until they are out."""
    from . import apihub_ecmwf
    from .sources import HttpCache, NotReady, Provider
    if apihub_ecmwf.age(cycle) < apihub_ecmwf.FINE_AFTER:
        raise NotReady(f"ECMWF 0.1 deg open data of {cycle} is not out yet")
    names = {f"{family}_{level}": f"{name}{level}" for level in OPEN_LEVELS
             for family, name in (("temperature", "t"), ("wind_u", "u"), ("wind_v", "v"))}
    names["surface_pressure"] = "sp"
    client = HttpCache(Path(root)/"grib-cache", deadline=time.monotonic()+180)
    client.context = {"model": "ecmwf", "cycle": cycle, "hour": hour}
    fields = Provider("ecmwf", client, apihub=False).ecmwf_fine(cycle, hour, set(names))
    if set(fields) != set(names):
        raise NotReady(f"ECMWF 0.1 deg open data of {cycle} +{hour}h lacks {sorted(set(names)-set(fields))[:3]}")
    return {names[key]: apihub_ecmwf.on_grid(field, "asia") for key, field in fields.items()}


def unstage(decoded):
    """The ``on_surface`` inputs back from staged fields."""
    fields = {"t": {}, "u": {}, "v": {}}
    for key, field in decoded.items():
        if key != "sp":
            fields[key[0]][int(key[1:])] = field.values.astype(np.float64)
    return decoded["sp"].latitude, decoded["sp"].longitude, fields, decoded["sp"].values


def staged_inputs(cycle, hour, root):
    """The staged inputs of a lead, kept in its workspace; NotReady until the ingest has staged them. They are
    never downloaded here: the file is 68 MB, and the ingest fetches a missing one again. A cycle without an
    ingest (``policy.ECMWF_OPEN_CYCLES``) reads the open data instead."""
    from . import ecmwf_stage, r2
    from .sources import NotReady
    kept = Path(root) / f"isentropic-{cycle}-{hour:03}.npz"
    if not kept.exists():
        if cycle in policy.ECMWF_OPEN_CYCLES:
            blob = ecmwf_stage.pack(open_fields(cycle, hour, root), cycle, hour)
        else:
            blob = ecmwf_stage.public_get(r2.PUBLIC_BASE)(ecmwf_stage.lead_key("isen", cycle, hour))
        if not blob:
            raise NotReady(f"ECMWF isentropic inputs of {cycle} +{hour}h are not staged")
        ecmwf_stage.unpack(blob, cycle, hour)
        temporary = kept.with_suffix(f".{os.getpid()}.tmp")
        kept.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_bytes(blob)
        temporary.replace(kept)
    return unstage(ecmwf_stage.unpack(kept.read_bytes(), cycle, hour))


def on_surface(latitude, longitude, fields, surface_pressure, theta):
    """Pressure (hPa), PV (PVU) and wind (m/s) on ``theta``; ``valid`` is False where it is below ground."""
    levels = sorted(set(fields["t"]) & set(fields["u"]) & set(fields["v"]))      # top first
    pressure = np.array(levels, float)*100
    column = pressure[:, None, None]
    temperature, u, v = (np.stack([fields[name][level] for level in levels]) for name in "tuv")
    potential = temperature*(1e5/column)**KAPPA
    phi, lam = np.deg2rad(latitude), np.deg2rad(longitude)
    cosine = np.cos(phi)[:, None]
    def ddx(value):
        return np.gradient(value, lam, axis=-1)/(EARTH_RADIUS*cosine)
    def ddy(value):
        return np.gradient(value, phi, axis=-2)/EARTH_RADIUS
    log_pressure = np.log(pressure)
    def ddp(value):
        return np.gradient(value, log_pressure, axis=0)/column
    absolute = 2*OMEGA*np.sin(phi)[:, None]+ddx(v)-ddy(u*cosine)/cosine
    pv = -GRAVITY*(absolute*ddp(potential)-ddp(v)*ddx(potential)+ddp(u)*ddy(potential))*1e6
    below = potential <= theta
    lower = np.argmax(below, axis=0)
    found = below.any(axis=0) & (lower > 0)
    lower = np.maximum(lower, 1)
    rows, columns = np.indices(lower.shape)
    upper_theta, lower_theta = potential[lower-1, rows, columns], potential[lower, rows, columns]
    with np.errstate(divide="ignore", invalid="ignore"):
        weight = (theta-upper_theta)/(lower_theta-upper_theta)
    def at(value):
        return np.where(found, value[lower-1, rows, columns]*(1-weight)+value[lower, rows, columns]*weight, np.nan)
    surface = np.where(found, np.exp(log_pressure[lower-1]*(1-weight)+log_pressure[lower]*weight), np.nan)
    valid = found & (surface <= surface_pressure)
    return {"latitude": latitude, "longitude": longitude, "pressure": surface/100, "pv": at(pv), "u": at(u), "v": at(v),
            "valid": valid}


def contour_steps(theta, look=False):
    return next(steps for lowest, steps in (KIM_LOOK_CONTOURS if look else CONTOURS) if theta >= lowest)


def centers(field, pressure, step, high):
    """Pressure centres on the surface, strongest first: (strength, row, column, hPa)."""
    from . import plotter as P
    found = P.extrema_candidates(pressure, field["latitude"], field["longitude"], CENTER_RADIUS_KM, CENTER_PROMINENCE*step,
                                 high, field["valid"])
    return P.spaced_centers(found, field["latitude"], field["longitude"], CENTER_SPACING_KM, CENTER_LIMIT)


def draw(field, theta, cycle, *arguments, **options):
    """One Korea chart; see ``draw_chart``."""
    from .plotter import PUBLIC_PROFILE, chart_settings
    with chart_settings(cycle, PUBLIC_PROFILE):
        return draw_chart(field, theta, cycle, *arguments, **options)


def draw_chart(field, theta, cycle, hour, model_name, source_note, *, scale=1):
    """One Korea chart (RGB image), ``scale`` times the size of the public charts."""
    from . import kim_map, plotter as P, chart_style as S
    from .dates import parse_cycle
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    from matplotlib import pyplot as plt
    from matplotlib.cm import ScalarMappable
    from matplotlib.colors import BoundaryNorm, ListedColormap
    from matplotlib.lines import Line2D
    from matplotlib.patheffects import withStroke
    from matplotlib.ticker import FixedLocator
    from PIL import Image
    from scipy.interpolate import RegularGridInterpolator    # not installed where the ingest runs
    from scipy.ndimage import gaussian_filter
    look, spec = S.kim_look_enabled(cycle), S.map_spec("hkor", cycle, S.PUBLIC_PROFILE)
    layout = {**S.kim_layout("hkor", "ept850", look=True), "canvas": KIM_LOOK_CANVAS} if look else S.kim_layout("hkor", "gph500")
    pixel = 72/layout["dpi"]        # points per canvas pixel
    shore = S.KIM_LOOK_COASTS["hkor"]["shore"]*pixel if look else .5
    canvas, plate, projection = layout["canvas"], ccrs.PlateCarree(), P.map_projection(spec)
    dpi = 160*scale
    figure = plt.figure(figsize=tuple(round(size*dpi/layout["dpi"])/dpi for size in canvas), dpi=dpi)
    def axes_box(box):
        left, top, right, bottom = box
        return left/canvas[0], 1-bottom/canvas[1], (right-left)/canvas[0], (bottom-top)/canvas[1]
    ax = figure.add_axes(axes_box(layout["frame"]), projection=projection)
    ax.set_xlim(*spec["xlim"])
    ax.set_ylim(*spec["ylim"])
    ax.set_aspect("auto")
    ax.set_facecolor("white")
    def line_feature(category, name, resolution):
        ax.add_feature(cfeature.NaturalEarthFeature(category, name, resolution, edgecolor="black", facecolor="none"),
                       linewidth=shore, zorder=4)
    line_feature("physical", "coastline", "10m")
    line_feature("cultural", "admin_0_boundary_lines_land", "50m")
    ax.add_geometries(P.korean_admin_boundaries(), crs=plate, edgecolor="black", facecolor="none",
                      linewidth=shore if look else .45, zorder=4.2)
    sides = {"top": "x", "bottom": "x", "left": "y", "right": "y"}
    grid = ax.gridlines(crs=plate, draw_labels=False if look else sides, linewidth=S.GRID_WIDTH,
                        color=S.GRID_COLOR, linestyle=S.KIM_LOOK_GRID_DASHES if look else S.GRID_DASHES, x_inline=False, y_inline=False)
    grid.xlocator, grid.ylocator = FixedLocator(np.arange(100, 160, 5)), FixedLocator(np.arange(20, 60, 5))
    grid.xpadding = grid.ypadding = -3
    grid.rotate_labels = False
    grid.xlabel_style = grid.ylabel_style = {"size": 6.7, "color": "#555555"}
    if look:
        for spine in ax.spines.values():
            spine.set_snap(False)
            spine.set_zorder(50)
            spine.set_color(S.KIM_LOOK_FRAME)
            spine.set_linewidth(pixel)
        kim_map.draw_edge_names(figure, projection, spec, layout, step=5, size=S.KIM_LOOK_EDGE_NAMES["hkor"], above=ax.get_zorder())

    marks = S.KIM_LOOK_MARKS["hkor"]
    latitude, longitude, valid = field["latitude"], field["longitude"], field["valid"]
    points = projection.transform_points(plate, *np.meshgrid(longitude, latitude))
    x, y = points[..., 0], points[..., 1]
    # Negative PV is white, as on KMA's chart, and so is the ground.
    ax.contourf(x, y, np.ma.masked_where(~valid, np.clip(field["pv"], -1, 9.999)), levels=[-2, *PV_LEVELS],
                colors=["white", *PV_COLORS], zorder=1)
    sigma = P.contour_sigma(latitude, longitude, PRESSURE_SMOOTH_KM, spec["center"][1])
    share = np.maximum(gaussian_filter(valid.astype(float), sigma), 1e-6)
    pressure = gaussian_filter(np.where(valid, field["pressure"], 0), sigma)/share
    if valid.any():
        step, thick, labelled = contour_steps(theta, look)
        weights = {name: width*pixel for name, width in S.KIM_LOOK_CONTOURS["hkor_light"].items()} if look else {"thick": 1.2, "thin": .55}
        shown = np.ma.masked_where(~valid, pressure)
        lines = ax.contour(x, y, shown, levels=range(100, 1100, step), colors="black", zorder=5,
                           linewidths=[weights["thick" if level % thick == 0 else "thin"] for level in range(100, 1100, step)])
        if look:
            fits = lines.print_label
            lines.print_label = lambda line, width: fits(line, width) and S.roomy(line, figure.dpi/layout["dpi"])
        ax.clabel(lines, [level for level in lines.levels if level % labelled == 0], fmt="%.0f",
                  fontsize=marks["contour"]*pixel if look else 8.5,
                  inline=True, inline_spacing=2)

    row_degrees, column_degrees = S.barb_spacing("hkor", cycle)
    metres = np.pi*spec["radius"]/180
    steps = column_degrees*metres*np.cos(np.deg2rad(spec["center"][1])), row_degrees*metres
    gx, gy = np.meshgrid(*(np.arange(np.ceil(low/step)*step, high, step)
                           for (low, high), step in zip((spec["xlim"], spec["ylim"]), steps)))
    places = plate.transform_points(projection, gx.ravel(), gy.ravel())
    u, v = (RegularGridInterpolator((latitude, longitude), np.where(valid, field[name], np.nan),
                                    bounds_error=False)(places[:, 1::-1])/KNOT for name in "uv")
    shown = np.isfinite(u) & np.isfinite(v)
    ax.barbs(places[shown, 0], places[shown, 1], u[shown], v[shown], transform=plate, length=S.BARB_LENGTH["hkor"],
             linewidth=S.BARB_WIDTH, color=BARB_COLOR, zorder=6, sizes=S.BARB_SIZES)

    # The mark, letter and value of plotter's centers (its fs() is 1.25 on the Korea map), in the MSLP chart's colours.
    halo = [withStroke(linewidth=1.2, foreground=(1, 1, 1, .7))]
    for letter, color, high in (("H", "blue", True), ("L", "red", False)):
        for _, j, i, value in centers(field, pressure, contour_steps(theta, look)[0], high):
            if spec["xlim"][0] < x[j, i] < spec["xlim"][1] and spec["ylim"][0] < y[j, i] < spec["ylim"][1]:
                if look:
                    for size, face, edge in ((marks["ring"], "none", .5), (marks["dot"], color, 0)):
                        ax.add_artist(Line2D([x[j, i]], [y[j, i]], color=color, marker="o", markersize=size*pixel,
                                             markerfacecolor=face, markeredgewidth=edge*pixel, zorder=9))
                    for text, offset, size, family in ((letter, marks["mark_up"], marks["mark"], S.KMA_SERIF),
                                                       (f"{value:.0f}", -marks["value_down"], marks["value"], S.KIM_LOOK_SANS)):
                        ax.annotate(text, (x[j, i], y[j, i]), xytext=(0, offset*pixel), textcoords="offset points", color=color,
                                    family=family, fontsize=size*pixel, ha="center", va="baseline", zorder=9,
                                    annotation_clip=False, clip_on=True).set_clip_box(ax.bbox)
                    continue
                for marker, size in (("o", S.CENTER_MARKER_SIZE), ("x", S.CENTER_MARKER_SIZE*.7)):
                    ax.add_artist(Line2D([x[j, i]], [y[j, i]], color=color, marker=marker, markersize=size, markerfacecolor="none",
                                         markeredgewidth=S.CENTER_MARKER_WIDTH, zorder=9))
                for text, offset, size, side in ((letter, 5, 10.5, "bottom"), (f"{value:.0f}", -5, 8.7, "top")):
                    ax.annotate(text, (x[j, i], y[j, i]), xytext=(0, offset), textcoords="offset points", color=color,
                                fontsize=size*1.25, ha="center", va=side, zorder=9, annotation_clip=False,
                                path_effects=halo, clip_on=True).set_clip_path(ax.patch)

    bar_axes = figure.add_axes(axes_box(layout["bar"]))
    colors = ScalarMappable(BoundaryNorm(PV_LEVELS, len(PV_COLORS)), ListedColormap(PV_COLORS))
    bar = figure.colorbar(colors, cax=bar_axes, ticks=PV_LEVELS, drawedges=True)
    bar.dividers.set_linewidth(pixel if look else .4)
    bar.outline.set_linewidth(pixel if look else .4)
    if look:
        bar.dividers.set_color(S.KIM_LOOK_DIVIDER)
        bar.outline.set_edgecolor(S.KIM_LOOK_FRAME)
    bar_axes.tick_params(length=0, pad=pixel if look else 1.5)
    bar_axes.set_yticks(PV_LEVELS, [f"{level:.1f}" if look or level < 10 else "10" for level in PV_LEVELS],
                        size=S.KIM_TYPE["hkor"]["bar"]*pixel if look else 7.2, weight="bold",
                        family=P.KMA_SERIF)
    style = (S.KIM_LOOK_TYPE if look else S.KIM_TYPE)["hkor"]
    for text, part, color in ((model_name, "model", "#0000ff"),
                              (f"PV and Pressure at Isentropic Field ({theta} K)", "title", "black")):
        P.kma_text(figure, canvas, text, style[part], P.KMA_SERIF, weight="bold", x=style[part]["x"],
                   baseline=style[part]["baseline"], color=color, gid=part, limit=canvas[0]-2)
    (P.kim_time_footer if look else P.kma_time_footer)(figure, canvas, style, parse_cycle(cycle), hour)
    for place, align, text in ((.01, "left", "Plotted by WooJin Kim\n"+source_note), (.99, "right", "Chart style inspired by KMA")):
        ax.text(place, .008, text, transform=ax.transAxes, fontsize=5.9, family="DejaVu Sans", color="#333333", ha=align, va="bottom", zorder=10,
                bbox={"facecolor": "white", "edgecolor": "none", "alpha": .65, "pad": 1})
    figure.canvas.draw()
    image = Image.fromarray(np.asarray(figure.canvas.buffer_rgba())).convert("RGB")
    plt.close(figure)
    size = canvas[0]*scale, canvas[1]*scale
    image = image if image.size == size else image.resize(size, Image.Resampling.LANCZOS)
    image.info["legends"] = [S.legend_box(layout, scale)]
    return image


def samples(files, cycle, leads, thetas, folder, emit):
    """ECMWF 0.1 deg charts from the APIHUB Asia files, one download at a time (``files``: KmaEcmwfFiles)."""
    os.makedirs(folder, exist_ok=True)
    failed = 0
    for lead in leads:
        started = time.monotonic()
        try:
            path = files.get(cycle, lead)
            try:
                inputs = read(path)
            finally:
                os.unlink(path)
            for theta in thetas:
                field = on_surface(*inputs, theta)
                image = draw(field, theta, cycle, lead, policy.chart_title("ecmwf", cycle, field["latitude"]), SOURCE_NOTE, scale=2)
                image.save(os.path.join(folder, f"ecmw1_korea_isen_{theta}K_s{lead:03}_{cycle}.png"))
            emit({"event": "isentropic_lead", "cycle": cycle, "lead": lead, "levels": len(inputs[2]["t"]),
                  "seconds": round(time.monotonic()-started, 1)})
        except Exception as error:      # one lead's failure leaves the others; the message never holds the URL
            failed += 1
            emit({"event": "isentropic_failed", "cycle": cycle, "lead": lead, "error": type(error).__name__,
                  "message": str(error)[:160] if type(error).__module__.startswith("public_charts") else ""})
    return failed
