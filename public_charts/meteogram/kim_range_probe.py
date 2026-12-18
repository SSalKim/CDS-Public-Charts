"""Can the KIM global 1 h files be read in part? (user question 12-17)

The global files are NetCDF-4 with gzip chunks of 270 x 540 points (checked on an uploaded
``g576_v091_glob_etc.2byte.1hr.ft134.2026121712.nc``, 340 MB): the meteogram box falls inside one
chunk per variable, so with HTTP Range only a few hundred kB per lead would be needed. This asks
APIHUB whether it honours Range, then opens the etc 1 h file and the ``prs.upper7`` file through
Range reads (fsspec + h5py), lists the upper7 contents and times one boxed read.

Only status, headers, sizes, timings and NetCDF metadata are printed; the key is scrubbed.
"""
import json
import time

import requests

BASE = "https://apihub-pub.kma.go.kr/api/typ06/url/nwp_file_down.php"


def files(tmfc, lead):
    return {"etc_1hr": f"g576_v091_glob_etc.2byte.1hr.ft{lead:03}.{tmfc}.nc",
            "prs_upper7": f"g576_v091_glob_prs.2byte.upper7.ft{lead:03}.{tmfc}.nc",
            "prs": f"g576_v091_glob_prs.2byte.ft{lead:03}.{tmfc}.nc"}


def probe(session, key, *, now=None, emit=print, sleep=time.sleep, tmfc="2026121712", lead=134):
    emit(json.dumps({"event": "kim_range_probe_start", "tmfc": tmfc, "lead": lead}))
    for label, name in files(tmfc, lead).items():
        for byte_range in ("bytes=0-1023", "bytes=1000000-1001023"):
            started = time.monotonic()
            try:
                response = session.get(BASE, params={"file": name, "authKey": key}, headers={"Range": byte_range},
                                       timeout=(10, 60), stream=True)
                with response:
                    chunk = next(response.iter_content(4096), b"")
                    emit(json.dumps({"event": "kim_range_head", "file": label, "range": byte_range,
                                     "status": response.status_code, "content_length": response.headers.get("Content-Length"),
                                     "content_range": response.headers.get("Content-Range"),
                                     "accept_ranges": response.headers.get("Accept-Ranges"),
                                     "first": chunk[:8].hex(), "seconds": round(time.monotonic() - started, 2)}))
            except requests.RequestException as error:
                emit(json.dumps({"event": "kim_range_head", "file": label, "error": type(error).__name__}))
    # 12-17: APIHUB ignores Range (200 with the whole file), so time full downloads instead.
    import os
    import tempfile
    for label in ("prs_upper7", "etc_1hr"):
        with tempfile.TemporaryDirectory() as work:
            target = os.path.join(work, "x.nc")
            started = time.monotonic()
            try:
                response = session.get(BASE, params={"file": files(tmfc, lead)[label], "authKey": key},
                                        timeout=(10, 600), stream=True)
                size = 0
                with response, open(target, "wb") as stream:
                    for chunk in response.iter_content(1 << 20):
                        stream.write(chunk)
                        size += len(chunk)
                emit(json.dumps({"event": "kim_full_get", "file": label, "bytes": size,
                                 "seconds": round(time.monotonic() - started, 1)}))
                list_file(target, label, emit)
            except Exception as error:
                emit(json.dumps({"event": "kim_range_failed", "file": label, "error": type(error).__name__,
                                 "detail": str(error).replace(key, "***")[:200]}))


def list_file(target, label, emit):
    import h5py
    import numpy as np
    with h5py.File(target, "r") as data:
        for item, variable in data.items():
            if not isinstance(variable, h5py.Dataset):
                continue
            record = {"event": "kim_var", "file": label, "name": item, "shape": list(variable.shape),
                      "long_name": variable.attrs.get("long_name"), "units": variable.attrs.get("units")}
            if variable.ndim == 1 and variable.size < 200:
                record["values"] = np.asarray(variable[()]).round(5).tolist()
            emit(json.dumps(record, default=lambda value: value.decode() if isinstance(value, bytes) else str(value)))


class Counting:
    """A file-like object over HTTP Range requests (read-only, seekable)."""

    def __init__(self, session, key, name, size):
        self.session, self.key, self.name, self.size = session, key, name, size
        self.position = self.requests = self.bytes = 0
        self.cache = {}

    def seekable(self):
        return True

    def readable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        self.position = offset if whence == 0 else self.position + offset if whence == 1 else self.size + offset
        return self.position

    def read(self, count=-1):
        if count is None or count < 0:
            count = self.size - self.position
        block = 1 << 18
        first, last = self.position // block, (self.position + count - 1) // block
        data = b""
        for index in range(first, last + 1):
            if index not in self.cache:
                start = index * block
                response = self.session.get(BASE, params={"file": self.name, "authKey": self.key},
                                            headers={"Range": f"bytes={start}-{min(start + block, self.size) - 1}"},
                                            timeout=(10, 60))
                if response.status_code != 206:
                    raise RuntimeError(f"range status {response.status_code}")
                self.cache[index] = response.content
                self.requests += 1
                self.bytes += len(response.content)
            data += self.cache[index]
        offset = self.position - first * block
        result = data[offset:offset + count]
        self.position += len(result)
        return result


def describe(session, key, name, label, emit):
    import h5py
    import numpy as np
    response = session.get(BASE, params={"file": name, "authKey": key}, headers={"Range": "bytes=0-0"}, timeout=(10, 60))
    total = response.headers.get("Content-Range", "").rpartition("/")[2]
    if response.status_code != 206 or not total.isdigit():
        emit(json.dumps({"event": "kim_range_unsupported", "file": label, "status": response.status_code}))
        return
    stream = Counting(session, key, name, int(total))
    started = time.monotonic()
    with h5py.File(stream, "r") as data:
        emit(json.dumps({"event": "kim_range_open", "file": label, "size": int(total), "requests": stream.requests,
                         "bytes": stream.bytes, "seconds": round(time.monotonic() - started, 1)}))
        for item, variable in data.items():
            if isinstance(variable, h5py.Dataset):
                record = {"event": "kim_range_var", "file": label, "name": item, "shape": list(variable.shape),
                          "chunks": variable.chunks, "long_name": variable.attrs.get("long_name"),
                          "units": variable.attrs.get("units")}
                if item in ("levs", "lev", "ilevs", "time") and variable.size < 200:
                    record["values"] = np.asarray(variable[()]).round(5).tolist()
                emit(json.dumps(record, default=lambda value: value.decode() if isinstance(value, bytes) else str(value)))
        name2d = "t2m" if "t2m" in data else next((n for n, v in data.items() if isinstance(v, h5py.Dataset) and v.ndim >= 3), None)
        if name2d:
            lat, lon = data["lats"][()], data["lons"][()]
            rows = np.flatnonzero((lat >= 33) & (lat <= 38.7))
            cols = np.flatnonzero((lon >= 124.5) & (lon <= 132))
            before, started = (stream.requests, stream.bytes), time.monotonic()
            variable = data[name2d]
            index = (0,) * (variable.ndim - 2) + (slice(rows[0], rows[-1] + 1), slice(cols[0], cols[-1] + 1))
            values = variable[index]
            emit(json.dumps({"event": "kim_range_box", "file": label, "variable": name2d, "shape": list(values.shape),
                             "requests": stream.requests - before[0], "bytes": stream.bytes - before[1],
                             "seconds": round(time.monotonic() - started, 2)}))
