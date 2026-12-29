"""3-hourly AIFS and AIGFS charts from their 6-hourly output (policy.ai_3h).

One network reads the two forecast hours around a middle hour, the hour before and the hour after them, and the
three 6 h rains, and gives for the whole chart area at once
* the share of the 6 h rain that falls in its first half: both halves always add up to the published amount, and
* a correction of the straight line between the two hours for the 36 fields the charts are drawn from.
It learned from models that publish 3-hourly output (IFS, GFS, IFS ensemble members). Every chart of a lead reads the
same result, so the Asia and Korea maps agree. The chart runs hand the Korea part of it to the weekly guidance
(grib_stage), which shows the same values and takes its daily extremes from them too (user, 12-29); a straight line
between two hours stays for display only. After the charts' 84 h the guidance runs the network itself, to 240 h
(policy.ai_3h_long).
"""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import threading
import time
import uuid

import numpy as np

from . import npz, policy
from .sources import Decoded, NotReady, SourceDeferred, whole_fields

MODELS = ("aifs", "aigfs")
LAST_HOUR = 84          # the last 3-hourly lead's window ends here
GUIDANCE_LAST_HOUR = 240    # the same for the weekly guidance
GIVE_UP_SECONDS = 600       # the guidance's own window fails this long although its source is there: NotStaged
STEP = 6
SHARED_ENV = "PUBLIC_CHARTS_AI3H_DIR"     # one directory of results for every lead a machine draws
GRAVITY = 9.80665        # the charts' geopotential is in m2/s2, the network's height in m
ROWS, COLUMNS = 304, 672
LATITUDE = 75.5-np.arange(ROWS)*.25
LONGITUDE = 36+np.arange(COLUMNS)*.25
STORED = 32767/3000      # the training files hold no value further from the mean (in spreads)
TAPER = 12              # cells over which the correction fades to the straight line at the edge of the area
NETWORK = Path(__file__).with_name("ai3h.onnx")
CONSTANTS = Path(__file__).with_name("ai3h.npz")
LABEL = "ML-based 6- to 3-hourly interpolation"
VERSION = 1
ACCUMULATED = frozenset({"precipitation", "snowfall_water_equivalent"})
CATEGORICAL = frozenset({"precipitation_type"})
_PLAIN = {"msl": "pressure_msl", "2t": "temperature_2m", "2d": "dewpoint_2m", "10u": "wind_u_10m", "10v": "wind_v_10m"}
_FAMILY = {"gh": "geopotential", "t": "temperature", "u": "wind_u", "v": "wind_v", "q": "specific_humidity",
           "w": "vertical_velocity"}
_lock, _run_lock, _nomads_lock = threading.Lock(), threading.Lock(), threading.Lock()
_loaded, _failing = {}, {}


class NotStaged(NotReady):
    """The source files are there, but not the interpolation: the chart runs have not handed it over, or the
    guidance cannot compute its own (after LAST_HOUR)."""


def interpolated(hour, last=LAST_HOUR):
    return 0 < hour < last and hour % STEP == STEP//2


def window(hour):
    """(first hour, last hour) of the published 6 h step that holds an hour after 0."""
    start = (hour-1)//STEP*STEP
    return start, start+STEP


def needs(hour):
    """The published hour whose arrival completes the inputs of a lead."""
    return window(hour)[1]+STEP if 0 < hour <= LAST_HOUR else hour


def hand_over_name(model, cycle, hour):
    return f"ai3h/hand_{model}_{cycle}_{hour:03}_v{VERSION}.npz"


def hand_over(root, model, cycle, hour):
    """(middle hour, file) of the 6 h step a lead belongs to, when this lead computed it without a recorder."""
    if not policy.ai_3h(model, cycle) or not 0 < hour <= LAST_HOUR:
        return None
    middle = window(hour)[0]+STEP//2
    path = Path(root)/hand_over_name(model, cycle, middle)
    return (middle, path) if path.is_file() else None


def read_hand_over(blob, model, cycle, lead, hour):
    """The entries of a helper's file, checked: nothing else may reach the stage."""
    from . import grib_stage
    if (not policy.ai_3h(model, cycle) or not 0 < lead <= LAST_HOUR or type(hour) is not int
            or hour != window(lead)[0]+STEP//2):
        raise ValueError("Unexpected helper interpolation")
    entries = grib_stage.decode(blob)
    names = {stage_id("share"), *(stage_id(name) for name in constants()["names"] if grib_stage.wanted(chart_name(name)))}
    if set(entries) != names:
        raise ValueError("Unexpected fields in a helper interpolation")
    reference = grib_stage.crop(Decoded(np.zeros((ROWS, COLUMNS), np.float32), LATITUDE, LONGITUDE, {}))
    for field in entries.values():
        if (field.values.shape != reference.values.shape or not np.isfinite(field.values).all()
                or not np.array_equal(field.latitude, reference.latitude)
                or not np.array_equal(field.longitude, reference.longitude)):
            raise ValueError("Invalid field in a helper interpolation")
    return entries


def stage_id(name):
    return f"ai3h/v{VERSION}/{name}"


class Staged:
    """The corrections by field number, as the array of a computed result, but unpacked one at a time."""

    def __init__(self, area, names):
        self.area, self.names = area, names

    def __getitem__(self, index):
        return self.area(str(self.names[index]))


def chart_name(short):
    if short in _PLAIN:
        return _PLAIN[short]
    family = short.rstrip("0123456789")
    return f"{_FAMILY[family]}_{short[len(family):]}"


def constants():
    if "constants" not in _loaded:
        with np.load(CONSTANTS, allow_pickle=False) as data:
            values = {key: data[key] for key in data.files}
        values["names"] = [str(name) for name in values["names"]]
        values["index"] = {name: i for i, name in enumerate(values["names"])}
        _loaded["constants"] = values
    return _loaded["constants"]


def network():
    with _lock:
        if "network" not in _loaded:
            import onnxruntime
            options = onnxruntime.SessionOptions()
            options.log_severity_level = 3
            options.enable_cpu_mem_arena = False    # see run()
            _loaded["network"] = onnxruntime.InferenceSession(str(NETWORK), options, providers=["CPUExecutionProvider"])
        return _loaded["network"]


def run(values):
    """The network's output for one input, one run at a time and nothing kept afterwards.

    With the runtime's own memory pool a process kept 3.3 GB after one run and 8.2 GB after three at once (hosted
    runner, 12-29); the worker budget then found no room for any new lead, and both runners stood idle for 30 min.
    Without it 0.4 GB stay and one run needs 1.3 GB for 3.5 s; the values are the same.
    Freed pages go back before and after the run, not only at the end of the task: reading and decoding the
    source files leaves about 1 GB of them, and a late lead's snow total runs the network for every step.
    The chart workers of a machine take turns too: one run keeps every core busy, so four at once were no faster
    (11 s each) and held 6.8 GB together instead of 4.7."""
    from .resources import trim_memory
    shared = os.environ.get(SHARED_ENV)
    with _run_lock, _machine_lock(Path(shared)/"network", None) if shared else nullcontext():
        trim_memory()
        try:
            return network().run(None, {"x": values})[0]
        finally:
            trim_memory()


def cut(field):
    """The network's area of one decoded field (its grid must hold every 0.25 deg point of the area)."""
    rows = {round(float(value), 3): i for i, value in enumerate(field.latitude)}
    columns = {round(float(value) % 360, 3): i for i, value in enumerate(field.longitude)}
    try:
        row = [rows[round(float(value), 3)] for value in LATITUDE]
        column = [columns[round(float(value) % 360, 3)] for value in LONGITUDE]
    except KeyError as error:
        raise ValueError(f"The interpolation area leaves the source grid at {error}") from None
    return np.asarray(field.values)[np.ix_(row, column)].astype(np.float32)


def shifted(field, u, v, hours):
    """Rain carried along the 700 hPa wind for some hours."""
    from scipy.ndimage import map_coordinates
    rows, columns = np.mgrid[0:ROWS, 0:COLUMNS]
    east = u*3.6*hours/111/np.cos(np.radians(LATITUDE))[:, None]/.25
    south = -v*3.6*hours/111/.25
    return map_coordinates(field, [rows+south, columns+east], order=1, mode="nearest")


def relative_humidity_700(temperature, humidity):
    q = np.maximum(humidity, 0)
    saturation = 6.112*np.exp(17.67*(temperature-273.15)/(temperature-29.65))
    return np.clip(q*700/(.622+.378*q)/saturation*100, 0, 110)


def network_input(cycle, start, fields, rains, *, dewpoint=True, earlier=True):
    """(1, channel, row, column). ``fields``: {hour: {short name: area array}} for start-6, start, +6, +12 (the first
    only from start 6 on, and never without ``earlier``); ``rains``: 6 h mm ending at start, start+6 and start+12. The
    order is that of training."""
    known = constants()
    names, mean, spread, scale = known["names"], known["mean"], known["spread"], known["scale"]
    has = start > 0 and earlier
    def scaled(hour):
        return np.stack([fields[hour][name] if name in fields[hour] else np.full((ROWS, COLUMNS), mean[i], np.float32)
                         for i, name in enumerate(names)])-mean[:, None, None]
    ends = {hour: np.clip(scaled(hour)/spread[:, None, None], -STORED, STORED) for hour in ((start-6,) if has else ())+(start, start+6, start+12)}
    ratio = (spread/scale)[:, None, None]
    a, b = ends[start], ends[start+6]
    curve = (a+b-ends[start-6]-ends[start+12])/16*ratio if has else np.zeros_like(a)
    state = np.stack([a, (b-a)*np.minimum(ratio/4, 8), curve]).clip(-12, 12)
    if not dewpoint:
        state[:, known["index"]["2d"]] = 0
    before, middle, after = (np.maximum(value, 0) for value in rains)
    def log(value):
        return np.log1p(value*2)/2
    first, last = fields[start], fields[start+6]
    u, v = (first["u700"]+last["u700"])/2, (first["v700"]+last["v700"])/2
    channels = [log(before), log(middle), log(after), middle/10]
    channels += [log(shifted(middle, u, v, hours)) for hours in (-3, 3)]
    channels += [log(shifted(before, u, v, -3)), log(shifted(after, u, v, 3))]
    first, last = ({**values, "r700": relative_humidity_700(values["t700"], values["q700"])} for values in (first, last))
    for name, centre, width in zip(known["rain_names"], known["rain_mean"], known["rain_spread"]):
        x, y = first[str(name)], last[str(name)]
        channels += [(x-centre)/width, (y-x)/width*3]
    earlier = fields[start-6] if has else first
    channels += [(first["msl"]-earlier["msl"])/400, (fields[start+12]["msl"]-last["msl"])/400,
                 (first["2t"]-earlier["2t"])/5, (fields[start+12]["2t"]-last["2t"])/5]
    moment = datetime.strptime(cycle, "%Y%m%d%H")+timedelta(hours=start+3)
    solar = np.broadcast_to((moment.hour+LONGITUDE/15)*np.pi/12, (ROWS, COLUMNS))
    season = moment.timetuple().tm_yday/365.25*2*np.pi
    one = np.ones((ROWS, COLUMNS), np.float32)
    channels += [known["land"], known["height"], np.broadcast_to((LATITUDE[:, None]-40)/20, (ROWS, COLUMNS)),
                 np.sin(solar), np.cos(solar), one*np.sin(season), one*np.cos(season), one*has]
    flags = np.stack([one*has, one*(not dewpoint), one*float(known["family"])])
    return np.concatenate([state.reshape(-1, ROWS, COLUMNS), np.stack(channels), flags]).astype(np.float32)[None]


def edge():
    rows = np.minimum(np.arange(ROWS), np.arange(ROWS)[::-1])[:, None]
    columns = np.minimum(np.arange(COLUMNS), np.arange(COLUMNS)[::-1])[None]
    return np.minimum(1, np.minimum(rows, columns)/TAPER).astype(np.float32)


def six_hour_rain(native, cycle, end, key="precipitation"):
    """The published amount of the 6 h ending at ``end``, whatever window the source accumulates over."""
    from .sources import rainfall_interval
    current = native(cycle, end, {key})[key]
    start = end-STEP
    previous = None if int(current.metadata["startStep"]) == start else native(cycle, start, {key})[key]
    amount = np.asarray(rainfall_interval(current, previous, end, STEP), dtype=np.float64)
    error = sum(float(field.metadata.get("packing_error", 0)) for field in (current, previous) if field is not None)
    return amount, type(current)(current.values, current.latitude, current.longitude,
                                 {**current.metadata, "startStep": start, "packing_error": error})


class Interpolator:
    """Answers one Provider's requests after 0 h: its own fields, the hours between them and the rain split.

    Every accumulated amount is given for its own window (3 h to ``last``, 6 h after), so callers never
    subtract a published run total from an interpolated one. ``last``: LAST_HOUR, or GUIDANCE_LAST_HOUR in the
    weekly guidance."""

    def __init__(self, provider):
        self.provider = provider
        self.native = provider.published
        self._inputs = {}   # (cycle, hour) -> its fields on the area, of the guidance's own windows (each serves four)

    @property
    def last(self):
        return getattr(self.provider, "interpolate_to", LAST_HOUR)

    def result(self, cycle, start):
        """{"share", "correction"} of one 6 h window, computed once per machine.

        The chart workers keep it in one directory for every lead (SHARED_ENV): beside each lead's own source
        files, every late lead whose snow total goes through the 3-hourly part computed all 14 windows again
        (12-29 06Z, 5 to 7 minutes each)."""
        from . import grib_stage
        name = f"{self.provider.model}_{cycle}_{start:03}_v{VERSION}.npz"
        shared = os.environ.get(SHARED_ENV) if grib_stage.READER is None else None
        path = Path(shared)/name if shared else Path(self.provider.client.root)/"ai3h"/name
        if grib_stage.READER is not None and start < LAST_HOUR:
            return self._staged(cycle, start)
        cached = _loaded.get("result")
        if cached is not None and cached[0] == str(path):
            if grib_stage.READER is None and grib_stage.RECORDER is None:
                self._stage(cycle, start, cached[1])
            return cached[1]
        with _lock_for(path), _machine_lock(path, self.provider.client) if shared else nullcontext():
            values = self._read(path)
            if values is None:
                values = self._compute(cycle, start) if grib_stage.READER is None else self._own(cycle, start)
                _keep(path, values)
                if shared:
                    _drop_old(path.parent, self.provider.model)
                fresh = True
            else:
                fresh = False
            if grib_stage.READER is None and (fresh or grib_stage.RECORDER is None):
                self._stage(cycle, start, values)
        _loaded["result"] = (str(path), values)
        return values

    def _stage(self, cycle, start, values):
        """Hand the Korea part to the weekly guidance, under the hour between the two published ones.

        The compute helper cannot write to R2: it leaves the part in a file, which goes to the coordinator with the
        lead's images (``hand_over``)."""
        from . import grib_stage
        fields = {"share": values["share"]}
        fields.update({name: values["correction"][i] for i, name in enumerate(constants()["names"])
                       if grib_stage.wanted(chart_name(name))})
        hour = start+STEP//2
        entries = {stage_id(name): grib_stage.crop(Decoded(area, LATITUDE, LONGITUDE, {})) for name, area in fields.items()}
        if grib_stage.RECORDER is not None:
            grib_stage.RECORDER.keep(self.provider.model, cycle, hour, entries)
            return
        path = Path(self.provider.client.root)/hand_over_name(self.provider.model, cycle, hour)
        if path.exists():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name+f".{uuid.uuid4().hex}.tmp")
        temporary.write_bytes(grib_stage.encode(entries))
        temporary.replace(path)

    def _staged(self, cycle, start):
        """What ``_stage`` handed over, on the network's area; not a number wherever nothing was."""
        from . import grib_stage
        hour = start+STEP//2
        entries = grib_stage.READER.load(self.provider.model, cycle, hour) or {}
        if stage_id("share") not in entries:
            self.native(cycle, needs(hour), {"pressure_msl"})   # NotReady while the source itself is late
            raise NotStaged(f"waiting for the charts' interpolation of +{hour}h")
        def area(name):
            full = np.full((ROWS, COLUMNS), np.nan, np.float32)
            field = entries.get(stage_id(name))
            if field is not None:
                rows = np.rint((LATITUDE[0]-np.asarray(field.latitude))/.25).astype(int)
                columns = np.rint((np.asarray(field.longitude)-LONGITUDE[0])/.25).astype(int)
                full[np.ix_(rows, columns)] = field.values
            return full
        return {"share": area("share"), "correction": Staged(area, constants()["names"])}

    def _own(self, cycle, start):
        """The guidance's own window after the charts' (it holds the whole area only here). A source file that is not
        there yet waits as any lead does; anything else gives up after GIVE_UP_SECONDS, so that a field the model no
        longer publishes cannot hold the guidance at LAST_HOUR for ever."""
        import requests
        import time
        window_id = (self.provider.model, cycle, start)
        try:
            # AIGFS one window at a time: NOMADS refuses a client after about 120 requests a minute, and each window
            # reads a new file (12 requests, 46 MB).
            with _nomads_lock if self.provider.model == "aigfs" else nullcontext(), whole_fields():
                values = self._compute(cycle, start)
        except (NotReady, ValueError) as error:
            if isinstance(error, (requests.RequestException, SourceDeferred)):
                raise
            self.native(cycle, start+2*STEP, {"pressure_msl"})      # NotReady while the source itself is late
            if time.monotonic()-_failing.setdefault(window_id, time.monotonic()) < GIVE_UP_SECONDS:
                raise NotReady(f"the interpolation after +{start}h has to wait: {str(error)[:80]}") from error
            raise NotStaged(f"no interpolation after +{start}h: {str(error)[:80]}") from error
        _failing.pop(window_id, None)
        return values

    def _area(self, cycle, hour, names):
        """{network name: field on the area} of one published hour."""
        from . import grib_stage
        def read():
            found = self.native(cycle, hour, {chart_name(name) for name in names})
            return {name: cut(found[chart_name(name)])/(GRAVITY if name.startswith("gh") else 1) for name in names}
        shared = os.environ.get(SHARED_ENV) if grib_stage.READER is None else None
        if shared:      # a file serves four windows; one lead after another would read it again for each
            path = Path(shared)/f"{self.provider.model}_{cycle}_{hour:03}_inputs_v{VERSION}.npz"
            with _lock_for(path), _machine_lock(path, self.provider.client):
                fields = self._read(path, names)
                if fields is None:
                    fields = read()
                    _keep(path, fields)
            return fields
        if grib_stage.READER is None:
            return read()
        with _lock_for(f"{id(self)} {cycle} {hour}"):
            fields = self._inputs.get((cycle, hour))
            if fields is None:
                fields = read()
                with _lock:
                    while len(self._inputs) >= 6:
                        del self._inputs[min(self._inputs)]
                    self._inputs[cycle, hour] = fields
            return fields

    @staticmethod
    def _read(path, keys=("share", "correction")):
        try:
            with np.load(path, allow_pickle=False) as data:
                return {key: data[key] for key in keys}
        except (OSError, ValueError, KeyError):
            return None

    def _compute(self, cycle, start):
        known = constants()
        names = [name for name in known["names"] if not (name == "2d" and self.provider.model == "aigfs")]
        hours = ([start-6] if start else [])+[start, start+6, start+12]
        # The last hour first: while its file is not there, nothing else is read.
        fields = {hour: self._area(cycle, hour, names) for hour in reversed(hours)}
        rains = []
        for end in (start, start+6, start+12):
            if end == 0:
                rains.append(np.zeros((ROWS, COLUMNS), np.float32))
                continue
            amount, reference = six_hour_rain(self.native, cycle, end)
            rains.append(cut(type(reference)(amount, reference.latitude, reference.longitude, reference.metadata)))
        output = run(network_input(cycle, start, fields, rains, dewpoint="2d" in names))[0]
        if not np.isfinite(output).all():
            raise ValueError("The 3-hourly interpolation gave a value that is not finite")
        correction = output[1:]*known["scale"][:, None, None]*edge()
        return {"share": (1/(1+np.exp(-output[0].astype(np.float64)))).astype(np.float32),
                "correction": correction.astype(np.float32)}

    def fetch(self, cycle, hour, wanted):
        between = interpolated(hour, self.last)
        if hour % STEP and not between:
            raise ValueError(f"No field of +{hour} h is published or interpolated")
        start, end = window(hour)
        result, known, answer = {}, constants(), {}
        accumulated, instant = set(wanted) & ACCUMULATED, set(wanted)-ACCUMULATED
        if instant and not between:
            result.update(self.native(cycle, hour, instant))
        elif instant:
            answer = self.result(cycle, start)
            first, last = self.native(cycle, start, instant), self.native(cycle, end, instant)
            for key in instant:
                result[key] = self._middle(key, hour, first[key], last[key], answer["correction"], known)
        for key in accumulated:
            amount, reference = six_hour_rain(self.native, cycle, end, key)
            if hour > self.last:   # its own 6 h amount: nothing after it is subtracted from an interpolated one
                result[key] = type(reference)(amount, reference.latitude, reference.longitude, reference.metadata)
                continue
            answer = answer or self.result(cycle, start)
            share = self._place(answer["share"], reference, .5)
            values = amount*(share if hour == start+STEP//2 else 1-share)
            if not np.isfinite(values).all():
                raise ValueError(f"The rain split at +{hour} h does not cover the area")
            result[key] = type(reference)(values, reference.latitude, reference.longitude,
                                          {**reference.metadata, "startStep": hour-STEP//2, "endStep": hour,
                                           "interpolated": LABEL})
        return result

    def _middle(self, key, hour, first, last, correction, known):
        metadata = {**last.metadata, "startStep": hour, "endStep": hour, "interpolated": LABEL}
        if key in CATEGORICAL:
            return type(last)(last.values, last.latitude, last.longitude, metadata)
        if not (np.array_equal(first.latitude, last.latitude) and np.array_equal(first.longitude, last.longitude)):
            raise ValueError(f"The two hours around +{hour} h have different grids for {key}")
        values = (first.values.astype(np.float64)+last.values)/2
        chart_names = {chart_name(name): i for i, name in enumerate(known["names"])}
        source = "pressure_msl" if key == "surface_pressure" else key
        if source not in chart_names:
            raise ValueError(f"No 3-hourly interpolation of {key}")
        index = chart_names[source]
        change = self._place(correction[index], last, 0.)
        if key.startswith("geopotential"):
            change = change*GRAVITY
        if key == "surface_pressure":
            change = change*np.clip(values/101300, .4, 1)
        values = values+change
        if not np.isfinite(values).all():
            raise ValueError(f"The interpolation of {key} at +{hour} h does not cover the area")
        if key.startswith("specific_humidity"):
            values = np.maximum(values, 0)
        return type(last)(values.astype(np.float32), last.latitude, last.longitude, metadata)

    @staticmethod
    def _place(area, like, outside):
        """An area array on the grid of ``like``, ``outside`` where the network has no answer."""
        full = np.full(like.values.shape, outside, np.float64)
        rows = {round(float(value), 3): i for i, value in enumerate(LATITUDE)}
        columns = {round(float(value), 3): i for i, value in enumerate(LONGITUDE)}
        row = [(i, rows[round(float(value), 3)]) for i, value in enumerate(like.latitude) if round(float(value), 3) in rows]
        column = [(i, columns[round(float(value) % 360, 3)]) for i, value in enumerate(like.longitude)
                  if round(float(value) % 360, 3) in columns]
        if row and column:
            full[np.ix_([i for i, _ in row], [i for i, _ in column])] = area[np.ix_([i for _, i in row], [i for _, i in column])]
        return full


_path_locks = {}


@contextmanager
def _machine_lock(path, client):
    """One process of this machine computes ``path``; the others wait for it, within their lead's time."""
    try:
        import fcntl
    except ImportError:      # Windows: threads only
        yield
        return
    from . import sources
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as handle:
        while True:
            sources.check_cancelled()
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                deadline = getattr(client, "deadline", None)
                if deadline is not None and time.monotonic() >= deadline:
                    raise SourceDeferred() from None
                time.sleep(.1)
        yield                # closing the file releases it, also when the process dies


@contextmanager
def claim(path):
    """Whether this process may do the work ``path`` stands for: False while another one of this machine does it."""
    try:
        import fcntl
    except ImportError:      # Windows: no lock between processes, everyone does all of it
        yield True
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True           # closing the file releases it, also when the process dies


def _keep(path, arrays):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name+f".{uuid.uuid4().hex}.tmp")
    with temporary.open("wb") as stream:
        npz.save(stream, **arrays)
    temporary.replace(path)


def _drop_old(directory, model, keep=2):
    """Only the newest cycles stay: a machine that lives longer than one run would fill its disk."""
    files = {}
    for path in directory.glob(f"{model}_*.npz"):
        files.setdefault(path.name.split("_")[1], []).append(path)
    for cycle in sorted(files)[:-keep]:
        for path in files[cycle]:
            path.unlink(missing_ok=True)


def _lock_for(path):
    with _lock:
        return _path_locks.setdefault(str(path), threading.Lock())
