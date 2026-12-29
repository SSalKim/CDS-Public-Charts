"""The AIFS-ENS mean as a guidance model (12-29, user): the fields ensemble/mean.py averaged and stored.

The object appears once, with every lead of a 00/12 UTC run, so a cycle fills in one visit. Terrain and land mask are
AIFS-Single's, which runs on the same grid. Rain is the mean of the members' amounts: light rain spreads wider and heavy
rain comes out weaker than in any one member.
"""
import io

import numpy as np

from .. import r2_keys, sources as base
from . import sources as mg
from .grid import box_slices

MODEL = "aifsens"
SURFACE = {"temperature_2m": "2t", "dewpoint_2m": "2d", "wind_u_10m": "10u", "wind_v_10m": "10v", "pressure_msl": "msl"}


class EnsembleMeanSource:
    def __init__(self, get, client):
        """``get(key)``: the stored object or None. ``client``: the HTTP cache AIFS-Single's static fields come through."""
        self.get, self.client = get, client
        self.cycle, self.data = None, None
        self.upper = {}

    def fields(self, cycle):
        if self.cycle != cycle:
            body = self.get(r2_keys.ENSEMBLE_MEAN(MODEL, cycle))
            if body is None:
                raise base.NotReady("the mean of the AIFS-ENS members is not stored yet")
            with np.load(io.BytesIO(body), allow_pickle=False) as data:
                self.data = {name: data[name] for name in data.files}
            self.cycle = cycle
        return self.data

    def static(self, cycle):
        data = self.fields(cycle)       # before anything is downloaded
        lat, lon, terrain, land, _ = mg.MeteogramSource("aifs", self.client).static(cycle)
        rows, columns = box_slices(data["latitude"], data["longitude"])
        if not (np.array_equal(lat, data["latitude"][rows]) and np.array_equal(lon, data["longitude"][columns])):
            raise ValueError("AIFS and AIFS-ENS grids differ in the box")
        return lat, lon, terrain, land, "aifs lsm"

    def lead(self, cycle, lead):
        data = self.fields(cycle)
        leads = data["leads"].tolist()
        place = leads.index(lead)
        rows, columns = box_slices(data["latitude"], data["longitude"])

        def cut(name, at=place):
            return data[name][at, rows, columns].astype("f8")
        values = {key: cut(name) for key, name in SURFACE.items()}
        values["precipitation"] = np.maximum(cut("tp")-cut("tp", place-1), 0) if place else np.zeros_like(cut("tp"))
        result = mg.physical(values)
        if mg.upper_wanted(MODEL, lead):
            result.update(mg.upper_physical({key: cut(name) for key, name in mg.UPPER_KEYS.items()}))
            if mg.verify_lead(MODEL, cycle, lead):
                self.verify_upper(data, cycle, lead, place)
        return result

    def verify_upper(self, data, cycle, lead, place):
        from ..verify import upper
        sonde = data["sonde_leads"].tolist().index(lead)
        fields = {}
        for key in upper.source_keys(cycle):
            kind, level = key.rsplit("_", 1)
            letter = {"temperature": "t", "specific_humidity": "q", "geopotential": "z", "wind_u": "u", "wind_v": "v"}[kind]
            values = data[letter+level]
            fields[key] = values[sonde if len(values) == len(data["sonde_leads"]) else place].astype("f8")
        slices = box_slices(data["latitude"], data["longitude"], upper.BOX)
        self.upper[cycle, lead] = (data["latitude"][slices[0]], data["longitude"][slices[1]],
                                   upper.physical({key: value[slices] for key, value in fields.items()}, cycle))

    def upper_only(self, cycle, lead, latitude, longitude):
        return {}       # every field of a lead is in the one object
