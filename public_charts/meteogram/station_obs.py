"""Hourly observations of every KMA station, ASOS and AWS alike, for the weekly guidance (12-30, user).

One file holds the last ``KEEP_DAYS`` days of all stations and is written anew every hour; a reader asks for the bytes of
its station. ``meteogram/obs.json`` names the current file and the station list. The verification keeps its own ASOS days
(``verify/obs/asos``).

File layout (little-endian):
  0   8 bytes  magic b"CDSMOBS1"
  8   uint32   header length H
  12  H bytes  UTF-8 JSON header: start (UTC hour, YYYYMMDDHH), hours, stations, fields, missing, withheld, station_bytes, snow
  data_offset = 12 + H rounded up to 8
  data: int16[fields][hours] of each station, in the header's order
A value KMA withholds (``mqc``) or that is plainly a dropout is stored as ``-(value) + withheld``, so that it comes back
when it is released; a reader takes everything below ``withheld_below`` as no value. ``snow`` marks the hours whose snow
depth was read ("1"), as each of them is a request of its own.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import struct
import threading
import time

import numpy as np
import requests

from .. import apihub_aux, r2_keys
from . import mqc, stations as station_list

HOURLY_URL = "https://apihub-pub.kma.go.kr/api/typ01/url/awsh.php"
SNOW_URL = "https://apihub-pub.kma.go.kr/api/typ01/url/kma_snow1.php"
STATIONS_URL = "https://apihub-pub.kma.go.kr/api/typ01/url/stn_inf.php"
MAGIC, FORMAT = b"CDSMOBS1", 1
KST = timedelta(hours=9)
HOUR = timedelta(hours=1)
# The forecasts are kept 14 days and the page shows three days before one.
KEEP_DAYS = 18
AGAIN_HOURS = 24            # read anew every hour: late reports, and what KMA itself has withheld since
SNOW_AGAIN = 3
SNOW_CALLS = 60             # a run; the first ones fill the days before, newest first
SNOW_WORKERS = 4
STATIONS_EVERY = timedelta(hours=24)
MISSING = -32768
WITHHELD, WITHHELD_BELOW = -3000, -2000
# name, scale, the hourly report's column, limits, the MQC element
FIELDS = (("ta", 0.1, "TA", (-50, 50), "ta"), ("hm", 0.1, "HM", (0, 100), "hm"), ("ps", 0.1, "PS", (900, 1080), "pa"),
          ("ws", 0.1, "WS", (0, 75), "ws"), ("wd", 0.1, "WD", (0, 360), "wd"), ("rnd", 0.1, "RN_DAY", (0, 1500), "rnd"),
          ("sd", 0.1, None, (0, 500), "sd"))
NAMES = tuple(field[0] for field in FIELDS)
SNOW = NAMES.index("sd")
# A depth that is 0 an hour later and back to DROPOUT_BACK of it within some hours was never gone: from 2 cm within 6 hours
# (350, 12-30: 46.7, 0, 0, 46.8), from 5 cm within 36 (695, 12-19: 22.4, 23 hours of 0, 22.0). No 5 cm melt in an hour,
# so while the newest hours are such zeros they are hidden too. Counting them would add the old snow as new each time.
DROPOUTS = ((50, 36), (20, 6))
DROPOUT_BACK = 0.85
# KMA stalls now and then in the middle of an answer; the others take 0.3 to 2 s.
TIMEOUT, ATTEMPTS = (4, 6), 4
FRESH, IMMUTABLE = "no-cache", "public, max-age=31536000, immutable"


class ObsError(RuntimeError):
    """A request failed; the message never holds its URL."""


def _hour(text):
    return datetime.strptime(text, "%Y%m%d%H").replace(tzinfo=timezone.utc)


def _kst(when):
    return (when + KST).strftime("%Y%m%d%H%M")


def fetch(session, url, params, keys, *, emit, label, end="#7777END", sleep=time.sleep):
    """The whole text of an answer. Never logs the URL, which holds the key."""
    ask = lambda key: session.get(apihub_aux.rehost(url, key), params={**params, "authKey": key}, timeout=TIMEOUT)
    reason = ""
    for attempt in range(ATTEMPTS):
        if attempt:
            sleep(attempt)
        try:
            response = apihub_aux.ask_small(ask, keys, emit)
        except requests.RequestException as error:
            reason = type(error).__name__
            continue
        if response.status_code != 200:
            reason = f"HTTP {response.status_code} {apihub_aux.refusal(response, keys)}".strip()
            if response.status_code not in (429, 500, 502, 503, 504):
                break
            continue
        text = station_list.decode_text(response.content)
        if end in text[-200:]:
            return text
        reason = "cut short"
    raise ObsError(f"{label}: {reason}")


def limited(value, field):
    low, high = field[3]
    return round(value / field[1]) if low <= value <= high else MISSING


def parse_hourly(text):
    """{UTC hour: {station: [int16 of every field but the snow]}} from awsh.php."""
    columns, result = None, {}
    for line in text.splitlines():
        words = line.lstrip("# ").split()
        if line.startswith("#"):
            if words[:2] == ["YYMMDDHHMI", "STN"]:
                columns = [words.index(field[2]) for field in FIELDS[:SNOW]]
            continue
        if columns is None or len(words) <= max(columns) or not re.fullmatch(r"\d{10}00", words[0]):
            continue
        when = _hour(words[0][:10]) - KST
        try:
            values = [limited(float(words[column]), field) for column, field in zip(columns, FIELDS)]
        except ValueError:
            continue
        result.setdefault(when, {})[int(words[1])] = values
    if columns is None:
        raise ObsError("hourly: no column line")
    return result


def parse_snow(text, when):
    """{station: int16 depth} at one hour from kma_snow1.php; a negative depth is a gauge without a value."""
    result, stamp = {}, _kst(when)
    for line in text.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 7 or parts[0] != stamp or not parts[1].isdigit():
            continue
        try:
            result[int(parts[1])] = limited(float(parts[6]), FIELDS[SNOW])
        except ValueError:
            continue
    return result


def parse_stations(text):
    """[{id, stn, name, group, lat, lon, elevation_m, address}] from stn_inf.php?inf=AWS, which lists ASOS as well."""
    places = station_list.parse_stn_inf(text)
    result = {}      # the last row of a station is the current one
    for line in text.splitlines():
        words = line.split()
        if not words or not words[0].isdigit() or int(words[0]) not in places:
            continue
        place = places[int(words[0])]
        zone = next((k for k, word in enumerate(words) if re.fullmatch(r"\d\d[A-H]\d{5}", word)), None)
        # FCT_ID, LAW_ID, BASIN, then the address
        address = " ".join(words[zone + 3:]) if zone else ""
        result[int(words[0])] = {"id": words[0], "stn": int(words[0]), "name": place.get("kma_name") or words[0],
                       "group": station_list.centre(words[zone]) if zone else None, "lat": place["lat"], "lon": place["lon"],
                       "elevation_m": place["elevation_m"], "address": address}
    return [result[number] for number in sorted(result)]


class Table:
    """int16[station, field, hour]; ``start`` is the first hour."""

    def __init__(self, start, hours, numbers=(), values=None, snow=None):
        self.start, self.hours, self.numbers = start, hours, list(numbers)
        self.values = values if values is not None else np.full((len(self.numbers), len(FIELDS), hours), MISSING, dtype=np.int16)
        self.snow = snow if snow is not None else np.zeros(hours, dtype=bool)
        self.rows = {number: k for k, number in enumerate(self.numbers)}

    @property
    def times(self):
        return [self.start + k * HOUR for k in range(self.hours)]

    def moved(self, start, hours, numbers):
        """The same values for another period, with room for the stations ``numbers`` too."""
        new = Table(start, hours, sorted({*self.numbers, *numbers}))
        shift = round((start - self.start) / HOUR)
        first, last = max(0, shift), min(self.hours, shift + hours)
        if first < last:
            rows = [new.rows[number] for number in self.numbers]
            new.values[rows, :, first - shift:last - shift] = self.values[:, :, first:last]
            new.snow[first - shift:last - shift] = self.snow[first:last]
        return new

    def set_hour(self, when, stations):
        k = round((when - self.start) / HOUR)
        if 0 <= k < self.hours:
            for number, values in stations.items():
                self.values[self.rows[number], :SNOW, k] = values

    def set_snow(self, when, depths):
        """Only of stations with an hourly report: the others have no guidance."""
        k = round((when - self.start) / HOUR)
        for number, depth in depths.items():
            if number in self.rows:
                self.values[self.rows[number], SNOW, k] = depth
        self.snow[k] = True

    def reveal(self):
        held = (self.values < WITHHELD_BELOW) & (self.values != MISSING)
        self.values[held] = WITHHELD - self.values[held]
        return held

    def hide(self, mask):
        mask = mask & (self.values != MISSING)
        self.values[mask] = WITHHELD - self.values[mask]

    def withhold(self, records):
        """Hide what the MQC records withhold, and nothing else."""
        self.reveal()
        mask = np.zeros(self.values.shape, dtype=bool)
        at = {name: [k for k, field in enumerate(FIELDS) if field[4] == name] for name in mqc.ELEMENTS}
        known = [record for record in records if record["station"] in self.rows]
        for (number, when), elements in mqc.withheld(known, self.times).items():
            for name in elements:
                mask[self.rows[number], at[name], round((when - self.start) / HOUR)] = True
        mask[:, SNOW] |= dropouts(np.where(mask[:, SNOW], MISSING, self.values[:, SNOW]))
        self.hide(mask)

    def encode(self):
        header = {"format": FORMAT, "start": self.start.strftime("%Y%m%d%H"), "hours": self.hours, "stations": self.numbers,
                  "fields": [{"name": field[0], "scale": field[1]} for field in FIELDS], "missing": MISSING, "withheld": WITHHELD,
                  "withheld_below": WITHHELD_BELOW, "station_bytes": len(FIELDS) * self.hours * 2,
                  "snow": "".join("1" if read else "0" for read in self.snow)}
        text = json.dumps(header, separators=(",", ":")).encode()
        start = len(MAGIC) + 4 + len(text)
        return MAGIC + struct.pack("<I", len(text)) + text + b"\0" * (-start % 8) + self.values.astype("<i2").tobytes()

    @classmethod
    def decode(cls, blob):
        if blob[:8] != MAGIC:
            raise ValueError("Not a station observation file")
        length = struct.unpack("<I", blob[8:12])[0]
        header = json.loads(blob[12:12 + length].decode())
        if header["format"] != FORMAT or [field["name"] for field in header["fields"]] != list(NAMES):
            raise ValueError("Station observation fields changed")
        shape = (len(header["stations"]), len(FIELDS), header["hours"])
        values = np.frombuffer(blob, dtype="<i2", offset=(12 + length + 7) // 8 * 8, count=int(np.prod(shape)))
        return cls(_hour(header["start"]), header["hours"], header["stations"], values.reshape(shape).astype(np.int16),
                   np.array([mark == "1" for mark in header["snow"]]))


def dropouts(depth):
    """Mask of the hours at which a snow depth is 0 between two like ones (int16[station, hour])."""
    mask = np.zeros(depth.shape, dtype=bool)
    end = depth.shape[1]
    for row, k in zip(*np.nonzero((depth[:, :-1] >= DROPOUTS[-1][0]) & (depth[:, 1:] == 0))):
        before = depth[row, k]
        hours = next(hours for least, hours in DROPOUTS if before >= least)
        back = next((later for later in range(k + 2, min(k + 2 + hours, end)) if depth[row, later] > 0), None)
        if back is None and before >= DROPOUTS[0][0] and end - (k + 1) <= hours:
            back = end
        if back is not None and (back == end or depth[row, back] >= before * DROPOUT_BACK):
            mask[row, k + 1:back] = depth[row, k + 1:back] == 0
    return mask


class StationObs:
    """One hourly pass. Every part keeps what is stored when its request fails."""

    def __init__(self, storage, session, auth_key, *, now, emit, sleep=time.sleep, workers=SNOW_WORKERS):
        self.storage, self.session, self.keys = storage, session, apihub_aux.key_list(auth_key)
        self.now, self.emit, self.sleep, self.workers = now, emit, sleep, workers
        self.failures = []

    def ask(self, url, params, label, **options):
        return fetch(self.session, url, params, self.keys, emit=self.emit, label=label, sleep=self.sleep, **options)

    def attempt(self, work, *arguments):
        try:
            return work(*arguments)
        except (ObsError, mqc.MqcError) as error:
            self.failures.append(str(error)[:200])
            return None

    def run(self):
        index = self.json(r2_keys.METEOGRAM_OBS_INDEX) or {}
        old = self.storage.get(index["key"]) if index.get("key") else None
        try:
            table = Table.decode(old) if old else None
        except ValueError as error:      # another layout: start again
            self.emit({"event": "station_obs_restart", "detail": str(error)})
            table = None
        last = self.now.replace(minute=0, second=0, microsecond=0)
        hours = KEEP_DAYS * 24
        start = last - (hours - 1) * HOUR
        since = max(start, min(last, table.start + (table.hours - 1) * HOUR) - (AGAIN_HOURS - 1) * HOUR) if table else start
        reports = self.attempt(self.hourly, since)
        if reports is None and table is None:
            return self.finish(None)
        table = (table or Table(start, hours)).moved(start, hours, {number for row in (reports or {}).values() for number in row})
        for when, row in (reports or {}).items():
            table.set_hour(when, row)
        self.snow(table, last)
        records = self.attempt(self.mqc_records, start)
        if records is not None:
            table.withhold(records)
        return self.finish(index, table, records is not None)

    def hourly(self, since):
        # tm1 alone: the answer runs to the newest hour, whatever tm2 says.
        return parse_hourly(self.ask(HOURLY_URL, {"tm1": _kst(since), "tm2": _kst(self.now), "stn": "0", "help": "0"}, "hourly"))

    def mqc_records(self, start):
        first = start - timedelta(days=mqc.LOOKBACK_DAYS)
        return mqc.parse(self.ask(mqc.LIST_URL, {"tm1": _kst(first) + "00", "tm2": _kst(self.now) + "59", "stn": "0", "help": "1"},
                                  "mqc", end=mqc.END))

    def snow(self, table, last):
        """The newest hours again, then the hours not read yet."""
        times = [when for when in reversed(table.times) if when <= last]
        wanted = [when for n, when in enumerate(times) if n < SNOW_AGAIN or not table.snow[round((when - table.start) / HOUR)]][:SNOW_CALLS]
        stop = threading.Event()

        def read(when):
            if stop.is_set():
                return None
            depths = self.attempt(lambda: parse_snow(self.ask(SNOW_URL, {"sd": "tot", "tm": _kst(when), "help": "0"}, "snow"), when))
            if depths is None:
                stop.set()     # the host does not answer: leave the rest to the next run
            return depths

        with ThreadPoolExecutor(self.workers) as pool:
            for when, depths in zip(wanted, pool.map(read, wanted)):
                if depths:
                    table.set_snow(when, depths)

    def stations(self, index):
        """The key of the station list, read anew once a day."""
        held = index.get("stations")
        if held and self.now - datetime.fromisoformat(index["stations_at"]) < STATIONS_EVERY:
            return held, index["stations_at"]
        text = self.attempt(self.ask, STATIONS_URL, {"inf": "AWS", "stn": "", "tm": _kst(self.now), "help": "1"}, "stations")
        found = parse_stations(text) if text else []
        if not found:
            return held, index.get("stations_at")
        body = json.dumps({"format": 1, "stations": found}, ensure_ascii=False, separators=(",", ":")).encode()
        key = r2_keys.METEOGRAM_OBS_STATIONS(hashlib.sha256(body).hexdigest()[:12])
        if key != held:
            self.storage.put(key, body, cache_control=IMMUTABLE, content_type="application/json")
        return key, self.now.isoformat(timespec="seconds")

    def finish(self, index, table=None, checked=False):
        event = {"event": "station_obs", "failures": self.failures}
        if table is not None:
            list_key, list_at = self.stations(index)
            blob = table.encode()
            key = r2_keys.METEOGRAM_OBS(hashlib.sha256(blob).hexdigest()[:12])
            if key != index.get("key"):
                self.storage.put(key, blob, cache_control=IMMUTABLE, content_type="application/octet-stream")
            held = table.values[:, 0] > MISSING
            newest = table.times[int(np.nonzero(held.any(axis=0))[0][-1])] if held.any() else None
            new = {"format": 1, "key": key, "previous": index.get("previous") if key == index.get("key") else index.get("key"),
                   "stations": list_key, "stations_at": list_at, "newest": newest and newest.strftime("%Y%m%d%H"),
                   # False: the list did not come, so the newest hours are as KMA sent them
                   "mqc": checked, "updated_at": self.now.isoformat(timespec="seconds")}
            self.storage.put(r2_keys.METEOGRAM_OBS_INDEX, json.dumps(new, separators=(",", ":")).encode(), cache_control=FRESH,
                             content_type="application/json")
            # The file before stays for readers that hold the index of an hour ago; the one before that goes.
            for name in ("previous", "stations"):
                gone = index.get(name)
                if gone and gone not in (new["key"], new["previous"], new["stations"]):
                    self.storage.delete(gone)
            event.update(stations=len(table.numbers), bytes=len(blob), newest=new["newest"], mqc=checked,
                         withheld=int(((table.values < WITHHELD_BELOW) & (table.values != MISSING)).sum()),
                         snow_hours=int(table.snow.sum()))
        self.emit(event)
        return event

    def json(self, key):
        body = self.storage.get(key)
        return None if body is None else json.loads(body)
