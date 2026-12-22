"""Probe of the Google WeatherNext 3 buckets with our approved service account (12-23, user).

  gs://weathernext3_statistics_spatial  mean and percentiles of the surface fields; the bucket owner pays
  gs://weathernext3_spatial             64 members with 13 pressure levels; requester pays (us-east1), so
                                        every request is billed to GCP_PROJECT_ID

Prints the newest runs, the arrays of a store (shape, chunks, codecs) and object sizes, and decodes one
chunk to prove a read works. Actions logs are public, so neither the key, the account nor the project is
printed. Google's terms restrict values valid less than 1 h ago or later ("Real-Time Experimental Data"):
values are only read from a run old enough that its last lead is past (CC BY 4.0). Paid reads are capped.
"""
from datetime import datetime, timedelta, timezone
import json
import re
import time
from urllib.parse import quote

API = "https://storage.googleapis.com/storage/v1/b/"
SCOPE = "https://www.googleapis.com/auth/devstorage.read_only"
STORES = (("statistics", "weathernext3_statistics_spatial", "weathernext_3_0_0_statistics/zarr/2026_to_present/", False),
          ("members", "weathernext3_spatial", "weathernext_3_0_0/zarr/2026_to_present/", True))
RUN = re.compile(r"(\d{8})_(\d{2})hr")
PAST = timedelta(days=16)               # longer than the 360 h forecast
METADATA_MAX = 30_000_000
READ_MAX = {False: 80_000_000, True: 40_000_000}
SAMPLE = ("temperature_2m_mean", "total_precipitation_1hr_mean", "mean_sea_level_pressure_mean",
          "station_head_temperature_2m_mean", "temperature_2m", "temperature", "geopotential", "u_component_of_wind")
TIMEOUT = (15, 120)


class ProbeError(RuntimeError):
    pass


def scrubber(info, project):
    secrets = sorted({value for value in (project, info.get("project_id"), info.get("client_email"),
                                          info.get("client_id"), info.get("private_key_id")) if value},
                     key=len, reverse=True)

    def scrub(text):
        for secret in secrets:
            text = text.replace(secret, "***")
        return re.sub(r"[\w.+-]+@[\w.-]+", "***", text)
    return scrub


class Bucket:
    def __init__(self, session, name, project, scrub):
        self.session, self.name, self.project, self.scrub = session, name, project, scrub

    def get(self, path, params=None, headers=None):
        params = {**(params or {}), **({"userProject": self.project} if self.project else {})}
        try:
            response = self.session.get(API + self.name + "/o" + path, params=params, headers=headers, timeout=TIMEOUT)
        except Exception as error:
            raise ProbeError(type(error).__name__) from None  # its text may hold the URL
        if response.status_code not in (200, 206):
            try:
                message = response.json()["error"]["message"]
            except Exception:
                message = response.text
            raise ProbeError(f"HTTP {response.status_code}: {self.scrub(message)[:400]}")
        return response

    def list(self, prefix, delimiter="/", limit=20000):
        """(sub-prefixes, [(name, bytes, updated)]) under a prefix."""
        prefixes, items, token = [], [], None
        while True:
            params = {"prefix": prefix, "maxResults": 1000,
                      "fields": "nextPageToken,prefixes,items(name,size,updated)"}
            if delimiter:
                params["delimiter"] = delimiter
            if token:
                params["pageToken"] = token
            page = self.get("", params).json()
            prefixes += page.get("prefixes", [])
            items += [(item["name"], int(item["size"]), item["updated"]) for item in page.get("items", [])
                      if not item["name"].endswith("/")]  # folder markers
            token = page.get("nextPageToken")
            if not token or len(items) + len(prefixes) >= limit:
                return prefixes, items

    def read(self, name, cap):
        size = int(self.get("/" + quote(name, safe=""), {"fields": "size"}).json()["size"])
        if size > cap:
            raise ProbeError(f"{size} bytes is over the {cap} byte cap")
        return self.get("/" + quote(name, safe=""), {"alt": "media"}).content


def run_time(prefix):
    match = RUN.search(prefix.rstrip("/").rsplit("/", 1)[-1])
    return datetime.strptime("".join(match.groups()), "%Y%m%d%H").replace(tzinfo=timezone.utc) if match else None


def layout(meta):
    """(outer chunk, inner chunk or None, codec names) of a Zarr v3 array."""
    outer = meta["chunk_grid"]["configuration"]["chunk_shape"]
    inner, names = None, []
    for codec in meta.get("codecs", []):
        names.append(codec["name"])
        if codec["name"] == "sharding_indexed":
            inner = codec["configuration"]["chunk_shape"]
            names += [c["name"] for c in codec["configuration"].get("codecs", [])]
    return outer, inner, names


def arrays(bucket, root, emit):
    """name -> array metadata, from the consolidated root or from each array's own zarr.json."""
    meta = json.loads(bucket.read(root + "zarr.json", METADATA_MAX))
    if meta.get("consolidated_metadata"):
        found = meta["consolidated_metadata"]["metadata"]
    else:
        found = {}
        for prefix in bucket.list(root)[0]:
            try:
                found[prefix[len(root):].rstrip("/")] = json.loads(bucket.read(prefix + "zarr.json", METADATA_MAX))
            except ProbeError as error:
                emit({"event": "weathernext_array_failed", "array": prefix[len(root):], "error": str(error)})
    return {name: value for name, value in found.items() if value.get("node_type") == "array"}


def decode_chunk(bucket, root, name, meta, cap):
    """Mean, min and max of the first stored chunk of an array (a whole object, at most ``cap`` bytes)."""
    objects = sorted((item for item in bucket.list(f"{root}{name}/c/", None, 1)[1]), key=lambda item: item[0])
    if not objects:
        raise ProbeError("no chunk objects")
    first = objects[0][0]
    started = time.monotonic()
    body = bucket.read(first, cap)
    seconds = time.monotonic() - started
    # Not in the chart requirements; the workflow installs zarr for this command only.
    import asyncio
    import numpy as np
    import zarr
    from zarr.core.buffer import default_buffer_prototype
    store = zarr.storage.MemoryStore()
    prototype = default_buffer_prototype()

    async def fill():
        await store.set("zarr.json", prototype.buffer.from_bytes(json.dumps(meta).encode()))
        await store.set(first[len(root) + len(name) + 1:], prototype.buffer.from_bytes(body))
    asyncio.run(fill())
    index = [int(part) for part in first.rsplit("/c/", 1)[1].split("/")]
    outer = layout(meta)[0]
    where = tuple(slice(i * n, min((i + 1) * n, size)) for i, n, size in zip(index, outer, meta["shape"]))
    values = np.asarray(zarr.open_array(store, mode="r")[where], dtype="float64")
    return {"object": first[len(root):], "bytes": len(body), "seconds": round(seconds, 2),
            "shape": list(values.shape), "finite": int(np.isfinite(values).sum()),
            "mean": float(np.nanmean(values)), "min": float(np.nanmin(values)), "max": float(np.nanmax(values))}


def billed_project(session, name, project, info, scrub, emit):
    """GCP_PROJECT_ID, or the key's own project when Google does not know that value (a name, not an ID)."""
    own = info.get("project_id")
    try:
        Bucket(session, name, project, scrub).list("", limit=1)
    except ProbeError as error:
        emit({"event": "weathernext_project", "secret_is_key_project": project == own, "error": str(error),
              "looks_like_id": bool(re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project))})
        if own and project != own and "project" in str(error):
            return own
    return project


def probe_store(bucket, label, base, paid, emit, now, sample):
    prefixes = bucket.list(base)[0]
    runs = sorted((run_time(p), p) for p in prefixes if run_time(p))
    emit({"event": "weathernext_runs", "store": label, "count": len(runs), "other": len(prefixes) - len(runs),
          "oldest": [p[len(base):] for _, p in runs[:2]], "newest": [p[len(base):] for _, p in runs[-8:]]})
    if not runs:
        return
    main = [(at, p) for at, p in runs if at.hour % 6 == 0]
    for kind, (at, prefix) in (("latest", main[-1]), ("latest_interim", ([r for r in runs if r[0].hour % 6] or main)[-1])):
        root = prefix + "predictions.zarr/"
        items = bucket.list(root)[1]
        written = max((updated for *_, updated in items), default=None)
        emit({"event": "weathernext_run", "store": label, "kind": kind, "run": prefix[len(base):], "root_written": written,
              "root_files": [name[len(root):] for name, *_ in items]})
    found = arrays(bucket, main[-1][1] + "predictions.zarr/", emit)
    for name, meta in sorted(found.items()):
        outer, inner, codecs = layout(meta)
        attributes = meta.get("attributes", {})
        emit({"event": "weathernext_array", "store": label, "name": name, "dims": meta.get("dimension_names"),
              "shape": meta["shape"], "dtype": meta["data_type"], "chunk": outer, "inner": inner, "codecs": codecs,
              "units": attributes.get("units"), "long_name": attributes.get("long_name")})
    for name in [n for n in sample if n in found]:
        # Sizes and write times only: this run's values are still in the future.
        objects = bucket.list(f"{main[-1][1]}predictions.zarr/{name}/c/", None, 2000)[1]
        if objects:
            sizes = [size for _, size, _ in objects]
            emit({"event": "weathernext_chunks", "store": label, "name": name, "listed": len(objects),
                  "first": objects[0][0].rsplit("/c/", 1)[1], "last": objects[-1][0].rsplit("/c/", 1)[1],
                  "bytes": [min(sizes), sorted(sizes)[len(sizes) // 2], max(sizes)],
                  "written": [min(o[2] for o in objects), max(o[2] for o in objects)]})
    past = [item for item in main if item[0] <= now - PAST]
    if not past:
        emit({"event": "weathernext_no_past_run", "store": label})
        return
    root = past[-1][1] + "predictions.zarr/"
    old = arrays(bucket, root, emit)
    for name in [n for n in old if len(old[n]["shape"]) == 1][:8] + [n for n in sample if n in old]:
        try:
            emit({"event": "weathernext_read", "store": label, "run": past[-1][1][len(base):], "array": name,
                  **decode_chunk(bucket, root, name, old[name], READ_MAX[paid])})
        except Exception as error:
            emit({"event": "weathernext_read_failed", "store": label, "array": name,
                  "error": str(error) if isinstance(error, ProbeError) else type(error).__name__})


def probe(key_text, project, emit, *, now=None, session_for=None,
          sample=SAMPLE):
    """Returns the number of stores that could be read."""
    try:
        info = json.loads(key_text)
    except ValueError:
        raise SystemExit("GCP_SA_KEY is not a JSON key") from None
    scrub = scrubber(info, project)
    if session_for is None:
        def session_for(info):
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2 import service_account
            return AuthorizedSession(service_account.Credentials.from_service_account_info(info, scopes=[SCOPE]))
    readable = 0
    session = session_for(info)
    for label, name, base, paid in STORES:
        if paid and not project:
            emit({"event": "weathernext_skipped", "store": label, "error": "GCP_PROJECT_ID is not set"})
            continue
        if paid:
            project = billed_project(session, name, project, info, scrub, emit)
        try:
            probe_store(Bucket(session, name, project if paid else None, scrub), label, base, paid, emit,
                        now or datetime.now(timezone.utc), sample)
            readable += 1
        except ProbeError as error:
            emit({"event": "weathernext_failed", "store": label, "error": str(error)})
    return readable
