"""Isentropic charts: potential vorticity, pressure and wind on a potential temperature surface.

Samples only (user, 12-24): not part of the chart products. PV is computed on the pressure levels
(``-g[(f + zeta) dtheta/dp - dv/dp dtheta/dx + du/dp dtheta/dy]``) and interpolated in ln p to the
highest crossing of the surface. Where the surface lies below the model's ground it is left out (gray).
"""
import os
import time

import eccodes
import numpy as np
from scipy.interpolate import RegularGridInterpolator
from scipy.ndimage import gaussian_filter, maximum_filter, minimum_filter

EARTH_RADIUS, OMEGA, GRAVITY, KAPPA = 6371229., 7.292115e-5, 9.80665, 287.04/1004.64
BOX = (28., 46., 114., 139.)     # south, north, west, east: the Korea map with a margin
TOP_HPA = 150
KNOT = .514444
PRESSURE_SMOOTH_KM = 25
CENTER_DEGREES = 1.6
GROUND_COLOR = "#d4d4d4"
BARB_COLOR = "#8b0000"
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


def draw(field, theta, cycle, hour, model_name, source_note, target, *, scale=2):
    """One Korea chart as PNG, ``scale`` times the size of the public charts."""
    from . import plotter as P, chart_style as S
    from .dates import parse_cycle
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    from matplotlib import pyplot as plt
    from matplotlib.cm import ScalarMappable
    from matplotlib.colors import BoundaryNorm, ListedColormap
    from matplotlib.ticker import FixedLocator
    from PIL import Image
    spec, layout = S.map_spec("hkor", cycle, S.PUBLIC_PROFILE), S.kim_layout("hkor", "gph500")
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
    ax.set_facecolor(GROUND_COLOR)
    def line_feature(category, name, resolution):
        ax.add_feature(cfeature.NaturalEarthFeature(category, name, resolution, edgecolor="black", facecolor="none"),
                       linewidth=.5, zorder=4)
    line_feature("physical", "coastline", "10m")
    line_feature("cultural", "admin_0_boundary_lines_land", "50m")
    ax.add_geometries(P.korean_admin_boundaries(), crs=plate, edgecolor="black", facecolor="none", linewidth=.45, zorder=4.2)
    grid = ax.gridlines(crs=plate, draw_labels={"top": "x", "bottom": "x", "left": "y", "right": "y"}, linewidth=S.GRID_WIDTH,
                        color=S.GRID_COLOR, linestyle=S.GRID_DASHES, x_inline=False, y_inline=False)
    grid.xlocator, grid.ylocator = FixedLocator(np.arange(100, 160, 5)), FixedLocator(np.arange(20, 60, 5))
    grid.xpadding = grid.ypadding = -3
    grid.rotate_labels = False
    grid.xlabel_style = grid.ylabel_style = {"size": 6.7, "color": "#555555"}

    latitude, longitude, valid = field["latitude"], field["longitude"], field["valid"]
    points = projection.transform_points(plate, *np.meshgrid(longitude, latitude))
    x, y = points[..., 0], points[..., 1]
    # Negative PV is white, as on KMA's chart; below ground the gray background shows.
    ax.contourf(x, y, np.ma.masked_where(~valid, np.clip(field["pv"], -1, 9.999)), levels=[-2, *PV_LEVELS],
                colors=["white", *PV_COLORS], zorder=1)
    sigma = P.contour_sigma(latitude, longitude, PRESSURE_SMOOTH_KM, spec["center"][1])
    share = np.maximum(gaussian_filter(valid.astype(float), sigma), 1e-6)
    pressure = gaussian_filter(np.where(valid, field["pressure"], 0), sigma)/share
    if valid.any():
        for bold in (False, True):
            levels = [level for level in range(100, 1100, 20) if (level % 80 == 0) == bold]
            lines = ax.contour(x, y, np.ma.masked_where(~valid, pressure), levels=levels, colors="black",
                               linewidths=1.1 if bold else .55, zorder=5)
            ax.clabel(lines, fmt="%.0f", fontsize=8.5, inline=True, inline_spacing=2)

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

    reach = 2*round(CENTER_DEGREES/abs(latitude[1]-latitude[0]))+1
    for letter, color, extreme, outside in (("H", "#0000cd", maximum_filter, -np.inf), ("L", "red", minimum_filter, np.inf)):
        value = np.where(valid, pressure, outside)
        for j, i in zip(*np.nonzero((value == extreme(value, reach)) & valid)):
            across = (x[j, i]-spec["xlim"][0])/np.ptp(spec["xlim"])
            along = (y[j, i]-spec["ylim"][0])/np.ptp(spec["ylim"])
            if not (.03 < across < .97 and .06 < along < .96) or not valid[max(j-3, 0):j+4, max(i-3, 0):i+4].all():
                continue
            ax.text(x[j, i], y[j, i], letter, color=color, fontsize=11, family=P.KMA_SERIF, ha="center", va="bottom", zorder=8)
            ax.text(x[j, i], y[j, i], f"{pressure[j, i]:.0f}", color=color, fontsize=9.5, ha="center", va="top", zorder=8)

    bar_axes = figure.add_axes(axes_box(layout["bar"]))
    colors = ScalarMappable(BoundaryNorm(PV_LEVELS, len(PV_COLORS)), ListedColormap(PV_COLORS))
    bar = figure.colorbar(colors, cax=bar_axes, ticks=PV_LEVELS, drawedges=True)
    bar.dividers.set_linewidth(.4)
    bar.outline.set_linewidth(.4)
    bar_axes.tick_params(length=0, pad=1.5)
    bar_axes.set_yticks(PV_LEVELS, [f"{level:.1f}" if level < 10 else "10" for level in PV_LEVELS], size=7.2, weight="bold",
                        family=P.KMA_SERIF)
    style = S.KIM_TYPE["hkor"]
    for text, part, color in ((model_name, "model", "#0000ff"),
                              (f"PV(PVU) and Pressure(hPa) at Isentropic Surface ({theta} K)", "title", "black")):
        P.kma_text(figure, canvas, text, style[part], P.KMA_SERIF, weight="bold", x=style[part]["x"],
                   baseline=style[part]["baseline"], color=color, gid=part, limit=canvas[0]-2)
    P.kma_time_footer(figure, canvas, style, parse_cycle(cycle), hour)
    for place, align, text in ((.01, "left", "Plotted by WooJin Kim\n"+source_note), (.99, "right", "Chart style inspired by KMA")):
        ax.text(place, .008, text, transform=ax.transAxes, fontsize=5.9, color="#333333", ha=align, va="bottom", zorder=10,
                bbox={"facecolor": "white", "edgecolor": "none", "alpha": .65, "pad": 1})
    figure.canvas.draw()
    image = Image.fromarray(np.asarray(figure.canvas.buffer_rgba())).convert("RGB")
    plt.close(figure)
    image.resize((canvas[0]*scale, canvas[1]*scale), Image.Resampling.LANCZOS).save(target)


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
                draw(field, theta, cycle, lead, "ECMWF IFS 0.1\u00b0 (TCo1279 L137)", "Data sourced from ECMWF (CC BY 4.0)",
                     os.path.join(folder, f"ecmw1_hkor_isen{theta}_s{lead:03}_{cycle}.png"))
            emit({"event": "isentropic_lead", "cycle": cycle, "lead": lead, "levels": len(inputs[2]["t"]),
                  "seconds": round(time.monotonic()-started, 1)})
        except Exception as error:      # one lead's failure leaves the others; the message never holds the URL
            failed += 1
            emit({"event": "isentropic_failed", "cycle": cycle, "lead": lead, "error": type(error).__name__,
                  "message": str(error)[:160] if type(error).__module__.startswith("public_charts") else ""})
    return failed
