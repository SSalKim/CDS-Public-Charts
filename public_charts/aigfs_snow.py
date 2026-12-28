"""Share of AIGFS rain that falls as snow (policy.AIGFS_LEARNED_CUTOVER); AIGFS publishes no snowfall.

A very small network (8 hidden units, twice) reads the 2 m, 1000, 925 and 850 hPa temperatures and wet bulbs at both
ends of a step, the rain and the surface pressure. It learned the share of snow in the precipitation of AIFS and IFS
over 25-70N, October to April; GFS was kept to check it, never to train it. By construction the share never rises when any temperature or wet bulb rises.
Heavier precipitation carries more snow at the same temperatures, as melting cools the air: AIFS and IFS agree on it.
The weights are fixed in ``aigfs_snow.npz``: the charts of a cycle never depend on when they are drawn.
"""
from pathlib import Path

import numpy as np

WEIGHTS = Path(__file__).with_name("aigfs_snow.npz")
LEVELS = (1000, 925, 850)
CLEARANCE_HPA = 10.   # a level nearer the ground than this, or under it, takes the 2 m values
NO_SNOW = .03         # smaller chances of heavy rain drew thin snow beyond the models' own
_network = None


def network():
    global _network
    if _network is None:
        with np.load(WEIGHTS) as stored:
            _network = {name: stored[name].astype(np.float64) for name in stored.files}
    return _network


def profile(surface_temperature, surface_wet_bulb, surface_pressure, temperature, wet_bulb):
    """What the network reads at one end of a step: (9, y, x), in C and hPa. The last two map LEVELS to C."""
    pressure = np.asarray(surface_pressure, dtype=np.float64) / 100
    layers = [surface_wet_bulb, surface_temperature]
    for level in LEVELS:
        clear = pressure > level + CLEARANCE_HPA
        layers += [np.where(clear, wet_bulb[level], surface_wet_bulb), np.where(clear, temperature[level], surface_temperature)]
    return np.stack([np.asarray(layer, dtype=np.float64) for layer in layers] + [pressure])


def snow_share(rain, start, end):
    """Share (0-1) of ``rain`` (mm in the step) that is snow, from ``profile`` at the start and the end of the step."""
    net = network()
    warmth = np.clip(np.concatenate([start[:-1], end[:-1]]) / 2, -15, 15)
    other = np.stack([np.log(np.maximum(rain, .25)), ((start[-1] + end[-1]) / 2 - 1000) / 50])
    shape = warmth.shape[1:]
    first = np.tanh(warmth.reshape(len(warmth), -1).T @ net["warmth"] + other.reshape(len(other), -1).T @ net["other"] + net["first"])
    second = np.tanh(first @ net["middle"] + net["second"])
    score = net["bias"] - second @ net["out"]
    chance = 1 / (1 + np.exp(-score))
    return (np.maximum(chance - NO_SNOW, 0) / (1 - NO_SNOW)).reshape(shape)
