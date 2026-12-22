"""WeatherNext 3 station forecasts from Open-Meteo's free API, for the scores only (12-22, user).

Open-Meteo keeps no past runs of this model, so a run that is not fetched while it is the latest one (about
9.5 h after its init time until the next run, 6 h later) is lost. The hourly verification run fetches it.

Google's terms: values for a time less than 1 h ago or in the future ("Real-Time Experimental Data") may not be
passed on; older ones are CC BY 4.0. So the forecasts are stored in the *private* bucket only, no log line
carries a value, and ``scores`` uses a value only ``PUBLIC_AFTER`` its valid time.

Surface fields of the ensemble mean only: no members, no pressure levels and no grid elevation (12-22: the
answer does not change with ``elevation=``), so its 2 m temperature cannot be corrected for height.
"""
from datetime import datetime, timedelta, timezone
import json
import math

MODEL = "weathernext"
API = "https://ensemble-api.open-meteo.com/"
API_MODEL = "google_weathernext3_ensemble_mean"
ATTRIBUTION = "Weather data by Open-Meteo.com (CC BY 4.0), Google WeatherNext 3 ensemble mean"
UNITS = {"temperature_2m": "°C", "dew_point_2m": "°C", "pressure_msl": "hPa", "precipitation": "mm",
         "wind_speed_10m": "m/s", "wind_direction_10m": "°"}
LAST_LEAD = 360
CYCLES = ("00", "12")
BATCH = 50                               # stations of one request (the free limit counts stations: 10,000 a day)
SETTLED = timedelta(minutes=10)          # Open-Meteo: its servers agree about 10 minutes after a run is announced
PUBLIC_AFTER = timedelta(hours=1)
TIMEOUT = (15, 90)


class OpenMeteoError(RuntimeError):
    pass


def _json(session, url, params=None):
    try:
        response = session.get(url, params=params, timeout=TIMEOUT)
    except Exception as error:
        raise OpenMeteoError(f"no answer ({type(error).__name__})") from None
    if response.status_code != 200:
        raise OpenMeteoError(f"HTTP {response.status_code}")
    try:
        return json.loads(response.content)
    except ValueError:
        raise OpenMeteoError("the answer is not JSON") from None


def latest_run(session):
    """(init time, time it became available) of the newest run."""
    meta = _json(session, f"{API}data/{API_MODEL}/static/meta.json")
    try:
        start, available = (datetime.fromtimestamp(int(meta[name]), timezone.utc)
                            for name in ("last_run_initialisation_time", "last_run_availability_time"))
    except (KeyError, TypeError, ValueError):
        raise OpenMeteoError("meta.json has no run time") from None
    if start.hour % 6 or start.minute or start.second:
        raise OpenMeteoError("the run time is not a 6-hourly one")
    return start, available


def _number(value, digits):
    return round(float(value), digits) if isinstance(value, (int, float)) and math.isfinite(value) else None


def station_series(answer, start):
    """One station of the answer in the shape of a meteogram station pack. Lead 0 belongs to the run before."""
    hourly, units = answer.get("hourly") or {}, answer.get("hourly_units") or {}
    wrong = [name for name, unit in UNITS.items() if units.get(name) != unit or not isinstance(hourly.get(name), list)]
    if wrong:
        raise OpenMeteoError(f"unexpected field or unit: {', '.join(wrong)}")
    origin = int(start.timestamp())
    at = {(time - origin) // 3600: k for k, time in enumerate(hourly.get("time") or []) if (time - origin) % 3600 == 0}
    def column(name, digits):
        values = hourly[name]
        return [_number(values[at[lead]], digits) if lead in at and at[lead] < len(values) else None
                for lead in range(1, LAST_LEAD + 1)]
    speed, direction = column("wind_speed_10m", 3), column("wind_direction_10m", 3)
    # The mean speed with the direction of the mean vector, as the weekly guidance draws it.
    wind = [(None, None) if None in pair else (-pair[0] * math.sin(math.radians(pair[1])),
                                               -pair[0] * math.cos(math.radians(pair[1])))
            for pair in zip(speed, direction)]
    return {"grid": {"lat": _number(answer.get("latitude"), 4), "lon": _number(answer.get("longitude"), 4), "terrain_m": None},
            "t2m": column("temperature_2m", 2), "td2m": column("dew_point_2m", 2), "mslp": column("pressure_msl", 2),
            "precip": column("precipitation", 2), "u10": [_number(u, 2) for u, _ in wind], "v10": [_number(v, 2) for _, v in wind]}


def fetch(session, stations, start):
    """The station pack of the run that started at ``start``, which must be the latest one before and after."""
    ids = list(stations)
    hour = lambda lead: (start + timedelta(hours=lead)).strftime("%Y-%m-%dT%H:%M")
    result = {}
    for first in range(0, len(ids), BATCH):
        batch = ids[first:first + BATCH]
        answers = _json(session, f"{API}v1/ensemble", {
            "latitude": ",".join(f"{stations[i]['lat']:.4f}" for i in batch),
            "longitude": ",".join(f"{stations[i]['lon']:.4f}" for i in batch),
            "elevation": ",".join("nan" for _ in batch), "models": API_MODEL, "hourly": ",".join(UNITS),
            "wind_speed_unit": "ms", "timeformat": "unixtime", "timezone": "GMT",
            "start_hour": hour(0), "end_hour": hour(LAST_LEAD)})
        answers = answers if isinstance(answers, list) else [answers]
        if len(answers) != len(batch):
            raise OpenMeteoError(f"{len(answers)} stations in the answer to {len(batch)}")
        result.update({i: station_series(answer, start) for i, answer in zip(batch, answers)})
    if latest_run(session)[0] != start:
        raise OpenMeteoError("a new run arrived during the download")
    # Every lead of the run must be there: a partly updated server would leave the run before in the gaps.
    short = [i for i, series in result.items() if None in series["t2m"]]
    if short:
        raise OpenMeteoError(f"{len(short)} stations without every lead")
    return {"format": 1, "model": MODEL, "cycle": start.strftime("%Y%m%d%H"), "leads": list(range(1, LAST_LEAD + 1)),
            "attribution": ATTRIBUTION, "stations": result}
