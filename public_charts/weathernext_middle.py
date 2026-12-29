"""WeatherNext 3's pressure levels between its 6-hourly output, for charts every 3 h from +6 to +84 h (12-29, user).

The surface needs nothing of this: Google's statistics are hourly. The pressure levels exist every 6 h only, and only as
the member averages the charts already pay for, so nothing more is read from Google. The network of ai3h.py corrects the
straight line between two of them. It learned from single forecasts; on means of 20 IFS members with a known middle
hour (4 runs, without the two fields WeatherNext lacks) it left 27-29 % of the straight line's error in the heights,
36-64 % in the winds, 65-74 % in the temperatures up to 700 hPa and 67-83 % in the humidity.

* The model has no 1000 hPa temperature in the averages (taken from the 1000-925 hPa thickness here) and no vertical
  velocity (0, as good as none in a mean).
* The model starts at +6 h, so there is no +3 h, and the hour before +6 h is told to the network as missing.
* The mean sea level pressure of the middle hour is known: what the network misses there also moves the heights of the
  lowest levels (error at 1000 hPa from 1.8 to 0.4 gpm in the same test).
* Equivalent potential temperature and wind speed are averages over the members, which their formulas do not give from
  averaged fields: the formula's own change is added to the straight line instead.
"""
import numpy as np

from . import ai3h, weathernext_upper
from .ai3h import COLUMNS, GRAVITY, LATITUDE, LONGITUDE, ROWS, STEP

DRY_GAS, LAPSE = 287.05, .0065
TIED = {1000: 1., 925: .9, 850: .75}        # share of the surface's error that a level's height takes
GPM_PER_PA = .0825
SURFACE = {"pressure_msl": "msl", "temperature_2m": "2t", "dewpoint_2m": "2d", "wind_u_10m": "10u", "wind_v_10m": "10v"}


def needs(lead):
    """The last hour that must be there for a lead."""
    return lead + STEP + STEP // 2 if ai3h.interpolated(lead) else lead


def lowest_temperature(geopotential_1000, geopotential_925, humidity_1000):
    """1000 hPa temperature (K) from the layer's mean virtual temperature (geopotential in m2/s2)."""
    layer = geopotential_925 - geopotential_1000
    return (layer / (DRY_GAS * np.log(1000 / 925)) + LAPSE * layer / GRAVITY / 2 - .61 * 280 * humidity_1000).astype(np.float32)


class Middle:
    """``load``: lead -> the stored averages with their axes. ``surface``: {lead: fields on ``latitude``, ``longitude``}
    of every 3-hourly lead that is needed; ``rain``: {lead: mm since the chart lead before it}."""

    def __init__(self, cycle, load, surface, rain, latitude, longitude):
        from .weathernext_charts import onto
        def cut(value):
            return onto(value, latitude, longitude, LATITUDE, LONGITUDE)
        self.cycle, self.load, self.packs = cycle, load, {}
        self.surface = {lead: {SURFACE[name]: cut(value) for name, value in fields.items()}
                        for lead, fields in surface.items() if lead % STEP == 0}
        self.pressure = {lead: cut(fields["pressure_msl"]) for lead, fields in surface.items() if ai3h.interpolated(lead)}
        self.rain = {lead: cut(rain[lead] + (rain[lead - STEP // 2] if ai3h.interpolated(lead - STEP // 2) and lead > STEP else 0))
                     for lead in self.surface}

    def pack(self, lead):
        if lead not in self.packs:
            self.packs[lead] = self.load(lead)
        return self.packs[lead]

    def inputs(self, lead):
        """The fields of a published hour in the network's names and units."""
        pack = self.pack(lead)
        row = np.rint((LATITUDE - pack["latitude"][0]) * 4).astype(int)
        column = np.rint((LONGITUDE - pack["longitude"][0]) * 4).astype(int)
        if row.min() < 0 or row.max() >= len(pack["latitude"]) or column.max() >= len(pack["longitude"]):
            raise ValueError("The averages do not cover the interpolation area")
        def of(name):
            return pack[name][np.ix_(row, column)]
        found = dict(self.surface[lead])
        for name in ai3h.constants()["names"]:
            if name in found:
                continue
            if name == "w700":
                found[name] = np.zeros((ROWS, COLUMNS), np.float32)
            elif name == "t1000":
                found[name] = lowest_temperature(of("geopotential_1000"), of("geopotential_925"), of("specific_humidity_1000"))
            else:
                found[name] = of(ai3h.chart_name(name)) / (GRAVITY if name.startswith("gh") else 1)
        return found

    def corrections(self, lead):
        """{chart name: change of the straight line on the network's area}, geopotential in m2/s2."""
        start, end = ai3h.window(lead)
        earlier = start > STEP
        hours = ([start - STEP] if earlier else []) + [start, end, end + STEP]
        rains = [self.rain[start] if earlier else np.zeros((ROWS, COLUMNS), np.float32), self.rain[end], self.rain[end + STEP]]
        values = ai3h.network_input(self.cycle, start, {hour: self.inputs(hour) for hour in hours}, rains, earlier=earlier)
        output = ai3h.network().run(None, {"x": values})[0][0][1:]
        if not np.isfinite(output).all():
            raise ValueError("The 3-hourly interpolation gave a value that is not finite")
        known = ai3h.constants()
        change = output * known["scale"][:, None, None] * ai3h.edge()
        changes = {ai3h.chart_name(name): change[i] * (GRAVITY if name.startswith("gh") else 1) for name, i in known["index"].items()}
        straight = (self.surface[start]["msl"] + self.surface[end]["msl"]) / 2
        missed = (self.pressure[lead] - straight - changes["pressure_msl"]) * ai3h.edge()
        for level, share in TIED.items():
            changes[f"geopotential_{level}"] = changes[f"geopotential_{level}"] + share * missed * GPM_PER_PA * GRAVITY
        return changes

    def upper(self, lead):
        """The averages of a lead between two published hours, as ``load`` gives those of the others."""
        start, end = ai3h.window(lead)
        self.packs = {hour: pack for hour, pack in self.packs.items() if hour >= start - STEP}
        first, last, changes = self.pack(start), self.pack(end), self.corrections(lead)
        latitude, longitude = first["latitude"], first["longitude"]
        row = np.rint((LATITUDE - latitude[0]) * 4).astype(int)
        column = np.rint((LONGITUDE - longitude[0]) * 4).astype(int)
        result = {"latitude": latitude, "longitude": longitude}
        derived = [name for name in first if name.startswith(("theta_e_", "wind_speed_"))]
        for name in first:
            if name in result or name in derived:
                continue
            if name not in changes:
                raise ValueError(f"No 3-hourly interpolation of {name}")
            value = (first[name].astype(np.float64) + last[name]) / 2
            value[np.ix_(row, column)] += changes[name]
            result[name] = (np.maximum(value, 0) if name.startswith("specific_humidity") else value).astype(np.float32)
        for name in derived:
            family, level = name.rsplit("_", 1)
            def formula(fields):
                if family == "theta_e":
                    return weathernext_upper.theta_e(int(level), fields[f"temperature_{level}"].astype(np.float64), fields[f"specific_humidity_{level}"])
                return np.hypot(fields[f"wind_u_{level}"], fields[f"wind_v_{level}"])
            value = (first[name].astype(np.float64) + last[name]) / 2 + formula(result) - (formula(first) + formula(last)) / 2
            result[name] = (np.maximum(value, 0) if family == "wind_speed" else value).astype(np.float32)
        return result
