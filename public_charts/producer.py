"""Render one ready lead, publishing completed products without waiting for rain."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import gc
import json
import time

import numpy as np
from PIL import Image

from . import policy
from .apihub_ecmwf import stage_only
from .chart_style import KIM_LAYOUT_COLORS, PUBLIC_PROFILE, STEADY_LEGEND_CUTOVER, kim_layout_enabled, kim_look_enabled, winter_composite_size
from .diagnostics import interpolate
from .extended_sources import GFS_PRODUCT_KEYS, ExtraFields, gfs_product_fields, gfs_winter_coarse, winter_fields
from .fast_paths import spread_colours
from .plotter import render
from .quality import closed_contour_predicate, display_fields
from .sources import MODELS, collect, accumulation_hours, korea_grid, NotReady

CUMULATIVE_WORK_BUDGET_SECONDS = 300
INPUT_WORK_BUDGET_SECONDS = 180


_FROZEN = False


def collect_garbage():
    """Free a drawn figure's reference cycles. What is alive after the first chart (libraries, map
    outlines) stays for the life of the process, so later passes skip it: ~0.1 s less per chart."""
    global _FROZEN
    gc.collect()
    if not _FROZEN:
        gc.freeze()
        _FROZEN = True


def crop(arrays, domain):
    if domain == "asia":
        return arrays
    if "coarse" in arrays:   # extended_sources.gfs_product_fields
        fine = {key: value for key, value in arrays.items() if key != "coarse"}
        return {**crop(fine, domain), "coarse": crop(arrays["coarse"], domain)}
    latitude, longitude = arrays["latitude"], arrays["longitude"]
    rows = np.flatnonzero((latitude >= 29) & (latitude <= 45))
    cols = np.flatnonzero((longitude >= 115) & (longitude <= 138))
    selected = {key: value[rows] if key == "latitude" else value[cols] if key == "longitude"
                else value[np.ix_(rows, cols)] for key, value in arrays.items()
                if key not in {"precipitation", "precipitation_latitude", "precipitation_longitude"}}
    if "precipitation" in arrays:
        rain_lat = arrays.get("precipitation_latitude", latitude)
        rain_lon = arrays.get("precipitation_longitude", longitude)
        yi = np.flatnonzero((rain_lat >= 29) & (rain_lat <= 45))
        xi = np.flatnonzero((rain_lon >= 115) & (rain_lon <= 138))
        selected["precipitation"] = arrays["precipitation"][np.ix_(yi, xi)]
        if "precipitation_latitude" in arrays:
            selected.update(precipitation_latitude=rain_lat[yi], precipitation_longitude=rain_lon[xi])
    return selected


def korea_fields(model, cycle, hour, root, base, *, include_precipitation=False, include_products=False,
                 upper_level=200, deadline=None):
    """The Korea map's fields: APIHUB ECMWF 00/12 UTC from the 0.1 deg asia file (no 0.25 deg value is
    interpolated onto it; user 12-21: Korea always at asia 0.1 deg), every other source cut from ``base``."""
    if korea_grid(model, cycle, root) is None:
        return crop(base, "hkor")
    arrays, _, _ = collect(model, cycle, hour, root, include_precipitation=include_precipitation and bool(hour),
                           upper_level=upper_level, deadline=deadline, include_products=include_products, grid="asia")
    if include_precipitation and not hour:
        arrays = {**arrays, "precipitation": np.zeros_like(arrays["pressure_msl"], dtype=np.float64)}
    return crop(arrays, "hkor")


def upper_level(cycle):
    return 300 if "gph300" in policy.products(cycle) else 200


def compose(frames, vertical, cycle=None):
    width, height = frames[0].size
    if any(frame.size != (width, height) for frame in frames):
        raise ValueError("Winter panel sizes differ")
    result = Image.new("RGB", (width, height * len(frames)) if vertical else (width * len(frames), height), "white")
    result.info["panels"] = len(frames)
    for index, frame in enumerate(frames):
        x, y = (0, index * height) if vertical else (index * width, 0)
        result.paste(frame, (x, y))
        result.info.setdefault("legends", []).extend(
            (left + x, top + y, right + x, bottom + y) for left, top, right, bottom in frame.info.get("legends", ()))
    # From the KIM layout cutover panels are drawn on KMA's 584x666 panel canvas, so three side by side
    # are KMA's 1752x666; earlier cycles keep their old resized composite.
    if cycle is not None and not kim_layout_enabled(cycle) and len(frames) == 3:
        return result.resize(winter_composite_size(vertical, cycle), Image.Resampling.LANCZOS)
    return result


PALETTE_COLORS = 256
PALETTE_FIXED = 128  # colours kept exactly: reserved ones first, then the most frequent
# Never more reserved colours than this, so anti-aliased edges keep at least 64 entries.
PALETTE_RESERVED_MAX = 192
PANEL_COMMON_COLORS = 24  # palette entries for the thin lines of the winter panels
HATCH_COLORS_MAX = 40  # palette entries for hatch lines, at most
HATCH_SHARE = .44  # of the hatch colour in the centre pixel of a hatch line, the same on every shade (hatching.py)
LEGEND_SOFT_COLORS = 32  # palette entries for the soft edges of the colour bars and their numbers
_RGB_KEY = np.array([65536, 256, 1], dtype=np.int64)


def _rgb(keys):
    return np.stack([(keys >> 16) & 255, (keys >> 8) & 255, keys & 255], 1)


def _style_keys(look=True):
    """Every #rrggbb colour of chart_style's tables: shading levels, legends, lines and labels (without ``look``,
    not those of KMA's KIM look)."""
    import re
    from . import chart_style
    found = set()
    def walk(value):
        if isinstance(value, str):
            if re.fullmatch(r"#[0-9a-fA-F]{6}", value):
                found.add(int(value[1:], 16))
        elif isinstance(value, (tuple, list, set, frozenset)):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
    for name, value in vars(chart_style).items():
        if name.isupper() and (look or not name.startswith("KIM_LOOK_")):
            walk(value)
    return np.array(sorted(found), dtype=np.int64)


STYLE_KEYS = _style_keys()
# Earlier cycles keep the palette they were published with.
PLAIN_STYLE_KEYS = _style_keys(look=False)
LEGACY_STYLE_KEYS = np.setdiff1d(PLAIN_STYLE_KEYS, [int(colour[1:], 16) for colour in KIM_LAYOUT_COLORS])


def style_keys(cycle=None):
    if cycle is None or kim_look_enabled(cycle):
        return STYLE_KEYS
    return PLAIN_STYLE_KEYS if kim_layout_enabled(cycle) else LEGACY_STYLE_KEYS


def _solid_keys(keys):
    """Colours that fill at least one 3x3 block: shading, legend boxes and map backgrounds."""
    centre = keys[1:-1, 1:-1]
    solid = np.ones(centre.shape, dtype=bool)
    height, width = keys.shape
    for dy in (0, 1, 2):
        for dx in (0, 1, 2):
            if (dy, dx) != (1, 1):
                solid &= keys[dy:height - 2 + dy, dx:width - 2 + dx] == centre
    return np.unique(centre[solid])


def _nearest(colours, palette):
    """Index of the palette colour nearest to each colour; the first one wins ties."""
    colours, palette = colours.astype(np.float32), palette.astype(np.float32)
    nearest = np.empty(len(colours), dtype=np.int64)
    palette_norm = (palette ** 2).sum(1)
    twice = 2 * palette.T
    for start in range(0, len(colours), 4096):
        # The squared distance without the colour's own norm, negated. Exact for 8-bit values in float32.
        closeness = colours[start:start + 4096] @ twice
        closeness -= palette_norm
        nearest[start:start + 4096] = closeness.argmax(1)
    return nearest


def legend_keys(boxes, reserved_keys):
    """The colours of the colour bars, from their pixels alone: ``boxes`` holds the RGB keys of each box.

    The bars are drawn alike in every lead time, so these are too. Designed and solid colours stay exact; the soft
    edges (~700-1500 colours) become LEGEND_SOFT_COLORS weighted means."""
    unique, counts = np.unique(np.concatenate([box.ravel() for box in boxes]), return_counts=True)
    exact = np.isin(unique, np.union1d(reserved_keys, np.concatenate([_solid_keys(box) for box in boxes])))
    fixed, colours = _rgb(unique[exact]), _rgb(unique)
    if exact.all():
        return unique
    soft = spread_colours(_rgb(unique[~exact]), np.minimum(counts[~exact], 64), LEGEND_SOFT_COLORS).astype(float)
    for _ in range(12):
        owner = _nearest(colours, np.vstack([fixed, np.rint(soft)])) - len(fixed)
        for index in range(len(soft)):
            mine = owner == index
            if mine.any():
                soft[index] = (colours[mine] * counts[mine, None]).sum(0) / counts[mine].sum()
    return np.union1d(unique[exact], np.rint(soft).astype(np.int64) @ _RGB_KEY)


def common_colours(colours, counts, size):
    """Mean colour of the ``size`` fullest 8-level cells of the colour cube: a thin line's pixels differ by a few levels."""
    cells, inverse = np.unique((colours + 4) // 8 @ _RGB_KEY, return_inverse=True)
    weight = np.bincount(inverse, counts)
    means = np.stack([np.bincount(inverse, counts*channel) for channel in colours.T], 1)/weight[:, None]
    return np.rint(means[np.argsort(-weight, kind="stable")[:size]]).astype(np.int64)


def _near(colours, look, reach):
    """Indices of the colours within ``reach`` levels of ``look`` in every channel; ``colours`` are sorted by red."""
    start, stop = np.searchsorted(colours[:, 0], (look[0] - reach, look[0] + reach + 1))
    return start + np.flatnonzero((np.abs(colours[start:stop] - look) <= reach).all(1))


def hatch_colours(colours, counts, size=HATCH_COLORS_MAX):
    """What the hatch lines, and the crossings of the green ones over the magenta ones, look like on each shade of
    the chart (``colours``, sorted, used ``counts`` times): computed, so they are the same in every lead time (12-29, user)."""
    from . import chart_style as style
    shades = [int(shade[1:], 16) for shade in ("#ffffff", *style.PUBLIC_RAIN_COLORS, *style.PUBLIC_SNOW_COLORS,
                                               style.PUBLIC_SNOW_OVER)]
    shades = _rgb(np.array(list(dict.fromkeys(shades)), dtype=np.int64)).astype(float)
    magenta, green = _rgb(np.array([int(line[1:], 16) for line in (style.KMA_SNOW_HATCH, style.WINTER_HATCH_COLOR)]))
    crossed = shades + HATCH_SHARE*(magenta - shades)
    looks = np.vstack([crossed, *(under + HATCH_SHARE*(green - under) for under in (shades, crossed))])
    looks = np.rint(looks).astype(np.int64)
    used = np.array([counts[_near(colours, look, 6)].sum() for look in looks])
    order = np.argsort(-used, kind="stable")[:size]
    return looks[order[used[order] >= 60]]


def palette_quantize(frame, reserved_keys=None, legends=(), common=0):
    """Reduce a chart to 256 colours without changing any designed colour.

    Kept exactly, in this order: every chart_style colour present in the frame and every
    colour that fills a 3x3 block (shading levels, legend boxes, backgrounds), then the most
    frequent colours up to 128 in all (lines and labels). The remaining entries come from
    MAXCOVERAGE over the leftover anti-aliasing colours, and every pixel maps to its exact
    nearest palette colour. PIL's own palette mapping is approximate, so the mapping is
    done here.

    Until 2026-12-02 only the 128 most frequent colours were kept. A legend level that
    covered no more than its legend box (~50 pixels, e.g. 110-200 mm on a dry lead) then
    fell to an approximation that differed by up to 50/255 from chart to chart, so the
    legend no longer matched KMA's. Reserving them leaves file sizes unchanged (-3% to
    +0.4% on GFS 2026120212 +96 h acrain, acptot, ept850).

    ``legends`` (left, top, right, bottom) are the colour bars: they take their colours from ``legend_keys``
    only, so they do not change with the map (12-29: their edges changed by up to 66/255 between lead times).

    ``common`` (winter panels): the hatch lines get their computed colours, and this many entries go to the most used
    groups of leftover colours. Before, the hatch lines fell to whatever entry was nearest, up to 40/255 away,
    sometimes two different ones in one hatch (12-29).
    """
    pixels = np.asarray(frame.convert("RGB"))
    keys = pixels.reshape(-1, 3).astype(np.int64) @ _RGB_KEY
    unique, inverse, counts = np.unique(keys, return_inverse=True, return_counts=True)
    if len(unique) <= PALETTE_COLORS:
        return frame.convert("RGB")
    reserved_keys = STYLE_KEYS if reserved_keys is None else reserved_keys
    grid = keys.reshape(pixels.shape[:2])
    boxes = [grid[top:bottom, left:right] for left, top, right, bottom in legends]
    legend = legend_keys(boxes, reserved_keys) if boxes else np.empty(0, dtype=np.int64)
    reserved = np.isin(unique, np.union1d(reserved_keys, _solid_keys(grid)))
    # Most frequent reserved colours first, should a frame ever have more than the cap.
    order = np.argsort(-counts, kind="stable")
    first = order[reserved[order]][:max(0, PALETTE_RESERVED_MAX - len(legend))]
    others = order[~np.isin(order, first)]
    hatched = np.empty((0, 3), dtype=np.int64)
    if common:
        colours = _rgb(unique)
        hatched = hatch_colours(colours, counts, min(HATCH_COLORS_MAX, PALETTE_COLORS - len(first) - len(legend)))
        # No other entry next to a hatch colour, or one hatch would again show two.
        close = np.zeros(len(unique), dtype=bool)
        for look in hatched:
            close[_near(colours, look, 10)] = True
        others = others[~close[others]]
    frequent = max(0, PALETTE_FIXED - len(first) - len(hatched))
    kept = np.concatenate([first, others[:frequent]])
    leftover = others[frequent:]
    fixed = _rgb(np.union1d(unique[kept], legend) if boxes else unique[kept])
    fixed = np.vstack([fixed, hatched])
    rest = _rgb(unique[leftover])
    # Weight leftover colours by area, capped so a large near-fill cannot take every slot.
    # Pillow's MAXCOVERAGE palette of those colours, computed without building and mapping the image.
    if common and len(rest):
        fixed = np.vstack([fixed, common_colours(rest, counts[leftover], min(common, PALETTE_COLORS - len(fixed)))])
    extra = spread_colours(rest, np.minimum(counts[leftover], 64), PALETTE_COLORS - len(fixed))
    palette = np.vstack([fixed, extra])
    colours = _rgb(unique)
    mapped = palette.astype(np.uint8)[_nearest(colours, palette)][inverse].reshape(pixels.shape)
    if boxes:
        steady = _rgb(legend)
        own = steady.astype(np.uint8)[_nearest(colours, steady)]
        inverse = inverse.reshape(pixels.shape[:2])
        for left, top, right, bottom in legends:
            mapped[top:bottom, left:right] = own[inverse[top:bottom, left:right]]
    return Image.fromarray(mapped)


def encode(frame, path, *, palette=False, cycle=None):
    """One final lossless encode; no intermediate PNG and no second map render."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    if palette:
        steady = cycle is not None and cycle >= STEADY_LEGEND_CUTOVER
        frame = palette_quantize(frame, style_keys(cycle), frame.info.get("legends", ()) if steady else (),
                                 PANEL_COMMON_COLORS if steady and frame.info.get("panels") else 0)
    frame.save(temporary, format="WEBP", lossless=True, quality=80, method=4)
    with Image.open(temporary) as saved:
        saved.load()
        if saved.format != "WEBP" or saved.size != frame.size:
            raise ValueError("Invalid encoded chart")
        if np.asarray(saved.convert("RGB")).std() < 10:
            raise ValueError("Encoded chart is blank")
    temporary.replace(path)


def prepare_surface(model, cycle, hour, root, base, completed, force, checkpoint_root, progress):
    """Fetch winter/rain inputs while the main renderer draws upper-air charts.

    Returns (base, Korea fields, None), or (base, None, error) when only the Korea map's own 0.1 deg
    fields are not ready: the Asia maps do not wait for them."""
    started = time.monotonic()
    metadata = {}
    products = bool(policy.surface_products(cycle))
    if hour or products:
        base, metadata, _ = collect(model, cycle, hour, root, include_precipitation=bool(hour),
                                   upper_level=upper_level(cycle),
                                   deadline=started+INPUT_WORK_BUDGET_SECONDS, include_products=products,
                                   grid="asia" if policy.korea_staged(model, cycle, hour) else None)
    if not hour:
        base = {**base, "precipitation": np.zeros_like(base["pressure_msl"], dtype=np.float64)}
    try:
        selected, waiting = korea_fields(model, cycle, hour, root, base, include_precipitation=True,
                                         include_products=products, upper_level=upper_level(cycle),
                                         deadline=started+INPUT_WORK_BUDGET_SECONDS), None
    except NotReady as error:
        if policy.korea_only(model, cycle, hour):
            raise
        selected, waiting = None, error
    if progress:
        progress("surface", {"observed_at": datetime.now(timezone.utc).isoformat(),
                             "seconds": round(time.monotonic() - started, 3),
                             "sources": metadata.get("sources", [])})
    return base, selected, waiting


def prepare_diagnostic(model,cycle,hour,root,base,checkpoint_root,progress,*,cumulative):
    started=time.monotonic()
    extra=ExtraFields(root,model,cycle,deadline=started+CUMULATIVE_WORK_BUDGET_SECONDS,progress=progress)
    if checkpoint_root is not None:
        extra.checkpoints=Path(checkpoint_root)/cycle/extra.tag
    if progress:
        progress("surface_phase",{"phase":"total_diagnostics" if cumulative else "window_diagnostics"})
    total=(extra.total_rain(hour) if hour else None) if cumulative else None
    if korea_grid(model,cycle,root) is not None:
        # The winter set's MSLP, rain and 925/850 hPa fields come from the asia file too (korea_fields).
        base=korea_fields(model,cycle,hour,root,base,include_precipitation=True,upper_level=upper_level(cycle),
                          deadline=started+INPUT_WORK_BUDGET_SECONDS)
    selected=(winter_fields(extra,base,hour,accumulation_hours(model,hour,cycle) or 0,cumulative=cumulative)[0]
              if policy.winter(model,cycle) else crop(base,"hkor"))
    if policy.winter(model,cycle) and policy.gfs_own_grids(model,cycle):
        selected={**selected,"coarse":crop(gfs_winter_coarse(extra,base,hour),"hkor")}
    if progress:
        metadata=Path(root)/"fields"/cycle/model/f"{hour:03}"/"metadata.json"
        sources=json.loads(metadata.read_text(encoding="utf-8")).get("sources",[]) if metadata.exists() else []
        progress("total" if cumulative else "window",{"observed_at":datetime.now(timezone.utc).isoformat(),
                 "seconds":round(time.monotonic()-started,3),"sources":sources+extra.client.records})
    return selected,total


def prefetch_surface(model, cycle, hour, root, base, checkpoint_root):
    """Fetch every surface and earlier-step input a lead's render needs, without drawing.

    Runs on a prepare worker, so a slow source retries there instead of holding a render
    worker. The render then reads the same raw cache and diagnostic checkpoints.
    """
    base, _, waiting = prepare_surface(model, cycle, hour, root, base, set(), False, checkpoint_root, None)
    if waiting is not None:
        return   # the render draws the Asia maps and reports what the Korea map waits for
    acrain = bool(hour) and policy.supports_acrain(cycle, hour)
    if policy.winter(model, cycle):
        prepare_diagnostic(model, cycle, hour, root, base, checkpoint_root, None, cumulative=False)
    if acrain:
        prepare_diagnostic(model, cycle, hour, root, base, checkpoint_root, None, cumulative=True)
    if policy.gfs_own_grids(model, cycle):
        # Last, like the charts: the winter set above has already read most of them.
        ExtraFields(root, model, cycle, deadline=time.monotonic()+INPUT_WORK_BUDGET_SECONDS).prefetch(
            hour, GFS_PRODUCT_KEYS, sflux=True)


def draw_surface_products(model, cycle, base, done, emit, draw, korea=None, domains=("asia", "hkor"), fields=None,
                          hour=None):
    """anltpw and anlsfc on both maps, after every other chart of the lead (policy.surface_products).
    ``korea``: the Korea map's own fields (korea_fields) when they are not cut from ``base``.
    ``fields()`` gives the inputs instead of ``base`` when they are on a grid of their own."""
    names = policy.surface_products(cycle)
    if all(done(product, domain) for product in names for domain in domains):
        return
    if fields is not None:
        base = fields()
    from .moisture import product_arrays
    for domain in domains:
        if all(done(product, domain) for product in names):
            continue
        source = korea if domain == "hkor" and korea is not None else base
        selected = crop(product_arrays(model, cycle, source, hour), domain)
        for product in names:
            if not done(product, domain):
                emit(product, domain, draw(selected, product, domain))


def produce_lead(model, cycle, hour, root, existing, publish, *, force=False, progress=None, with_surface=True, **options):
    """``produce_charts`` and then the lead's isentropic charts, whose inputs are staged separately. A lead that
    lacks only those skips everything else."""
    isentropic = policy.isentropic_keys(model, cycle, hour)
    missing = policy.expected_keys(model, cycle, hour) - (set() if force else set(existing))
    result = {"complete": True}
    if not isentropic or missing - isentropic:
        result = produce_charts(model, cycle, hour, root, existing, publish, force=force, progress=progress,
                                with_surface=with_surface, **options)
    # A lead whose surface inputs are still loading comes back in seconds, so the isentropic charts stay last.
    if not missing & isentropic or not with_surface:
        return result
    try:
        timings = produce_isentropic(model, cycle, hour, root, missing & isentropic, publish, progress)
    except NotReady as error:
        return {**result, "complete": False, "pending": str(error), "pending_reason": "isentropic_inputs"}
    return {**result, **{name: round(result.get(name, 0) + seconds, 3) for name, seconds in timings.items()}}


def produce_isentropic(model, cycle, hour, root, wanted, publish, progress=None):
    from . import isentropic
    started = time.monotonic()
    inputs = isentropic.staged_inputs(cycle, hour, root)
    if progress:
        progress("surface", {"observed_at": datetime.now(timezone.utc).isoformat(), "sources": [],
                             "seconds": round(time.monotonic() - started, 3)})
    timings = {"plot_seconds": 0., "encode_seconds": 0.}
    for product in policy.isentropic_products(model, cycle):
        if policy.key(model, cycle, hour, product, "hkor") not in wanted:
            continue
        if progress:
            progress("product_started", {"product": product, "domain": "hkor"})
        started, theta = time.monotonic(), int(product[4:])
        field = isentropic.on_surface(*inputs, theta)
        frame = isentropic.draw(field, theta, cycle, hour, policy.chart_title(model, cycle, field["latitude"]),
                                MODELS[model]["attribution"])
        collect_garbage()
        drawn = time.monotonic()
        path = Path(root) / "images" / model / f"{cycle}_{hour:03}_{product}_hkor.webp"
        encode(frame, path, palette=policy.palette_enabled(cycle), cycle=cycle)
        timings["plot_seconds"] += drawn - started
        timings["encode_seconds"] += time.monotonic() - drawn
        if progress:
            progress("product_finished", {"product": product, "domain": "hkor", "seconds": round(drawn-started, 3)})
        publish(product, "hkor", path, alias_of=None)
        path.unlink(missing_ok=True)
    return timings


def produce_charts(model, cycle, hour, root, existing, publish, *, force=False, checkpoint_root=None,
                   progress=None, with_surface=True):
    """publish(product, domain, path, alias_of=None) commits one verified image.

    ``with_surface=False`` draws only the charts of the lead's own base fields (policy.products) and returns
    pending (``policy.SURFACE_LOADING``) for the surface, rain and snow charts, whose inputs (earlier steps,
    the Korea diagnostics chain) are still being fetched by the prepare worker."""
    if model=="ukmo":
        from .ukmo import produce_ukmo
        return produce_ukmo(cycle,hour,root,existing,publish,force=force,checkpoint_root=checkpoint_root,progress=progress)
    root = Path(root)
    completed = set(existing)
    korea_only = policy.korea_only(model, cycle, hour)
    korea_staged = policy.korea_staged(model, cycle, hour)
    if korea_staged:
        stage_only(root)
        if korea_grid(model, cycle, root) is None:
            raise NotReady("ECMWF Korea charts need the APIHUB cycle")
    interval = accumulation_hours(model, hour, cycle) or 0
    timings = {"plot_seconds": 0., "encode_seconds": 0.}
    drawn_title = None   # of the last map, which emit stores next

    def done(product, domain):
        if korea_only and domain == "asia":
            return True
        return not force and policy.key(model, cycle, hour, product, domain) in completed

    def emit(product, domain, frame=None, alias_of=None):
        if done(product, domain):
            return
        path = root / "images" / model / f"{cycle}_{hour:03}_{product}_{domain}.webp"
        if frame is not None:
            started = time.monotonic()
            encode(frame, path, palette=policy.palette_enabled(cycle), cycle=cycle)
            timings["encode_seconds"] += time.monotonic() - started
        # A Korea map that fell back to the 0.25 deg fields must not be named as a 0.1 deg one.
        coarse = (frame is not None and policy.image_prefix(model, cycle, domain) == "ecmw1"
                  and drawn_title == policy.ECMWF_GRID_TITLE.format(grid="0.25"))
        publish(product, domain, path if frame is not None else None, alias_of=alias_of,
                **({"coarse": True} if coarse else {}))
        completed.add(policy.key(model, cycle, hour, product, domain))
        if path.exists():
            path.unlink()

    def draw(arrays, product, domain, *, accumulation=None, pressure_only=False, panel=False):
        nonlocal drawn_title
        started = time.monotonic()
        arrays = display_fields(arrays, cycle, domain, model_id=model)
        if "coarse" in arrays:
            arrays = {**arrays, "coarse": display_fields(arrays["coarse"], cycle, domain, model_id=model)}
        drawn_title = policy.chart_title(model, cycle, arrays["latitude"])
        # GFS snow is always a phase diagnostic; ECMWF/AIFS only when sf was not disseminated.
        diagnostic_snow = model == "gfs" or bool(np.any(arrays.get("snowfall_diagnostic", 0)))
        if progress:
            progress("product_started", {"product": product, "domain": domain})
        frame = render(arrays, cycle, hour, product, domain, None, accumulation,
                      model_name=drawn_title, precipitation_hours=interval,
                      precipitation_field="precipitation", source_note=MODELS[model]["attribution"],
                      pressure_only=pressure_only, upper_level_override=200 if product == "gph200" else None,
                      physical_barb_spacing=True, profile=PUBLIC_PROFILE, model_id=model,
                      contour_filter=closed_contour_predicate(arrays, cycle), diagnostic_snowfall=diagnostic_snow,
                      diagnostic_label="Diagnostic" if diagnostic_snow else None,
                      interpolated_label=policy.interpolated_label(model, cycle, hour, product),
                      return_frame=True, panel=panel)
        collect_garbage()
        timings["plot_seconds"] += time.monotonic() - started
        if progress:
            progress("product_finished", {"product": product, "domain": domain,
                                           "seconds": round(time.monotonic()-started,3)})
        return frame

    def sflux_fields():
        return gfs_product_fields(ExtraFields(root, model, cycle, deadline=time.monotonic()+INPUT_WORK_BUDGET_SECONDS),
                                  base, hour)

    started = time.monotonic()
    base, metadata, _ = collect(model, cycle, hour, root, include_precipitation=False,
                               upper_level=upper_level(cycle),
                               deadline=started+INPUT_WORK_BUDGET_SECONDS, grid="asia" if korea_staged else None)
    if progress:
        progress("base", {"observed_at": datetime.now(timezone.utc).isoformat(),
                          "seconds": round(time.monotonic() - started, 3),
                          "sources": metadata.get("sources", [])})
    expected = policy.expected_keys(model, cycle, hour) - policy.isentropic_keys(model, cycle, hour)
    surface_needed = any(key not in completed or force for key in expected
                         if key.split("/")[-2] not in policy.products(cycle))
    deferred = surface_needed and not with_surface
    surface_needed = surface_needed and with_surface
    # Only immutable arrays are shared; all HTTP and checkpoint writes stay on one thread.
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="chart-rain-prefetch") as downloads:
        surface = (downloads.submit(prepare_surface, model, cycle, hour, root, base, set(completed),
                                    force, checkpoint_root, progress) if surface_needed else None)
        if korea_grid(model, cycle, root) is None:
            cropped = {domain: crop(base, domain) for domain in ("asia", "hkor")}
            for product in policy.products(cycle):
                for domain, selected in cropped.items():
                    if not done(product, domain):
                        emit(product, domain, draw(selected, product, domain))
        else:
            # The Asia map first: the Korea map reads the asia file, which may still be on its way.
            for product in policy.products(cycle):
                if not done(product, "asia"):
                    emit(product, "asia", draw(base, product, "asia"))
            if any(not done(product, "hkor") for product in policy.products(cycle)):
                try:
                    korea = korea_fields(model, cycle, hour, root, base, upper_level=upper_level(cycle),
                                         deadline=started+INPUT_WORK_BUDGET_SECONDS)
                except NotReady:
                    if surface is None or korea_only:
                        raise
                    korea = None   # the surface inputs below say so too, after the Asia maps
                if korea is not None:
                    for product in policy.products(cycle):
                        if not done(product, "hkor"):
                            emit(product, "hkor", draw(korea, product, "hkor"))
        if deferred:
            return {"complete": False, "pending": "Surface inputs are still loading",
                    "pending_reason": policy.SURFACE_LOADING, **{key: round(value, 3) for key, value in timings.items()}}
        if surface is None:
            return {"complete": True, **{key: round(value, 3) for key, value in timings.items()}}
        try:
            base, selected, waiting = surface.result()
            korea_surface, total = selected, None
        except NotReady as error:
            return {"complete": False, "pending": str(error),
                    "pending_reason": getattr(error,"reason",None),
                    **{key: round(value, 3) for key, value in timings.items()}}

    try:
        if not done("surfce", "asia"):
            emit("surfce", "asia", draw(base, "surfce", "asia"))
        if waiting is not None:
            draw_surface_products(model, cycle, base, done, emit, draw, domains=("asia",), hour=hour)
            raise waiting
        winter = policy.winter(model, cycle)
        winter_done = False
        if winter:
            if all(done(name, "hkor") for name in policy.precipitation_products(model, cycle, hour)):
                emit("surfce", "hkor", alias_of=("acptot", "hkor"))
                winter_done = True
        if winter and not winter_done:
            amount = interpolate(total, selected["latitude"], selected["longitude"]) if total is not None else None
            window_fields=None
            if hour == 0:
                amount = np.zeros_like(selected["pressure_msl"], dtype=np.float64)
            for name, components in (("acptot", ("acptot", "acptot_snow", "acptot_snowdepth")),
                                     ("acrain", ("acrain", "acrain_snow", "acrain_snowdepth"))):
                if name == "acrain" and not policy.supports_acrain(cycle, hour):
                    continue
                if all(done(name + suffix, "hkor") for suffix in policy.winter_suffixes(cycle)):
                    continue
                if name == "acrain" and hour == 0 and window_fields is not None:
                    selected,total=window_fields,None
                    if progress:
                        progress("total",{"observed_at":datetime.now(timezone.utc).isoformat(),"sources":[]})
                else:
                    selected,total=prepare_diagnostic(model,cycle,hour,root,base,checkpoint_root,progress,cumulative=name=="acrain")
                if name == "acptot":
                    window_fields=selected
                if name == "acrain":
                    amount=(interpolate(total,selected["latitude"],selected["longitude"]) if hour else
                            np.zeros_like(selected["pressure_msl"],dtype=np.float64))
                panels = [draw(selected, product, "hkor", accumulation=amount if name == "acrain" else None, panel=True)
                          for product in components]
                for suffix in policy.winter_suffixes(cycle):
                    if not done(name + suffix, "hkor"):
                        emit(name + suffix, "hkor", compose(panels, suffix == "1", cycle))
                if name == "acptot":
                    emit("surfce", "hkor", alias_of=("acptot", "hkor"))
            emit("surfce", "hkor", alias_of=("acptot", "hkor"))
        elif not winter:
            if not done("surfce", "hkor"):
                emit("surfce", "hkor", draw(selected, "surfce", "hkor"))
            for name in ("acptot", "acptot1"):
                emit(name, "hkor", alias_of=("surfce", "hkor"))
            if policy.supports_acrain(cycle, hour) and not done("acrain", "hkor"):
                if hour:
                    _,total=prepare_diagnostic(model,cycle,hour,root,base,checkpoint_root,progress,cumulative=True)
                amount = (np.zeros_like(selected["pressure_msl"], dtype=np.float64) if hour == 0 else
                          interpolate(total, selected["latitude"], selected["longitude"]))
                emit("acrain", "hkor", draw(selected, "acrain", "hkor", accumulation=amount))
            if policy.supports_acrain(cycle, hour):
                emit("acrain1", "hkor", alias_of=("acrain", "hkor"))
        draw_surface_products(model, cycle, base, done, emit, draw,
                              korea=None if korea_grid(model, cycle, root) is None else korea_surface,
                              fields=sflux_fields if policy.gfs_own_grids(model, cycle) else None, hour=hour)
    except NotReady as error:
        return {"complete": False, "pending": str(error), "pending_reason": getattr(error, "reason", None)}
    return {"complete": expected <= completed,
            **{key: round(value, 3) for key, value in timings.items()}}
