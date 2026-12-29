"""Charts of the WeatherNext 3 ensemble mean, drawn as the other models' (12-23, user).

Pressure levels come from the member averages of weathernext_upper.py (private bucket), surface fields from
Google's free statistics bucket (0.1 deg ensemble means, hourly rain summed over each chart's window). The Asia
map is drawn on the 0.25 deg grid, the Korea map on 0.1 deg with the pressure levels interpolated to it.

The model publishes no surface pressure and no terrain: the pressure follows from MSLP, 2 m temperature and the
ECMWF terrain. Snow is the KMA rule applied to the *mean* rain, temperature and humidity, so it is an estimate.

weathernext_daily.py draws the current runs into the private bucket. ``main`` here draws samples of an old run as
a public run artifact, so it takes only leads that are more than an hour past (Google's terms: CC BY 4.0 from
then on).

From policy.WEATHERNEXT_SNOW_CUTOVER (12-29, user) the snowfall is the mean rain times the share of snow that
aigfs_snow.py reads from the mean profile, with KMA's green hatch where it is nearly pure. The rule still gates the depth.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time

import numpy as np

from . import ai3h, policy, r2_keys, weathernext_cloud, weathernext_middle, weathernext_upper
from .weathernext_cloud import MODEL

TITLE = "Google DeepMind (WeatherNext3 Mean)"        # user, 12-23
# User, 12-23. The licence is CC BY 4.0 only from an hour after the valid time; before that Google's terms forbid naming
# other conditions. The copyright line and the link to the terms that they ask for stand on the viewer's page.
ATTRIBUTION = "Data sourced from Google DeepMind (CC BY 4.0)"
REAL_TIME = "Data sourced from Google DeepMind"
SURFACE = {"mean_sea_level_pressure_mean": "pressure_msl", "temperature_2m_mean": "temperature_2m",
           "dewpoint_temperature_2m_mean": "dewpoint_2m", "u_component_of_wind_10m_mean": "wind_u_10m",
           "v_component_of_wind_10m_mean": "wind_v_10m"}
RAIN = "total_precipitation_1hr_mean"
# Share of the mean profile that counts as nearly pure. The members disagree about the phase, which the mean hides: .92, as
# for AIGFS, marks too much (AIFS-ENS means against the members' own snowfall, 12-29).
PURE_SHARE = .97
GRAVITY, DRY_GAS, LAPSE = 9.80665, 287.05, 0.0065
KOREA = (29, 45, 115, 138)      # producer.crop
MAPS = (("50m", "physical", "land"), ("10m", "physical", "coastline"), ("50m", "cultural", "admin_0_boundary_lines_land"),
        ("10m", "cultural", "admin_1_states_provinces"))        # what plotter.py draws


# Charts without anything from the pressure levels: the note on interpolated values is not for them (12-29, user).
SURFACE_ONLY = frozenset({"surfce", "acptot", "acrain", "anlsfc"})


def chart_leads(cycle):
    """The leads with charts: those of the averages, and from policy.WN3_3H_CUTOVER the hours between them to +84 h."""
    leads = weathernext_cloud.chart_leads()
    if policy.wn3_3h(cycle):
        leads = sorted([*leads, *(lead for lead in range(leads[0], ai3h.LAST_HOUR) if ai3h.interpolated(lead))])
    return leads


def interpolated_label(cycle, lead, product):
    return ai3h.LABEL if policy.wn3_3h(cycle) and lead <= ai3h.LAST_HOUR and product not in SURFACE_ONLY else None


def window(cycle, lead):
    """Hours since the previous chart lead (0 h, not published by this model, counts as one)."""
    leads = [0, *chart_leads(cycle)]
    return lead - leads[leads.index(lead) - 1]


def past(cycle, lead, now):
    return datetime.strptime(cycle, "%Y%m%d%H").replace(tzinfo=timezone.utc) + timedelta(hours=lead + 1) <= now


class Surface:
    """Asia map area of the 0.1 deg statistics fields."""

    def __init__(self, store):
        south, north, west, east = (weathernext_upper.SOUTH, weathernext_upper.NORTH, weathernext_upper.WEST, weathernext_upper.EAST)
        self.store = store
        latitude, longitude = np.round(store.axis("lat_0p1"), 4), np.round(store.axis("lon_0p1"), 4)
        if latitude[0] > latitude[-1]:
            raise ValueError("rows run north to south")
        self.width = len(longitude)
        self.rows = slice(*np.searchsorted(latitude, [south, north + .01]))
        self.columns = slice(*np.searchsorted(longitude, [west, east + .01]))
        self.latitude, self.longitude = latitude[self.rows], longitude[self.columns]

    def field(self, name, lead):
        values = self.store.retry(lambda: self.store.rows_of(
            f"{self.store.root}{name}/c/{lead - 1}/0/0", self.store.dtype(self.store.arrays[name]),
            self.rows.start * self.width, self.rows.stop * self.width))
        values = values.reshape(-1, self.width)[:, self.columns].astype(np.float32)
        if not np.isfinite(values).all():
            raise ValueError(f"{name} +{lead}h has missing values")
        return values

    def collect(self, ends, workers=12):
        """({lead: surface fields}, {lead: mm since the lead before it}) of every chart lead up to the last one."""
        leads = ends
        fields = {lead: {} for lead in leads}
        rain = {end: np.zeros((len(self.latitude), len(self.longitude)), dtype=np.float32) for end in ends}
        hours = [(hour, min(end for end in ends if end >= hour)) for hour in range(1, ends[-1] + 1)]
        with ThreadPoolExecutor(workers) as pool:
            for (_, end), value in zip(hours, pool.map(lambda item: self.field(RAIN, item[0]), hours)):
                rain[end] += np.maximum(value, 0) * 1000
            wanted = [(lead, name) for lead in leads for name in SURFACE]
            for (lead, name), value in zip(wanted, pool.map(lambda item: self.field(item[1], item[0]), wanted)):
                fields[lead][SURFACE[name]] = value
        return fields, rain


def onto(value, latitude, longitude, to_latitude, to_longitude):
    """Bilinear, on regular axes that cover the target."""
    def places(axis, wanted):
        low = np.clip(np.searchsorted(axis, wanted, side="right") - 1, 0, len(axis) - 2)
        return low, np.clip((wanted - axis[low]) / (axis[low + 1] - axis[low]), 0, 1)
    j, y = places(latitude, to_latitude)
    i, x = places(longitude, to_longitude)
    y, x = y[:, None], x[None, :]
    lower = value[np.ix_(j, i)] * (1 - x) + value[np.ix_(j, i + 1)] * x
    upper = value[np.ix_(j + 1, i)] * (1 - x) + value[np.ix_(j + 1, i + 1)] * x
    return (lower * (1 - y) + upper * y).astype(np.float32)


def surface_pressure(msl, temperature, terrain):
    """Pa: the standard reduction to sea level, undone."""
    return (msl * np.exp(-GRAVITY * terrain / (DRY_GAS * (temperature + LAPSE * terrain / 2)))).astype(np.float32)


def humidity(temperature, dewpoint):
    """2 m relative humidity (%) over water (Magnus, Bolton's constants)."""
    def vapour(kelvin):
        return np.exp(17.67 * (kelvin - 273.15) / (kelvin - 29.65))
    return np.clip(100 * vapour(np.minimum(dewpoint, temperature)) / vapour(temperature), 0, 100)


class Lead:
    """One lead's fields on a map's grid."""

    def __init__(self, upper, surface, rain, terrain, axes):
        latitude, longitude, terrain_latitude, terrain_longitude, low_latitude, low_longitude = axes
        own = {name: onto(value, upper["latitude"], upper["longitude"], latitude, longitude)
               for name, value in upper.items() if name not in ("latitude", "longitude")}
        own.update({name: onto(value, low_latitude, low_longitude, latitude, longitude)
                    for name, value in {**surface, "precipitation": rain}.items()})
        own["terrain_height"] = onto(terrain, terrain_latitude, terrain_longitude, latitude, longitude)
        own["surface_pressure"] = surface_pressure(own["pressure_msl"], own["temperature_2m"], own["terrain_height"])
        self.fields = {"latitude": latitude, "longitude": longitude, **own}


def snow(rain, fields, cycle):
    """(water equivalent mm, depth cm) of a window by the KMA rule at the window's end."""
    from .diagnostics import snow_ratio
    celsius = fields["temperature_2m"] - 273.15
    _, depth, possible = snow_ratio(rain, celsius, humidity(fields["temperature_2m"], fields["dewpoint_2m"]),
                                    fields["temperature_850"] - 273.15, interval_hours=None,
                                    cap_humidity=policy.winter_rh_cap(cycle))
    return np.where(possible, rain, 0).astype(np.float32), depth


def temperature_1000(fields):
    """K: no 1000 hPa temperature is averaged. The thickness to 925 hPa gives the layer's mean, 925 hPa the other half."""
    layer = (fields["geopotential_925"] - fields["geopotential_1000"]) / (DRY_GAS * np.log(1000 / 925))
    moisture = 1 + .608 * (fields["specific_humidity_1000"] + fields["specific_humidity_925"]) / 2
    return 2 * layer / moisture - fields["temperature_925"]


def snow_profile(fields):
    """What the learned share of snow reads at one end of a window (aigfs_snow.profile)."""
    from . import aigfs_snow
    from .diagnostics import wet_bulb_psychrometric
    from .extended_sources import aigfs_level_wet_bulb
    kelvin = {1000: temperature_1000(fields), 925: fields["temperature_925"], 850: fields["temperature_850"]}
    wet = {level: aigfs_level_wet_bulb(level, value, fields[f"specific_humidity_{level}"]) for level, value in kelvin.items()}
    return aigfs_snow.profile(fields["temperature_2m"] - 273.15,
                              wet_bulb_psychrometric(fields["temperature_2m"], fields["dewpoint_2m"], fields["surface_pressure"]),
                              fields["surface_pressure"], {level: value - 273.15 for level, value in kelvin.items()}, wet)


def snowfall(rain, hours, start, end):
    """(water equivalent mm, share for the green hatch) of a window from the profiles at its ends. The first window has
    no start: this model publishes nothing at 0 h. The network learned 6 h amounts: a longer window is read at its rate."""
    from . import aigfs_snow
    from .diagnostics import PURE_SNOW_SHARE, pure_snow_share
    share = aigfs_snow.snow_share(rain * (6 / hours), end if start is None else start, end)
    snow = rain * share
    return snow.astype(np.float32), pure_snow_share(
        rain * np.minimum(share * (PURE_SNOW_SHARE / PURE_SHARE), 1), rain)


def current_style(cycle):
    """Old cycles keep their old look; a sample of an old cycle should show today's. This process only."""
    from . import chart_style, plotter
    for module in (policy, chart_style, plotter):
        for name, value in list(vars(module).items()):
            if name.endswith("_CUTOVER") and isinstance(value, str) and value > cycle:
                setattr(module, name, cycle)


def draw_lead(cycle, lead, asia, korea, totals, folder, note=ATTRIBUTION):
    """Every chart of the lead as WebP files; returns their names."""
    from .diagnostics import wet_bulb_psychrometric
    from .moisture import product_arrays
    from .plotter import PUBLIC_PROFILE, render
    from .producer import compose, encode
    from .quality import closed_contour_predicate, display_fields
    names, hours = [], window(cycle, lead)

    def draw(arrays, product, domain, *, accumulation=None, panel=False):
        arrays = display_fields(arrays, cycle, domain, model_id=MODEL)
        return render(arrays, cycle, lead, product, domain, None, accumulation, model_name=TITLE, precipitation_hours=hours,
                      precipitation_field="precipitation", source_note=note, physical_barb_spacing=True,
                      profile=PUBLIC_PROFILE, model_id=MODEL, contour_filter=closed_contour_predicate(arrays, cycle),
                      diagnostic_snowfall=True, diagnostic_label="Diagnostic",
                      interpolated_label=interpolated_label(cycle, lead, product), return_frame=True, panel=panel)

    def save(frame, product, domain):
        path = Path(folder) / f"{MODEL}_{cycle}_{lead:03}_{product}_{domain}.webp"
        path.parent.mkdir(parents=True, exist_ok=True)
        encode(frame, path, palette=True, cycle=cycle)
        names.append(path.name)

    for domain, fields in (("asia", asia), ("hkor", korea)):
        for product in policy.products(cycle):
            save(draw(fields, product, domain), product, domain)
        moist = product_arrays(MODEL, cycle, fields)
        for product in policy.SURFACE_PRODUCTS:
            save(draw(moist, product, domain), product, domain)
    save(draw(asia, "surfce", "asia"), "surfce", "asia")
    if not policy.winter(MODEL, cycle):         # one panel each, as producer.py draws the other models
        save(draw(korea, "surfce", "hkor"), "acptot", "hkor")
        save(draw(korea, "acrain", "hkor", accumulation=totals["total_rain"]), "acrain", "hkor")
        return names
    winter = {**korea, "wet_bulb_2m": wet_bulb_psychrometric(korea["temperature_2m"], korea["dewpoint_2m"], korea["surface_pressure"]),
              "snowfall_water_equivalent": totals["snow"], "snowfall_depth_diagnostic": totals["depth"],
              "total_snowfall_water_equivalent": totals["total_snow"], "total_snowfall_depth_diagnostic": totals["total_depth"]}
    if "pure" in totals:
        winter["pure_snow_share"] = totals["pure"]
    for name in ("acptot", "acrain"):
        panels = [draw(winter, name + part, "hkor", accumulation=totals["total_rain"] if name == "acrain" else None, panel=True)
                  for part in ("", "_snow", "_snowdepth")]
        save(compose(panels, False, cycle), name, "hkor")
    return names


def lead_fields(storage, store, terrain_field, cycle, leads, emit, *, keep=None):
    """(lead, Asia fields, Korea fields, winter totals) of each of ``leads``, in order. The averages of every
    earlier chart lead must be stored too: the snow totals need their 850 hPa temperature. An hour between two averages
    needs those up to 9 h after it (weathernext_middle). ``keep``(lead, averages) takes each interpolated lead's."""
    started = time.monotonic()
    drawn = [lead for lead in chart_leads(cycle) if lead <= max(leads)]
    ends = [lead for lead in chart_leads(cycle) if lead <= max(map(weathernext_middle.needs, drawn))]
    surface = Surface(store)
    fields, rain = surface.collect(ends)

    def averages(lead):
        return weathernext_upper.unpack(storage.get(r2_keys.STATE_CHART_FIELDS(MODEL, cycle, lead), max_bytes=100_000_000))[0]

    middle = None
    if any(map(ai3h.interpolated, ends)):
        near = {lead: fields[lead] for lead in ends if lead <= ai3h.LAST_HOUR + ai3h.STEP}
        middle = weathernext_middle.Middle(cycle, averages, near, rain, surface.latitude, surface.longitude)
    emit({"event": "chart_surface", "leads": len(ends), "seconds": round(time.monotonic() - started), "gigabytes": round(store.bytes / 1e9, 1)})
    terrain = (terrain_field.values, terrain_field.latitude, terrain_field.longitude)
    south, north, west, east = KOREA
    j = np.flatnonzero((surface.latitude >= south - 1e-6) & (surface.latitude <= north + 1e-6))
    i = np.flatnonzero((surface.longitude >= west - 1e-6) & (surface.longitude <= east + 1e-6))
    korea_axes = (surface.latitude[j], surface.longitude[i], *terrain[1:], surface.latitude, surface.longitude)
    totals, before = {}, None
    for lead in drawn:
        between = ai3h.interpolated(lead)
        upper = middle.upper(lead) if between else middle.pack(lead) if middle and lead <= ai3h.LAST_HOUR else averages(lead)
        if between and keep:
            keep(lead, upper)
        korea = Lead(upper, fields[lead], rain[lead], terrain[0], korea_axes).fields
        water, depth = snow(korea["precipitation"], korea, cycle)
        pure = {}
        if policy.weathernext_snow(cycle):
            profile = snow_profile(korea)
            water, share = snowfall(korea["precipitation"], window(cycle, lead), before, profile)
            before, pure = profile, {"pure": share}
        zero = np.zeros_like(water)
        totals = {"snow": water, "depth": depth, "total_snow": totals.get("total_snow", zero) + water,
                  "total_depth": totals.get("total_depth", zero) + depth,
                  "total_rain": totals.get("total_rain", zero) + korea["precipitation"], **pure}
        if lead in leads:
            asia = Lead(upper, fields[lead], rain[lead], terrain[0],
                        (upper["latitude"], upper["longitude"], *terrain[1:], surface.latitude, surface.longitude)).fields
            yield lead, asia, korea, totals
        del fields[lead], rain[lead]


def run(storage, store, terrain_field, cycle, leads, folder, emit, *, now=None):
    """Draws ``leads`` as samples."""
    now = now or datetime.now(timezone.utc)
    if not all(past(cycle, lead, now) for lead in leads):
        raise SystemExit("Only leads that are more than an hour past may be drawn as samples")
    current_style(cycle)
    for lead, *fields in lead_fields(storage, store, terrain_field, cycle, leads, emit):
        at = time.monotonic()
        names = draw_lead(cycle, lead, *fields, folder)
        emit({"event": "sample_lead", "lead": lead, "charts": len(names), "seconds": round(time.monotonic() - at)})


def terrain(work):
    """The ECMWF terrain. It does not change: any recent open-data run will do."""
    from . import sources
    provider, now = sources.Provider("ecmwf", sources.HttpCache(Path(work) / "static")), datetime.now(timezone.utc)
    for back in range(2, 8):
        at = (now - timedelta(hours=12 * back)).replace(hour=0)
        try:
            return provider.fetch(at.strftime("%Y%m%d%H"), 0, {"terrain_height"})["terrain_height"]
        except sources.NotReady:
            continue
    raise SystemExit("No ECMWF terrain")


def fetch_maps():
    """Downloads the coast and border files that ``draw_lead`` needs. Cartopy writes them in place, so drawing
    processes that fetch the same file at once can read it half written (struct.error, 12-23)."""
    from cartopy.io import shapereader
    from . import plotter       # noqa: F401  sets the folder
    for resolution, category, name in MAPS:
        shapereader.natural_earth(resolution=resolution, category=category, name=name)


def main(env, emit, *, cycle, leads, folder, work):
    from . import gcs, r2
    from .meteogram import weathernext
    info = gcs.key_info((env.get("GCP_SA_KEY") or "").strip())
    bucket = gcs.Bucket(gcs.session(info, weathernext.WORKERS), weathernext.BUCKET, None, gcs.scrubber(info, ""))
    run(r2.state_client_from_env(env), weathernext.Store(bucket, cycle), terrain(work), cycle, leads, folder, emit)
    return 0
