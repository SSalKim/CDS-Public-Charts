"""Publish the public manifest to Cloudflare R2 as a small index plus per-run fragments.

Readers poll ``manifest/index.json`` (tiny, short cache) and fetch a run fragment only
when its revision changes.  Fragments are content-addressed and never overwritten, so
the index is the single switch that makes a new revision visible.

This module only ever runs on the GitHub-hosted coordinator.  The compute helper must
never receive R2 credentials (see ``public_charts_helper.main``).
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import re
import threading
import time
from urllib.parse import quote

import requests

from . import policy, r2_keys, r2_refusals
from .r2_keys import R2Error

SCHEMA = 2
INDEX_KEY = r2_keys.MANIFEST_INDEX
INDEX_CACHE = "public, max-age=15"
IMMUTABLE_CACHE = "public, max-age=31536000, immutable"
# Never above the coordinator's --publish-interval-seconds (20): a longer spacing defers every other
# snapshot. At 30 s, charts reached the page's index a median 35 s after their encode while the log said
# 20 s (12-20/21, 18,147 charts). 15 s until 12-22; 20 s writes about a fifth fewer index and fragment
# objects (R2 Class A, free below 1 M a month) for ~3 s of median delay.
MIN_INDEX_SECONDS = 20
# The bucket's lifecycle rule deletes manifest/runs/ objects two days after upload, while a run whose
# charts do not change keeps its revision for as long as it is retained (CMC: five 12-hourly cycles).
# The index records when each listed fragment was last uploaded, and a fragment is uploaded again
# once that is this old, so every listed fragment stays at least a day inside the rule. Before this
# every process re-uploaded all ~55 fragments (twice per production run, ~3.6k Class A writes/day).
FRAGMENT_REUPLOAD_SECONDS = 24 * 3600
# Fragments go up on a few connections; the index is still written only after all of them succeeded.
FRAGMENT_UPLOAD_WORKERS = 8
# Rewrite an unchanged index periodically so readers can trust generated_at as a clock.
INDEX_REFRESH_SECONDS = 300
MAX_OBJECT_BYTES = 8 * 1024 * 1024
MODES = ("off", "shadow", "required")
ENV_PREFIX = "PUBLIC_CHARTS_R2_"
IMAGE_STORE = "drive"
DRIVE_URL = "https://drive.usercontent.google.com/download?id={}&export=view&authuser=0"
EXTRA_FIELDS = ("kma_confirmed_at", "kma_reference_hour", "r2", "pack")
# Every model of policy.RETENTION, so a new one can be stored from its first image.
MODELS = "|".join(map(re.escape, policy.RETENTION))
RUN_PATTERN = re.compile(rf"({MODELS})/\d{{10}}\Z")
# charts/{model}/{cycle}/{prefix}_{domain}_{product}_s{HHH}_{cycle}_{digest}.webp, immutable. The prefix is the
# model, the grid of an ECMWF chart, or ukum for UKMO (policy.image_prefix). {domain}_{product} of the isentropic charts is
# korea_isen_{theta}K (policy.image_subject); their rows keep the domain hkor and the product isen{theta}.
IMAGE_NAME = re.compile(rf"({MODELS}|{'|'.join(policy.IMAGE_PREFIX_MODELS)})_(?:(asia|hkor)_([a-z0-9]+)|korea_isen_\d{{3}}K)"
                        r"_s(\d{3})_(\d{10})_([a-f0-9]{16})\.webp\Z")
KEY_PATTERN = r2_keys.PATTERN   # object names are declared in r2_keys.py
IMAGE_MODES = ("off", "dual", "only")
# Image packs: "dual" stores every image on its own and in a pack, "only" in a pack alone.
PACK_MODES = ("off", "dual", "only")
# Where a packed image lies: "{day}/{digest}/{offset}-{length}" of an r2_keys.CHART_PACK object. The viewer reads
# that range of the pack (public-charts.js: R2_PACK has the same form).
PACK_PLACE = re.compile(r"(\d{8})/([a-f0-9]{16})/(\d{1,8})-([1-9]\d{0,7})\Z")
# R2-only images: rows use this storage account and a synthetic file ID; the object is served from
# the bucket's custom domain. Drive receives an image only when its R2 upload failed.
R2_ACCOUNT = "r2"
R2_ID_PREFIX = "r2_"
R2_MAX_BYTES = 60 * 1024 ** 3
PUBLIC_BASE = "https://cds.uzo1o1.party/"
# Rows written before the custom domain moved keep their old URL until retention removes them.
LEGACY_PUBLIC_BASES = ("https://cds4.uzo1o1.party/",)


MULTIPART_THRESHOLD = 96 * 1024 ** 2
MULTIPART_PART_BYTES = 64 * 1024 ** 2


def _hmac(key, text):
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def sigv4_headers(method, host, path, headers, payload_hash, access_key, secret_key, *,
                  region="auto", service="s3", now=None, query=""):
    """Return request headers with an AWS Signature Version 4 Authorization header.

    ``path`` must already be URI-encoded.  Every header in ``headers`` is signed.
    """
    now = now or datetime.now(timezone.utc)
    amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    signed = {name.lower(): " ".join(str(value).strip().split()) for name, value in headers.items()}
    signed.update({"host": host, "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date})
    names = sorted(signed)
    canonical = "\n".join([method, path, query, *(f"{name}:{signed[name]}" for name in names), "",
                           ";".join(names), payload_hash])
    scope = f"{day}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                                hashlib.sha256(canonical.encode("utf-8")).hexdigest()])
    key = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode("utf-8"), day), region), service), "aws4_request")
    signature = hmac.new(key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    result = {name: value for name, value in signed.items() if name != "host"}
    result["authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                               f"SignedHeaders={';'.join(names)}, Signature={signature}")
    return result


class R2Client:
    """Minimal S3-compatible client limited to one bucket and the manifest prefix."""

    def __init__(self, account_id, access_key, secret_key, bucket, *, session=None, attempts=3, sleep=time.sleep):
        if not re.fullmatch(r"[a-f0-9]{32}", account_id or ""):
            raise ValueError("Invalid R2 account ID")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket or ""):
            raise ValueError("Invalid R2 bucket name")
        if not access_key or not secret_key:
            raise ValueError("R2 credentials are incomplete")
        self.host = f"{account_id}.r2.cloudflarestorage.com"
        self.bucket, self.access_key, self.secret_key = bucket, access_key, secret_key
        self.http = session or requests.Session()
        self.attempts, self.sleep = attempts, sleep
        self.writes = 0
        self.reads = 0
        self.counter_lock = threading.Lock()

    def _request(self, method, key, body=b"", headers=None, query=None, timeout=(10, 30)):
        r2_keys.check(key, method.lower())
        path = "/" + quote(self.bucket) + "/" + quote(key, safe="/-_.~")
        canonical_query = "&".join(f"{quote(str(name), safe='-_.~')}={quote(str(value), safe='-_.~')}"
                                   for name, value in sorted((query or {}).items()))
        url = f"https://{self.host}{path}" + (f"?{canonical_query}" if canonical_query else "")
        payload_hash = hashlib.sha256(body).hexdigest()
        last = None
        for attempt in range(self.attempts):
            signed = sigv4_headers(method, self.host, path, headers or {}, payload_hash,
                                   self.access_key, self.secret_key, query=canonical_query)
            try:
                response = self.http.request(method, url, data=body or None,
                                             headers=signed, timeout=timeout, allow_redirects=False)
            except requests.RequestException as error:
                last = R2Error(f"R2 transport failed: {type(error).__name__}", operation=method.lower())
            else:
                with self.counter_lock:
                    if method in ("PUT", "POST"):
                        self.writes += 1
                    else:
                        self.reads += 1
                if response.status_code in (200, 204) or method == "GET" and response.status_code == 404:
                    return response
                last = R2Error(f"R2 request failed: {response.status_code}", operation=method.lower(),
                               http_status=response.status_code)
                if response.status_code not in (429, 500, 502, 503, 504):
                    raise last
            if attempt + 1 < self.attempts:
                self.sleep(2 ** attempt)
        raise last

    def put(self, key, body, **options):
        try:
            self._put(key, body, **options)
        except R2Error as error:
            r2_refusals.note(key, error)   # reaches the user through the stall alert
            raise

    def _put(self, key, body, *, cache_control, content_type="application/json", max_bytes=MAX_OBJECT_BYTES):
        if len(body) > max_bytes:
            raise R2Error("R2 object exceeds its byte limit", operation="put")
        if len(body) > MULTIPART_THRESHOLD:
            self.put_multipart(key, body, cache_control=cache_control, content_type=content_type)
            return
        self._request("PUT", key, body, {"cache-control": cache_control, "content-type": content_type})

    def put_multipart(self, key, body, *, cache_control, content_type, part_bytes=MULTIPART_PART_BYTES):
        """S3 multipart upload for large objects (e.g. the ~1.1 GB meteogram DEM): one long single PUT
        drops its connection, so the body goes in parts that are each retried on their own."""
        response = self._request("POST", key, b"", {"cache-control": cache_control, "content-type": content_type},
                                 query={"uploads": ""})
        match = re.search(r"<UploadId>([^<]+)</UploadId>", response.text)
        if not match:
            raise R2Error("R2 multipart upload returned no UploadId", operation="post")
        upload = match.group(1)
        try:
            parts = []
            for number, start in enumerate(range(0, len(body), part_bytes), 1):
                part = self._request("PUT", key, bytes(body[start:start + part_bytes]),
                                     query={"partNumber": number, "uploadId": upload}, timeout=(10, 300))
                etag = part.headers.get("ETag") or part.headers.get("etag")
                if not etag:
                    raise R2Error("R2 multipart part returned no ETag", operation="put")
                parts.append((number, etag))
            xml = "<CompleteMultipartUpload>" + "".join(
                f"<Part><PartNumber>{number}</PartNumber><ETag>{etag}</ETag></Part>" for number, etag in parts
            ) + "</CompleteMultipartUpload>"
            self._request("POST", key, xml.encode(), {"content-type": "application/xml"},
                          query={"uploadId": upload}, timeout=(10, 120))
        except Exception:
            try:
                self._request("DELETE", key, query={"uploadId": upload})
            except R2Error:
                pass
            raise

    def signed_put(self, key, seconds, *, now=None):
        """An address that stores exactly this object for ``seconds``, for a worker that holds no R2 key."""
        r2_keys.check(key, "put")
        now = now or datetime.now(timezone.utc)
        path = "/" + quote(self.bucket) + "/" + quote(key, safe="/-_.~")
        amz_date, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
        scope = f"{day}/auto/s3/aws4_request"
        query = "&".join(f"{name}={quote(value, safe='-_.~')}" for name, value in (
            ("X-Amz-Algorithm", "AWS4-HMAC-SHA256"), ("X-Amz-Credential", f"{self.access_key}/{scope}"),
            ("X-Amz-Date", amz_date), ("X-Amz-Expires", str(int(seconds))), ("X-Amz-SignedHeaders", "host")))
        canonical = "\n".join(["PUT", path, query, f"host:{self.host}", "", "host", "UNSIGNED-PAYLOAD"])
        text = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
        secret = _hmac(_hmac(_hmac(_hmac(("AWS4" + self.secret_key).encode(), day), "auto"), "s3"), "aws4_request")
        signature = hmac.new(secret, text.encode(), hashlib.sha256).hexdigest()
        return f"https://{self.host}{path}?{query}&X-Amz-Signature={signature}"

    def delete(self, key):
        self._request("DELETE", key)

    def get(self, key, *, max_bytes=MAX_OBJECT_BYTES):
        try:
            response = self._request("GET", key)
        except R2Error as error:
            # Jobs that merge into an object read it first: a key outside the rules is refused here.
            if r2_refusals.reason(error) == "rule":
                r2_refusals.note(key, error)
            raise
        if response.status_code == 404:
            return None
        if len(response.content) > max_bytes:
            raise R2Error("R2 object exceeds its byte limit", operation="get")
        return response.content


def mode(env=None):
    env = os.environ if env is None else env
    value = (env.get(ENV_PREFIX + "MODE") or "").strip().lower()
    configured = all(env.get(ENV_PREFIX + name) for name in ("ACCOUNT_ID", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "BUCKET"))
    if value and value not in MODES:
        raise ValueError("PUBLIC_CHARTS_R2_MODE must be off, shadow, or required")
    if value in ("shadow", "required") and not configured:
        raise ValueError("R2 publication is enabled but its credentials are incomplete")
    return value or ("shadow" if configured else "off")


def client_from_env(env=None):
    env = os.environ if env is None else env
    return R2Client(env[ENV_PREFIX + "ACCOUNT_ID"].strip(), env[ENV_PREFIX + "ACCESS_KEY_ID"].strip(),
                    env[ENV_PREFIX + "SECRET_ACCESS_KEY"].strip(), env[ENV_PREFIX + "BUCKET"].strip())


def images_mode(env=None):
    """``dual`` also stores every new chart image in R2; ``only`` stores it in R2 alone."""
    env = os.environ if env is None else env
    value = (env.get(ENV_PREFIX + "IMAGES") or "off").strip().lower()
    if value not in IMAGE_MODES:
        raise ValueError("PUBLIC_CHARTS_R2_IMAGES must be off, dual or only")
    return value


def packs_mode(env=None):
    """``only`` stores the images of one publication interval as one object; ``dual`` also keeps every single one."""
    env = os.environ if env is None else env
    value = (env.get(ENV_PREFIX + "PACKS") or "off").strip().lower()
    if value not in PACK_MODES:
        raise ValueError("PUBLIC_CHARTS_R2_PACKS must be off, dual or only")
    return value


def pack_address(place):
    """``(public URL of the pack, first byte of the image)``."""
    match = PACK_PLACE.fullmatch(str(place))
    if not match:
        raise ValueError("Invalid place in an image pack")
    return PUBLIC_BASE + r2_keys.CHART_PACK(match[1], match[2]), int(match[3])


def public_url(model, cycle, name):
    return PUBLIC_BASE + image_key(model, cycle, name)


def is_public_url(url, model, cycle, name):
    key = image_key(model, cycle, name)
    return url in {base + key for base in (PUBLIC_BASE, *LEGACY_PUBLIC_BASES)}


def r2_file_id(name):
    return R2_ID_PREFIX + name[:-len(".webp")]


def r2_name(file_id):
    """The image's own file name; a packed image has no object of that name."""
    return file_id[len(R2_ID_PREFIX):] + ".webp"


def is_r2_row(row):
    return str(row.get("file_id", "")).startswith(R2_ID_PREFIX)


def image_name(model, cycle, hour, product, domain, sha256, *, coarse=False):
    name = f"{policy.image_prefix(model, cycle, domain, coarse=coarse)}_{policy.image_subject(product, domain)}_s{int(hour):03}_{cycle}_{sha256[:16]}.webp"
    if not IMAGE_NAME.fullmatch(name) or not re.fullmatch(r"[a-f0-9]{64}", sha256 or ""):
        raise ValueError("Invalid chart image identity")
    return name


def image_key(model, cycle, name):
    return r2_keys.CHART_IMAGE(model, cycle, name)


class ImageNotStored(RuntimeError):
    """R2 did not take one chart image and there is no other place for it."""

    def __init__(self, chart_key, reason):
        super().__init__(f"R2 did not store a chart image ({reason})")
        self.chart_key, self.reason = chart_key, reason


class ImageMirror:
    """Copy each uploaded chart to R2 from the upload threads.

    A failed copy is reported and returns ``None``: the row then keeps only its Drive URL,
    so readers never get an R2 address for an object that was not stored.
    """

    def __init__(self, client_factory, *, emit=None):
        self.client_factory = client_factory
        self.emit = emit or (lambda item: print(json.dumps(item), flush=True))
        self.local = threading.local()
        self.lock = threading.Lock()
        self.writes = self.failures = self.bytes = 0
        self.packs = self.packed = self.pack_failures = 0

    def _client(self):
        if not hasattr(self.local, "client"):
            self.local.client = self.client_factory()
        return self.local.client

    def mirror(self, path, chart_key, sha256, *, only=False, coarse=False):
        """The R2 name, or ``None`` after a failure; with ``only`` a failure raises ImageNotStored."""
        match = policy.KEY_PATTERN.fullmatch(chart_key or "")
        try:
            if not match:
                raise ValueError("Invalid chart identity")
            model, cycle, hour, product, domain = match.groups()
            name = image_name(model, cycle, hour, product, domain, sha256, coarse=coarse)
            with open(path, "rb") as handle:
                body = handle.read()
            if hashlib.sha256(body).hexdigest() != sha256:
                raise ValueError("Chart image changed after its Drive upload")
            self._client().put(image_key(model, cycle, name), body, cache_control=IMMUTABLE_CACHE,
                               content_type="image/webp")
        except (R2Error, ValueError, OSError) as error:
            with self.lock:
                self.failures += 1
            self.emit({"event": "r2_image_failed", "key": chart_key, "error": type(error).__name__,
                       "message": str(error)[:200], **(error.details if isinstance(error, R2Error) else {})})
            if not isinstance(error, R2Error):   # refused before R2Client.put could note it
                r2_refusals.note_reason(r2_refusals.chart_family(str(chart_key).split("/")[0]), r2_refusals.reason(error))
            if only:
                raise ImageNotStored(chart_key, r2_refusals.reason(error)) from error
            return None
        with self.lock:
            self.writes += 1
            self.bytes += len(body)
        return name

    def pack(self, entries, *, now=None):
        """Store images one after another as one object; return every image's upload record, in order.

        ``entries`` are ``(item, info)``; ``info`` is the record of an image that is also stored on its own, else
        ``None``. Any failure is reported and raised: then no image of the pack is stored.
        """
        started, size = time.monotonic(), 0
        try:
            images = []
            for item, info in entries:
                with open(item["path"], "rb") as handle:
                    image = handle.read()
                images.append((item, info, image, hashlib.sha256(image).hexdigest()))
            body = b"".join(image for _, _, image, _ in images)
            size = len(body)
            day = (now or datetime.now(timezone.utc)).strftime("%Y%m%d")
            digest = hashlib.sha256(body).hexdigest()[:16]
            records, offset = [], 0
            for item, info, image, sha256 in images:
                if info is None:
                    match = policy.KEY_PATTERN.fullmatch(item["key"])
                    if not match:
                        raise ValueError("Invalid chart identity")
                    model, cycle, hour, product, domain = match.groups()
                    name = image_name(model, cycle, hour, product, domain, sha256, coarse=bool(item.get("coarse")))
                    info = {"file_id": r2_file_id(name),
                            "size": len(image), "sha256": sha256, "key": item["key"], "storage_account": R2_ACCOUNT}
                elif info["sha256"] != sha256:
                    raise ValueError("Chart image changed after its own upload")
                place = f"{day}/{digest}/{offset}-{len(image)}"
                # Without an object of its own the row's address is the pack's.
                records.append({"url": pack_address(place)[0], **info, "pack": place})
                offset += len(image)
            self._client().put(r2_keys.CHART_PACK(day, digest), body, cache_control=IMMUTABLE_CACHE,
                               content_type="application/octet-stream")
        except (R2Error, ValueError, OSError) as error:
            with self.lock:
                self.pack_failures += 1
            self.emit({"event": "r2_pack_failed", "images": len(entries), "bytes": size, "error": type(error).__name__,
                       "message": str(error)[:200], **(error.details if isinstance(error, R2Error) else {})})
            raise
        with self.lock:
            self.packs += 1
            self.packed += len(images)
            self.bytes += size
        self.emit({"event": "r2_pack_stored", "images": len(images), "bytes": size,
                   "seconds": round(time.monotonic() - started, 3)})
        return records


# Private production state (state.json, the Drive manifest copy) lives in a second bucket that has
# no custom domain and no r2.dev URL, with its own token. PUBLIC_CHARTS_R2_STATE: off, dual, only.
STATE_MODES = ("off", "dual", "only")
STATE_PREFIX = ENV_PREFIX + "STATE_"
STATE_MAX_BYTES = 64 * 1024 * 1024
STATE_NAMES = ("state.json", "manifest.json")


def state_mode(env=None):
    env = os.environ if env is None else env
    value = (env.get(STATE_PREFIX[:-1]) or "off").strip().lower()
    if value not in STATE_MODES:
        raise ValueError("PUBLIC_CHARTS_R2_STATE must be off, dual or only")
    configured = all(env.get(name) for name in (ENV_PREFIX + "ACCOUNT_ID", STATE_PREFIX + "ACCESS_KEY_ID",
                                                STATE_PREFIX + "SECRET_ACCESS_KEY", STATE_PREFIX + "BUCKET"))
    if value != "off" and not configured:
        raise ValueError("R2 state storage is enabled but its credentials are incomplete")
    return value


def state_client_from_env(env=None):
    env = os.environ if env is None else env
    return R2Client(env[ENV_PREFIX + "ACCOUNT_ID"].strip(), env[STATE_PREFIX + "ACCESS_KEY_ID"].strip(),
                    env[STATE_PREFIX + "SECRET_ACCESS_KEY"].strip(), env[STATE_PREFIX + "BUCKET"].strip())


def state_key(name):
    if name not in STATE_NAMES:
        raise ValueError("Only state.json and manifest.json are private state")
    return r2_keys.STATE(name)


class StateMirroredStore:
    """The chart store with its private JSON files kept in the private R2 bucket.

    ``dual`` writes Drive then R2 and reads R2 first; ``only`` uses R2 alone, reading Drive just once
    when R2 has no copy yet. Every other method is the wrapped store's.
    """

    def __init__(self, inner, client, mode, *, emit=None, anonymous_get=None):
        self.inner, self.client, self.mode = inner, client, mode
        self.emit = emit or (lambda item: print(json.dumps(item), flush=True))
        self.anonymous_get = anonymous_get
        self.privacy_checked = False
        for name in ("storage_folders", "folder_id", "account_email"):
            if name in vars(inner) or hasattr(type(inner), name):
                setattr(self, name, getattr(inner, name))

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def read_json(self, name, default=None):
        import gzip
        try:
            payload = self.client.get(state_key(name), max_bytes=STATE_MAX_BYTES)
        except R2Error as error:
            if self.mode == "only":
                raise _transient(error) from None
            self.emit({"event": "r2_state_read_failed", "name": name, **error.details})
            payload = None
        if payload is not None:
            return json.loads(gzip.decompress(payload))
        return self.inner.read_json(name, default)

    def write_json(self, name, payload):
        import gzip
        if self.mode == "dual":
            self.inner.write_json(name, payload)
        body = gzip.compress(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6)
        try:
            self.client.put(state_key(name), body, cache_control="private, no-store",
                            content_type="application/gzip", max_bytes=STATE_MAX_BYTES)
        except R2Error as error:
            if self.mode == "only":
                raise _transient(error) from None
            self.emit({"event": "r2_state_write_failed", "name": name, **error.details})
            return
        if not self.privacy_checked and self.anonymous_get is not None:
            self.privacy_checked = True
            status = self.anonymous_get(state_key(name))
            self.emit({"event": "r2_state_private", "anonymous_status": status, "private": status not in (200, 206)})


def _transient(error):
    from public_charts_drive import ChartDriveError
    return ChartDriveError("R2 state storage failed", http_status=error.details.get("http_status"),
                           transient=True, reason="r2_state")


def wrap_state_store(store, env=None):
    env = os.environ if env is None else env
    mode = state_mode(env)
    if mode == "off":
        return store
    client = state_client_from_env(env)
    def anonymous_get(key):
        try:
            return requests.get(f"https://{client.host}/{quote(client.bucket)}/{key}", timeout=20).status_code
        except requests.RequestException:
            return None
    print(json.dumps({"event": "r2_state", "mode": mode}), flush=True)
    return StateMirroredStore(store, client, mode, anonymous_get=anonymous_get)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")


def fragment_key(run, rev):
    model, cycle = run.split("/")
    return r2_keys.MANIFEST_RUN(model, cycle, rev)


def split_manifest(manifest):
    """Return ``(models, {run: fragment})`` from a schema-1 public manifest."""
    runs = {}
    for row in manifest.get("charts", []):
        run = f"{row['model']}/{row['cycle']}"
        if not RUN_PATTERN.fullmatch(run) or not is_r2_row(row) and row.get("url") != DRIVE_URL.format(row["file_id"]):
            raise ValueError("Manifest row cannot be represented in an R2 fragment")
        item = [int(row["hour"]), row["domain"], row["product"], row["file_id"]]
        extra = {name: row[name] for name in EXTRA_FIELDS if name in row}
        pack = extra.get("pack")
        if pack is not None and not is_r2_row(row):
            raise ValueError("Only an R2 row can name an image pack")
        # A row without "r2" but with a pack has no object of its own: readers that do not know packs skip it.
        own = extra.get("r2")
        stored = own if own is not None or pack is None else r2_name(row["file_id"])
        if stored is not None:
            name = IMAGE_NAME.fullmatch(str(stored))
            # Aliases reuse another product's image, but always within the same model and cycle.
            if not name or name.group(5) != row["cycle"] or row["model"] not in policy.IMAGE_PREFIX_MODELS.get(name.group(1), (name.group(1),)):
                raise ValueError("Manifest row has an invalid R2 image name")
        packed_at = pack_address(pack)[0] if pack is not None else None
        if is_r2_row(row) and (stored is None or row["file_id"] != r2_file_id(stored)
                               or not (row.get("url") == packed_at if own is None
                                       else is_public_url(row.get("url"), row["model"], row["cycle"], own))):
            raise ValueError("R2-only manifest row is inconsistent")
        if extra:
            item.append(extra)
        runs.setdefault(run, []).append(item)
    fragments = {}
    for run, charts in runs.items():
        model, cycle = run.split("/")
        charts.sort(key=lambda item: (item[0], item[1], item[2]))
        if len({tuple(item[:3]) for item in charts}) != len(charts):
            raise ValueError("Duplicate chart identity in manifest")
        fragments[run] = {"schema": SCHEMA, "model": model, "cycle": cycle, "images": IMAGE_STORE,
                          "leads": list(policy.hours(model, cycle)), "charts": charts}
    return manifest.get("models", {}), fragments


def revision(fragment):
    return hashlib.sha256(encode(fragment)).hexdigest()[:16]


def build_index(models, revisions, counts, generated_at, uploaded=None):
    """``uploaded`` maps a run to the ISO time its fragment was last uploaded (readers ignore it)."""
    uploaded = uploaded or {}
    return {"schema": SCHEMA, "pipeline_version": policy.PIPELINE_VERSION, "generated_at": generated_at,
            "images": IMAGE_STORE, "models": models,
            "runs": {run: {"rev": revisions[run], "count": counts[run],
                           **({"uploaded": uploaded[run]} if run in uploaded else {})}
                     for run in sorted(revisions)}}


def _index_content(index):
    """The part of an index that readers act on; upload times alone never force a rewrite."""
    runs = index.get("runs") if isinstance(index.get("runs"), dict) else {}
    return {"models": index.get("models"), "pipeline_version": index.get("pipeline_version"),
            "runs": {run: {"rev": item.get("rev"), "count": item.get("count")}
                     for run, item in runs.items() if isinstance(item, dict)}}


def _parse_time(value):
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


class R2Publisher:
    """Upload changed fragments, then swap the index; never raises from ``publish`` in-run."""

    def __init__(self, client, *, clock=time.monotonic, wall=None, emit=None,
                 min_seconds=MIN_INDEX_SECONDS, refresh_seconds=INDEX_REFRESH_SECONDS,
                 reupload_seconds=FRAGMENT_REUPLOAD_SECONDS):
        self.client, self.clock = client, clock
        self.wall = wall or (lambda: datetime.now(timezone.utc))
        self.emit = emit or (lambda item: print(json.dumps(item), flush=True))
        self.min_seconds, self.refresh_seconds = min_seconds, refresh_seconds
        self.reupload_seconds = reupload_seconds
        self.uploaded = {}  # fragment key -> aware datetime of its last known upload
        self.published = None
        self.last_write = None
        self.loaded = False
        self.latest = None
        self.dirty = False

    def due(self):
        """Cheap check for the coordinator tick: a deferred change or the clock refresh is due."""
        if self.latest is None or self.last_write is None:
            return False
        elapsed = self.clock() - self.last_write
        return elapsed >= self.refresh_seconds or self.dirty and elapsed >= self.min_seconds

    def load(self):
        """Read the live index once (one Class B read) to know what is already published.

        A listed fragment counts as present only while the index says it was uploaded less than
        ``reupload_seconds`` ago (the lifecycle rule removes it two days after upload). One with
        no, an unreadable or a future upload time is uploaded again on the first publish.
        """
        payload = self.client.get(INDEX_KEY)
        self.loaded = True
        if payload is None:
            return
        index = json.loads(payload)
        if index.get("schema") != SCHEMA or not isinstance(index.get("runs"), dict):
            return
        self.published = _index_content(index)
        # A new process goes on with the index's own clock: an unchanged index written minutes ago is not
        # written again until its refresh is due.
        written = _parse_time(index.get("generated_at"))
        age = (self.wall() - written).total_seconds() if written is not None else -1
        if 0 <= age < self.refresh_seconds:
            self.last_write = self.clock() - age
        for run, item in index["runs"].items():
            if not isinstance(item, dict) or not RUN_PATTERN.fullmatch(run):
                continue
            moment = _parse_time(item.get("uploaded"))
            if moment is not None and re.fullmatch(r"[a-f0-9]{16}", str(item.get("rev"))):
                self.uploaded[fragment_key(run, item["rev"])] = moment

    def _fresh(self, key, now):
        moment = self.uploaded.get(key)
        return moment is not None and 0 <= (now - moment).total_seconds() < self.reupload_seconds

    def publish(self, manifest, *, force=False):
        """Return a status string; ``force`` bypasses the write coalescing window."""
        now = self.clock()
        self.latest = manifest
        if not force and self.last_write is not None and now - self.last_write < self.min_seconds:
            self.dirty = True
            return "deferred"
        self.dirty = True  # cleared only once this attempt is known to be published
        if not self.loaded:
            self.load()
        models, fragments = split_manifest(manifest)
        revisions = {run: revision(fragment) for run, fragment in fragments.items()}
        counts = {run: len(fragment["charts"]) for run, fragment in fragments.items()}
        content = _index_content(build_index(models, revisions, counts, None))
        # Only on change or the periodic clock refresh (load() starts that clock at the index's own time).
        if (content == self.published and self.last_write is not None
                and now - self.last_write < self.refresh_seconds):
            self.dirty = False
            return "unchanged"
        wall = self.wall()
        pending = [(run, revisions[run], fragment) for run, fragment in fragments.items()
                   if not self._fresh(fragment_key(run, revisions[run]), wall)]
        self._upload_fragments(pending, wall)
        uploads = len(pending)
        uploaded = {run: self.uploaded[fragment_key(run, rev)].isoformat(timespec="seconds")
                    for run, rev in revisions.items()}
        candidate = build_index(models, revisions, counts, wall.isoformat(), uploaded)
        body = encode(candidate)
        self.client.put(INDEX_KEY, body, cache_control=INDEX_CACHE)
        self.published, self.last_write, self.dirty = content, now, False
        self.emit({"event": "r2_index_published", "runs": len(revisions), "fragments_uploaded": uploads,
                   "index_bytes": len(body), "r2_writes": self.client.writes, "r2_reads": self.client.reads})
        return "published"

    def _upload_fragments(self, pending, wall):
        """Upload fragments concurrently; raise the first failure once every upload has finished."""
        def upload(item):
            run, rev, fragment = item
            key = fragment_key(run, rev)
            self.client.put(key, encode(fragment), cache_control=IMMUTABLE_CACHE)
            return key
        if len(pending) < 2:
            for item in pending:
                self.uploaded[upload(item)] = wall
            return
        failure = None
        with ThreadPoolExecutor(min(FRAGMENT_UPLOAD_WORKERS, len(pending))) as pool:
            for future in [pool.submit(upload, item) for item in pending]:
                try:
                    self.uploaded[future.result()] = wall
                except Exception as error:
                    failure = failure or error
        if failure is not None:
            raise failure


def publisher_from_env(env=None, **kwargs):
    """Return ``(mode, publisher)``; the publisher is ``None`` when R2 is off."""
    selected = mode(env)
    return selected, (R2Publisher(client_from_env(env), **kwargs) if selected != "off" else None)


def safe_publish(publisher, manifest, *, force=False, emit=None):
    """In-run publication: failures are reported, never raised, so production continues."""
    emit = emit or (lambda item: print(json.dumps(item), flush=True))
    try:
        return publisher.publish(manifest, force=force)
    except (R2Error, ValueError, KeyError, TypeError, OSError) as error:
        emit({"event": "r2_publish_failed", "error": type(error).__name__, "message": str(error)[:200],
              **(error.details if isinstance(error, R2Error) else {})})
        return "failed"
