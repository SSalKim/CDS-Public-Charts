"""R2 writes that were refused, for the stall alert (cloudflare/watch.js).

A refused write is usually caught and logged so that production goes on, which also hid it: GRIB
sharing (#131), the daily temperature extremes (#134) and the timetable (#144) all failed on every
save until someone read a log. ``R2Client.put`` notes each refusal here, and the status objects a
job writes anyway carry ``summary()`` as ``refused``, so no new R2 key is needed.

Notes go to one file per runner because the chart worker processes write to R2 themselves.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile

# A dropped connection or a 5xx answer (each already retried by the client) counts only when it repeats.
TRANSIENT_MIN = 3
MAX_ITEMS = 8


def path(env=None):
    env = os.environ if env is None else env
    return Path(env.get("RUNNER_TEMP") or tempfile.gettempdir()) / "r2-refused.jsonl"


def family(key):
    """``stage/grib/gfs/2026122112/f006.npz`` -> ``stage/grib``: what was refused, not which object."""
    return "/".join(str(key).split("/")[:2])[:60]


def chart_family(model):
    """The family of a model's chart images, for a refusal that never had a key."""
    return "/".join(("charts", str(model)))


def reason(error):
    status = (getattr(error, "details", None) or {}).get("http_status")
    if status is not None:
        return f"http {status}"
    return "transport" if "transport" in str(error) else "rule"


def note(key, error, *, now=None, file=None):
    """Never raises: the caller is already handling ``error``."""
    note_reason(family(key), reason(error), now=now, file=file)


def note_reason(name, why, *, now=None, file=None):
    try:
        line = json.dumps({"family": name, "reason": why,
                           "at": (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")})
        with open(file or path(), "a", encoding="utf-8") as stream:
            stream.write(line + "\n")
    except Exception:
        pass


def transient(value):
    return value == "transport" or value in ("http 429", "http 500", "http 502", "http 503", "http 504")


def summary(*, file=None):
    """``[{"family", "reason", "count", "last"}]`` of this runner's refusals, most frequent first."""
    groups = {}
    try:
        lines = Path(file or path()).read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return []
    for line in lines:
        try:
            item = json.loads(line)
            group = groups.setdefault((item["family"], item["reason"]), [0, ""])
            group[0] += 1
            group[1] = max(group[1], item["at"])
        except (ValueError, KeyError, TypeError):
            continue   # a line another process is still writing
    kept = [{"family": name, "reason": why, "count": count, "last": last}
            for (name, why), (count, last) in groups.items() if count >= TRANSIENT_MIN or not transient(why)]
    return sorted(kept, key=lambda item: (-item["count"], item["family"], item["reason"]))[:MAX_ITEMS]


def mark(record):
    """Set or clear ``refused`` on a status object about to be written."""
    refused = summary()
    if refused:
        record["refused"] = refused
    else:
        record.pop("refused", None)
    return record
