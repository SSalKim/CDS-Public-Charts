import unittest
from unittest import mock

import numpy as np

from public_charts import ai3h, weathernext_middle as middle, weathernext_upper as upper

LATITUDE, LONGITUDE = np.arange(-5, 85.1, .25), np.arange(20, 220.1, .25)
LOW_LATITUDE, LOW_LONGITUDE = np.arange(-5, 85.1, 1.), np.arange(20, 220.1, 1.)      # a coarse stand-in for the 0.1 deg surface
KEYS = [("geopotential", level) for level in (1000, 925, 850, 700, 500, 300)] + [
    (name, level) for name in ("temperature", "wind_u", "wind_v") for level in (925, 850, 700, 500, 300)] + [
    ("specific_humidity", level) for level in (1000, 925, 850, 700, 600, 500, 400, 300)]
HEIGHT = {1000: 100., 925: 750., 850: 1450., 700: 3000., 500: 5600., 300: 9200.}


class Network:
    """Answers the same correction everywhere and keeps what it was given."""

    def __init__(self, value=0.):
        self.value, self.given = value, []

    def run(self, names, inputs):
        self.given.append(inputs["x"])
        return [np.full((1, 37, ai3h.ROWS, ai3h.COLUMNS), self.value, np.float32)]


def pack(lead):
    shape = (len(LATITUDE), len(LONGITUDE))
    base = {"geopotential": lambda level: HEIGHT[level] * ai3h.GRAVITY, "temperature": lambda level: 220 + level / 15 + lead / 10,
            "wind_u": lambda level: 5. + lead, "wind_v": lambda level: 3., "specific_humidity": lambda level: level * 5e-6}
    fields = {f"{name}_{level}": np.full(shape, base[name](level), np.float32) for name, level in KEYS}
    for level in (925, 850, 700):
        fields[f"theta_e_{level}"] = upper.theta_e(level, fields[f"temperature_{level}"].astype(float), fields[f"specific_humidity_{level}"]) + 2
    for level in (925, 850, 300):
        fields[f"wind_speed_{level}"] = np.hypot(fields[f"wind_u_{level}"], fields[f"wind_v_{level}"]) + 1.5
    return {"latitude": LATITUDE, "longitude": LONGITUDE, **fields}


class MiddleTest(unittest.TestCase):
    def middle(self, network, pressure=lambda lead: 101000.):
        shape = (len(LOW_LATITUDE), len(LOW_LONGITUDE))
        leads = [6, 9, 12, 15, 18, 21, 24]
        surface = {lead: {name: np.full(shape, value, np.float32) for name, value in
                          (("pressure_msl", pressure(lead)), ("temperature_2m", 280.), ("dewpoint_2m", 275.), ("wind_u_10m", 1.), ("wind_v_10m", 1.))}
                   for lead in leads}
        rain = {lead: np.full(shape, 6. if lead == 6 else lead / 10, np.float32) for lead in leads}
        patch = mock.patch.object(ai3h, "network", lambda: network)
        patch.start()
        self.addCleanup(patch.stop)
        self.loaded = []
        def load(lead):
            self.loaded.append(lead)
            return pack(lead)
        return middle.Middle("2026123000", load, surface, rain, LOW_LATITUDE, LOW_LONGITUDE)

    def test_without_a_correction_it_is_the_straight_line(self):
        found = self.middle(Network()).upper(9)
        first, last = pack(6), pack(12)
        self.assertEqual(set(found), set(first))
        self.assertAlmostEqual(float(found["temperature_850"].mean()), 220 + 850 / 15 + .9, places=3)
        self.assertAlmostEqual(float(found["geopotential_1000"].mean()) / ai3h.GRAVITY, 100, places=2)
        np.testing.assert_allclose(found["theta_e_850"], (first["theta_e_850"] + last["theta_e_850"]) / 2, atol=.05)     # keeps the members' part
        np.testing.assert_allclose(found["wind_speed_300"], np.hypot(14, 3) + 1.5, atol=.01)

    def test_the_known_pressure_moves_the_lowest_heights(self):
        found = self.middle(Network(), lambda lead: 101000. + (100 if lead == 9 else 0)).upper(9)
        inside = (np.flatnonzero(LATITUDE == 37)[0], np.flatnonzero(LONGITUDE == 127)[0])
        gpm = lambda level: float(found[f"geopotential_{level}"][inside]) / ai3h.GRAVITY - HEIGHT[level]
        for level, change in ((1000, 8.25), (925, 7.425), (850, 6.1875), (700, 0), (500, 0)):
            self.assertAlmostEqual(gpm(level), change, delta=.01)
        self.assertAlmostEqual(float(found["geopotential_1000"][0, 0]) / ai3h.GRAVITY, 100, places=2)       # outside the network's area

    def test_the_first_window_has_no_hour_before_it_and_the_next_has(self):
        network = Network()
        one = self.middle(network)
        one.upper(9)
        self.assertEqual(self.loaded, [6, 12, 18])
        one.upper(15)
        self.assertEqual(self.loaded, [6, 12, 18, 24])
        before, after = (values[0, -3, 0, 0] for values in network.given)       # the flag "an earlier hour is known"
        self.assertEqual((before, after), (0, 1))
        rain = lambda values, channel: float(np.expm1(values[0, 108 + channel, 100, 100] * 2) / 2)
        self.assertAlmostEqual(rain(network.given[0], 0), 0, places=4)
        self.assertAlmostEqual(rain(network.given[0], 1), .9 + 1.2, places=4)       # both 3 h amounts of 6-12 h
        self.assertAlmostEqual(rain(network.given[1], 0), .9 + 1.2, places=4)
        self.assertAlmostEqual(rain(network.given[1], 2), 2.1 + 2.4, places=4)

    def test_1000_hpa_temperature_from_the_layer(self):
        # Standard atmosphere: 1000 hPa at 110.8 m and 287.4 K, 925 hPa at 761.8 m.
        value = middle.lowest_temperature(np.array(110.8) * ai3h.GRAVITY, np.array(761.8) * ai3h.GRAVITY, np.array(0.))
        self.assertAlmostEqual(float(value), 287.4, delta=.5)

    def test_hours_that_must_be_there(self):
        self.assertEqual([middle.needs(lead) for lead in (6, 9, 81, 84, 90)], [6, 18, 90, 84, 90])


if __name__ == "__main__":
    unittest.main()
