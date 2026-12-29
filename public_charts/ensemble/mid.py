"""The hours between the 6-hourly AIFS-ENS leads: mid/{lead}.npz for +3, +9 ... +147 h.

A network reads, member by member, the two leads around a middle hour, the lead before and the lead after them, and gives
the share of the 6 h rain that falls in its first half (both halves always add up to the published amount) and a
correction of the straight line for the surface fields. It learned from the members of the IFS ensemble, IFS and GFS,
which publish 3-hourly output.

Averaging each member's two values alone loses 10-20 % of the ensemble's spread of temperature, wind and cloud (IFS
ensemble, eight runs the network never saw). The middle hour therefore gets the average of the two leads' sorted values,
every member keeping its rank.

The boxes, the rain statistics and the daily extremes of the 3-hourly charts use these hours too (user, 12-29).
"""
from datetime import datetime, timedelta
import functools
import os
from pathlib import Path

import numpy as np

FIELDS = ("msl", "2t", "10u", "10v", "z500", "t850", "t925", "w700", "u700", "v700", "t700", "q700", "tcc", "tp")
EXTRA = ("t925", "w700", "u700", "v700", "t700", "q700")    # read by the network only
STARTS = range(0, 145, 6)       # the 6 h rain panels end at +147 h
LAST = STARTS[-1]+12                                        # the last lead the network reads
MEMBERS = 51                                                # then AIFS-Single
BOX = (slice(96, 304), slice(376, 664))                     # 66..14.25N, 94..165.75E of the 90N..90S, 0..360E grid
LATITUDE, LONGITUDE = 90-np.arange(96, 304)*.25, np.arange(376, 664)*.25
RAIN = (slice(32, 196), slice(34, 214))                     # of BOX: 58..17.25N, 102.5..147.25E (maps.KI)
KOREA = (slice(44, 185), slice(44, 205))                    # of BOX: 55..20N, 105..145E (fetch.KOREA)
CORRECTED = ("msl", "2t", "10u", "10v")                     # the network's outputs after the share
NETWORK, CONSTANTS = Path(__file__).with_name("mid.onnx"), Path(__file__).with_name("mid.npz")
BATCH = 4


def window(start):
    """The leads read for the middle of start..start+6."""
    return ([start-6] if start else [])+[start, start+6, start+12]


@functools.lru_cache(1)
def constants():
    with np.load(CONSTANTS, allow_pickle=False) as data:
        return {key: data[key] for key in data.files}


@functools.lru_cache(1)
def network():
    import onnxruntime
    options = onnxruntime.SessionOptions()
    options.log_severity_level, options.intra_op_num_threads = 3, 1     # the drawing processes share the CPUs
    return onnxruntime.InferenceSession(str(NETWORK), options, providers=["CPUExecutionProvider"])


def shifted(field, u, v, hours):
    """Rain carried along the 700 hPa wind for some hours."""
    from scipy.ndimage import map_coordinates
    rows, columns = np.mgrid[0:len(LATITUDE), 0:len(LONGITUDE)]
    east = u*3.6*hours/111/np.cos(np.radians(LATITUDE))[:, None]/.25
    south = -v*3.6*hours/111/.25
    return map_coordinates(field, [rows+south, columns+east], order=1, mode="nearest")


def humidity(temperature, specific):
    q = np.maximum(specific, 0)
    saturation = 6.112*np.exp(17.67*(temperature-273.15)/(temperature-29.65))
    return np.clip(q*700/(.622+.378*q)/saturation*100, 0, 110)


def member_input(cycle, start, leads):
    """(channel, row, column) of one member; ``leads``: {lead: {field: array}}. The order is that of training."""
    known, has = constants(), start > 0
    shape = (len(LATITUDE), len(LONGITUDE))
    first, last, after = ({**leads[lead], "r700": humidity(leads[lead]["t700"], leads[lead]["q700"])}
                          for lead in (start, start+6, start+12))
    earlier = leads[start-6] if has else first
    zero = np.zeros(shape, np.float32)
    amounts = [first["tp"]-earlier["tp"] if has else zero, last["tp"]-(first["tp"] if has else zero), after["tp"]-last["tp"]]
    before, middle, later = (np.maximum(amount, 0) for amount in amounts)

    def log(value):
        return np.log1p(value*2)/2
    u, v = (first["u700"]+last["u700"])/2, (first["v700"]+last["v700"])/2
    channels = [log(before), log(middle), log(later), middle/10, log(shifted(middle, u, v, -3)), log(shifted(middle, u, v, 3)),
                log(shifted(before, u, v, -3)), log(shifted(later, u, v, 3))]
    for name, mean, spread in zip(known["names"], known["mean"], known["spread"]):
        x, y = first[str(name)], last[str(name)]
        channels += [(x-mean)/spread, (y-x)/spread*3]
    channels += [(first["msl"]-earlier["msl"])/400, (after["msl"]-last["msl"])/400,
                 (first["2t"]-earlier["2t"])/5, (after["2t"]-last["2t"])/5]
    moment = datetime.strptime(cycle, "%Y%m%d%H")+timedelta(hours=start+3)
    solar = np.broadcast_to((moment.hour+LONGITUDE/15)*np.pi/12, shape)
    season = moment.timetuple().tm_yday/365.25*2*np.pi
    channels += [known["land"], known["height"], np.broadcast_to((LATITUDE[:, None]-40)/20, shape), np.sin(solar), np.cos(solar),
                 *(np.full(shape, value) for value in (np.sin(season), np.cos(season), float(has)))]
    return np.stack(channels).astype(np.float32)


def ranked(first, last, middle):
    """``middle`` with the average of the two ensembles' sorted values; every member keeps its rank."""
    rank = middle.argsort(0).argsort(0)
    return np.take_along_axis((np.sort(first, 0)+np.sort(last, 0))/2, rank, 0)


def interpolate(cycle, start, leads):
    """The arrays of mid/{start+3}.npz. ``leads``: {lead: {field: (member, row, column) on BOX}}, rain in mm from 0 h."""
    known, first, last = constants(), leads[start], leads[start+6]
    count = len(last["tp"])
    outputs = []
    for begin in range(0, count, BATCH):
        inputs = np.stack([member_input(cycle, start, {lead: {key: value[member] for key, value in fields.items()}
                                                       for lead, fields in leads.items()})
                           for member in range(begin, min(begin+BATCH, count))])
        outputs.append(network().run(None, {"x": inputs})[0])
    output = np.concatenate(outputs)
    if not np.isfinite(output).all():
        raise ValueError("The 3-hourly interpolation gave a value that is not finite")
    share = 1/(1+np.exp(-output[:, 0].astype(np.float64)))
    cut = (slice(None), *RAIN)
    # The amounts as fetch.reduce stores them, so that the middle always lies between the two leads drawn from raw/.
    low, high = (np.round(np.clip(fields["tp"][cut] if "tp" in fields else np.zeros_like(last["tp"][cut]), 0, 3200)*20)
                 for fields in (first, last))
    high = np.maximum(low, high)
    kept = {"tp": np.clip(np.round(low+(high-low)*share[cut]), low, high).astype("u2")}
    for place, name in enumerate(CORRECTED, 1):
        change = output[:, place]*known["scale"][place-1]
        middle = (first[name]+last[name])/2+change
        if name != "msl":       # only the control's pressure is drawn
            middle[:MEMBERS] = ranked(first[name][:MEMBERS], last[name][:MEMBERS], middle[:MEMBERS])+change[:MEMBERS]
        kept[name] = middle[(slice(None), *KOREA)].astype("f4")
    middle = (first["tcc"]+last["tcc"])/2
    middle[:MEMBERS] = ranked(first["tcc"][:MEMBERS], last["tcc"][:MEMBERS], middle[:MEMBERS])
    kept["tcc"] = np.clip(middle, 0, 100)[(slice(None), *KOREA)].astype("f4")
    return kept


def available():
    return NETWORK.exists() and CONSTANTS.exists()


def make(start, cycle, folder):
    """Writes mid/{start+3}.npz from net/{lead}.npz (fetch.fetch)."""
    folder = Path(folder)
    target = folder/f"mid/{start+3:03}.npz"
    if target.exists():
        return
    leads = {}
    for lead in window(start):
        with np.load(folder/f"net/{lead:03}.npz", allow_pickle=False) as data:
            leads[lead] = {key: data[key] for key in data.files}
    kept = interpolate(cycle, start, leads)
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".part.npz")
    np.savez(part, **kept)
    os.replace(part, target)
