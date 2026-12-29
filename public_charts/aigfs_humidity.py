"""2 m humidity for AIGFS, which publishes none (policy.AIGFS_LEARNED_CUTOVER).

A small network estimates the 2 m RH from the fields AIGFS does publish. It learned the relation from models that
carry their own 2 m humidity: IFS, AIFS and GFS cycles of every season, and the AIGFS runs with a 2 m dewpoint that
NOAA posts late on AWS (another run than NOMADS's, so only for training). Its weights are fixed in
``aigfs_humidity.npz``: the charts of a cycle never depend on when they are drawn.
"""
from pathlib import Path
from datetime import datetime, timedelta

import numpy as np

WEIGHTS = Path(__file__).with_name("aigfs_humidity.npz")
_network = None


def network():
    global _network
    if _network is None:
        with np.load(WEIGHTS) as stored:
            _network = {name: stored[name] for name in stored.files}
    return _network


def vapour_pressure(temperature_k):
    """Saturation over water (hPa), Bolton."""
    return 6.112 * np.exp(17.67 * (temperature_k - 273.15) / (temperature_k - 29.65))


def surface_humidity(cycle, hour, latitude, longitude, temperature_2m, pressure_msl, terrain, land, temperature, humidity,
                     wind_10m, wind_925):
    """(2 m RH %, estimated surface pressure Pa). ``temperature``/``humidity``: 1000, 925 and 850 hPa (K, kg/kg);
    winds are speeds (m/s); ``latitude`` and ``longitude`` are the axes of the grid, or of each point when the fields
    are lists of points."""
    t = np.asarray(temperature_2m, dtype=np.float64)
    pressure = pressure_msl * np.exp(-9.80665 * terrain / (287.04 * (t + 0.0065 * np.maximum(terrain, 0) / 2)))
    lat, lon = np.meshgrid(latitude, longitude, indexing="ij") if t.ndim == 2 else (np.asarray(latitude), np.asarray(longitude))
    valid = datetime.strptime(cycle, "%Y%m%d%H") + timedelta(hours=int(hour))
    start = datetime.strptime(cycle, "%Y%m%d%H")   # the season as trained: the day of the cycle
    clock = (valid.hour + lon / 15) * np.pi / 12
    season = (start.month - 1 + start.day / 31) / 12 * 2 * np.pi

    def rh(q, at, p, top):
        q = np.maximum(q, 0)
        return np.clip(q * p / (.622 + .378 * q) / vapour_pressure(at) * 100, 0, top)
    surface_hpa = pressure / 100
    level = {p: rh(humidity[p], temperature[p], p, 110) for p in (1000, 925, 850)}
    ones = np.ones_like(t)
    features = np.stack([t, pressure_msl / 100 * ones, surface_hpa, level[1000], level[925], level[850],
                         t - temperature[1000], t - temperature[925], temperature[925] - temperature[850], t - temperature[850],
                         wind_10m, wind_925, land * ones, lat, np.sin(clock), np.cos(clock),
                         np.sin(season) * ones, np.cos(season) * ones, humidity[1000] * 1000, humidity[925] * 1000,
                         rh(humidity[1000], t, surface_hpa, 130), rh(humidity[925], t, surface_hpa, 130),
                         0 * ones, ones], axis=-1).reshape(-1, 24)    # the last two: not GFS, the AIGFS family
    net = network()
    values = np.clip((features - net["mu"]) / net["sd"], -6, 6).astype(np.float32)

    def silu(x):
        return x / (1 + np.exp(-x))
    values = silu(values @ net["p0"].T + net["p1"])
    values = silu(values @ net["p2"].T + net["p3"])
    result = (100 * (values @ net["p4"].T + net["p5"])[:, 0]).reshape(t.shape).astype(np.float64)
    if not np.isfinite(result).all():
        raise ValueError("AIGFS 2 m humidity inputs are missing")
    return np.clip(result, 1, 100), pressure
