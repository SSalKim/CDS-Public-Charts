"""Every object name this project stores on R2, in one place.

An object kind is declared here once. The declaration is both the function that builds its keys and
the rule the R2 client (``r2.R2Client``) accepts, so a key cannot be built without being allowed.
Before 12-22 the allow-list was one regular expression in ``r2.py`` while the names were put together
in eight modules; four features were stored nowhere because the list was forgotten (#111, #124, #134,
#146), and only production showed it: dry runs and test stores accepted any name.

To store something new, add a line below and use it:

    THING = Kind("thing/{model}/{cycle}.json", model=MODEL, cycle=CYCLE)
    client.put(r2_keys.THING("gfs", "2026122200"), body, cache_control=...)

``tests/test_public_charts_r2_keys.py`` reads the production code and fails when an R2 write takes its
key from anywhere else. The viewer (SSalKim/CDS) and the Worker read these names: do not rename them.
"""
import re

from . import r2_refusals


class R2Error(RuntimeError):
    def __init__(self, message, *, operation=None, http_status=None):
        super().__init__(message)
        self.details = {key: value for key, value in
                        {"operation": operation, "http_status": http_status}.items() if value is not None}


class Field:
    """One variable part of a key: the text it may be, and how a value becomes that text."""

    def __init__(self, regex, to_text=str):
        self.regex, self.to_text = regex, to_text


class Kind:
    """A family of keys. Call it with the template's fields, in template order or by name."""

    def __init__(self, template, **fields):
        parts = re.split(r"\{(\w+)\}", template)   # literal, field, literal, ...
        self.template, self.fields, self.names = template, fields, parts[1::2]
        if set(self.names) != set(fields):
            raise ValueError(f"Fields do not match the template {template}")
        self.regex = "".join(f"(?:{fields[part].regex})" if n % 2 else re.escape(part)
                             for n, part in enumerate(parts))
        # Chart publication builds ~45,000 keys per snapshot, so the call itself does little.
        self._match = re.compile(self.regex).fullmatch
        self._format = "".join("{}" if n % 2 else part for n, part in enumerate(parts)).format
        self._to_text = {n: fields[name].to_text for n, name in enumerate(self.names) if fields[name].to_text is not str}

    def __call__(self, *values, **named):
        if named or len(values) != len(self.names):
            given = dict(zip(self.names, values), **named)
            if len(values) + len(named) != len(self.names) or set(given) != set(self.names):
                raise TypeError(f"{self.template} takes {', '.join(self.names)}")
            values = [given[name] for name in self.names]
        if self._to_text:
            values = [self._to_text[n](value) if n in self._to_text else value for n, value in enumerate(values)]
        key = self._format(*values)
        if not self._match(key):
            error = R2Error(f"Unexpected R2 object key: {key[:160]}", operation="key")
            r2_refusals.note(key, error)   # never reaches the client, so it is noted here
            raise error
        return key


MODEL = Field(r"[a-z]+[0-9]*")                                 # ecmwf01 is a model too
CYCLE = Field(r"\d{10}")                                        # YYYYMMDDHH
DAY = Field(r"\d{8}")
LEAD = Field(r"\d{3}", lambda hour: f"{int(hour):03}")
REV = Field(r"[a-f0-9]{12}")

# Charts (r2.py). The state/ objects live in the private bucket.
MANIFEST_INDEX = "manifest/index.json"
MANIFEST_RUN = Kind("manifest/runs/{model}/{cycle}.{rev}.json", model=MODEL, cycle=CYCLE, rev=Field(r"[a-f0-9]{16}"))
CHART_IMAGE = Kind("charts/{model}/{cycle}/{name}", model=MODEL, cycle=CYCLE, name=Field(r"[A-Za-z0-9_]+\.webp"))
# The images of one publication interval, one after another in one object (uploads.PackedUploads). Under charts/, so
# the bucket's four-day rule removes it like a single image. cloudflare/images.js and the viewer read it.
CHART_PACK = Kind("charts/pack/{day}/{digest}.bin", day=DAY, digest=Field(r"[a-f0-9]{16}"))
STATE = Kind("state/{name}.gz", name=Field(r"state\.json|manifest\.json"))
# Forecasts that may not be public before their time (verify/openmeteo.py, meteogram/weathernext.py).
# Private bucket only: the station pack, the upper-air box, and the Korea-box grid in the format of METEOGRAM_GRID.
STATE_GUEST_FORECAST = Kind("state/verify/{model}/{cycle}.json.gz", model=MODEL, cycle=CYCLE)
STATE_GUEST_UPPER = Kind("state/verify/upper/{model}/{cycle}.bin.gz", model=MODEL, cycle=CYCLE)    # as VERIFY_UPPER
# One lead of the averages such a box is cut from, for past runs (weathernext_past.py); deleted when the box is stored.
STATE_GUEST_FIELDS = Kind("state/verify/upper/{model}/{cycle}/f{lead}.npz", model=MODEL, cycle=CYCLE, lead=LEAD)
STATE_GUEST_GRID = Kind("state/meteogram/{model}/{cycle}.bin", model=MODEL, cycle=CYCLE)
# The ensemble-mean fields its charts are drawn from (weathernext_upper.py), private for the same reason.
STATE_CHART_FIELDS = Kind("state/charts/{model}/{cycle}/f{lead}.npz", model=MODEL, cycle=CYCLE, lead=LEAD)
# Why a task of the averages failed: its error type and message, read once by weathernext_cloud.py.
STATE_CHART_ERROR = Kind("state/charts/{model}/{cycle}/error{task}.txt", model=MODEL, cycle=CYCLE, task=Field(r"\d{2}"))
# The charts themselves, what is drawn, and what the month's averages have cost (weathernext_daily.py).
# cloudflare/private.js serves the charts and their index to people who signed in.
STATE_CHART_IMAGE = Kind("state/charts/{model}/{cycle}/{name}.webp", model=MODEL, cycle=CYCLE,
                         name=Field(r"\d{3}_[a-z0-9]+_(?:asia|hkor)"      # cycles before policy.IMAGE_PREFIX_CUTOVER
                                    r"|wn3_(?:asia|hkor)_[a-z0-9]+_s\d{3}_\d{10}_[a-f0-9]{16}"))
STATE_CHART_INDEX = Kind("state/charts/{model}/index.json", model=MODEL)
STATE_CHART_USAGE = Kind("state/charts/{model}/usage.json", model=MODEL)

# Ensemble charts (ensemble/daily.py): the runs, and one run's charts with their places in CHART_PACK objects.
ENSEMBLE_INDEX = "ensemble/index.json"
ENSEMBLE_RUN = Kind("ensemble/{model}/{cycle}.{rev}.json", model=MODEL, cycle=CYCLE, rev=Field(r"[a-f0-9]{16}"))

# Small status files the viewer and the Worker poll.
STATUS_RELEASES = "status/releases.json"
STATUS_COORDINATOR = "status/coordinator.json"
STATUS_SCHEDULE = "status/schedule.json"

# Weekly guidance (meteogram/). A station pack's revision also names the station list it was built from.
METEOGRAM_INDEX = "meteogram/index.json"
METEOGRAM_STATIONS = "meteogram/stations.json"
METEOGRAM_DEM = Kind("meteogram/dem.{rev}.bin", rev=REV)
METEOGRAM_GRID = Kind("meteogram/grid/{model}/{cycle}.{rev}.bin", model=MODEL, cycle=CYCLE, rev=REV)
METEOGRAM_PACK = Kind("meteogram/station/{model}/{cycle}.{rev}.json", model=MODEL, cycle=CYCLE,
                      rev=Field(r"[a-f0-9]{12}(?:-[a-f0-9]{8})?"))
# The +0 h values of a model's recent cycles (analysis.py).
METEOGRAM_ANALYSIS = Kind("meteogram/analysis/{model}.{rev}.bin", model=MODEL, rev=REV)
# Every station's hourly observations of the last days in one file, the station list, and which file is the current one
# (station_obs.py).
METEOGRAM_OBS_INDEX = "meteogram/obs.json"
METEOGRAM_OBS = Kind("meteogram/obs/{rev}.bin", rev=REV)
METEOGRAM_OBS_STATIONS = Kind("meteogram/obs/stations.{rev}.json", rev=REV)
METEOGRAM_SONDES = "meteogram/sondes.json.gz"   # radiosondes for the weekly guidance (sondes.py)

# Verification (verify/).
VERIFY_INDEX = "verify/index.json"
VERIFY_SUMMARY = "verify/summary.json"
VERIFY_STATIONS = "verify/stations.json"
VERIFY_STATIONS_WITH = Kind("verify/stations-{model}.json", model=MODEL)   # the same with a guest among the models
VERIFY_OBS = Kind("verify/obs/{kind}/{day}.json.gz", kind=Field(r"asos|sonde|tastat"), day=DAY)
VERIFY_FORECAST = Kind("verify/forecast/{day}.json.gz", day=DAY)
VERIFY_DEWPOINT = Kind("verify/dewpoint/{model}/{cycle}.json.gz", model=MODEL, cycle=CYCLE)   # in place of the pack's own
VERIFY_DAILY = Kind("verify/daily/{day}.json.gz", day=DAY)
# One station's scores for the verification page (its surface scores, and those of a radiosonde station), and the daily
# parts they are built from: "rank" (Day 1-7 sums) is kept, "lead" (sums per lead) only for the days of the lead-time curves.
VERIFY_STATION = Kind("verify/station/{station}.json", station=Field(r"\d{5}"))
VERIFY_SONDE = Kind("verify/sonde/{station}.json", station=Field(r"\d{5}"))
VERIFY_STATION_DAILY = Kind("verify/station-daily/{part}/{day}.json.gz", part=Field(r"rank|lead|sonde-rank|sonde-lead"), day=DAY)
VERIFY_UPPER = Kind("verify/upper/{model}/{cycle}.{rev}.bin.gz", model=MODEL, cycle=CYCLE, rev=REV)

# Decoded source fields one job hands to the next (deleted after a day or two).
STAGE_ECMWF_LEAD = Kind("stage/ecmwf/{cycle}/{kind}-{lead}.npz", cycle=CYCLE, kind=Field(r"mg|asia|nhem|isen"), lead=LEAD)
STAGE_ECMWF_DONE = Kind("stage/ecmwf/{cycle}/done.json", cycle=CYCLE)
STAGE_GRIB = Kind("stage/grib/{model}/{cycle}/f{lead}.npz", model=MODEL, cycle=CYCLE, lead=LEAD)

# Everything declared above, by name. Keep this below the last declaration.
KINDS = {name: value for name, value in list(globals().items())
         if name.isupper() and (isinstance(value, Kind) or isinstance(value, str) and "/" in value)}
PATTERN = re.compile("|".join((kind.regex if isinstance(kind, Kind) else re.escape(kind)) + r"\Z"
                              for kind in KINDS.values()))


def check(key, operation=None):
    """``key`` itself when it is a declared name, else the error a refused R2 request raises."""
    if not PATTERN.fullmatch(key):
        raise R2Error(f"Unexpected R2 object key: {str(key)[:160]}", operation=operation)
    return key
