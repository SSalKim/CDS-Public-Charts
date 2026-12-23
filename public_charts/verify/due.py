"""Decide whether an automatic verification run is a full run or only the hourly observations.

GitHub starts the four daily full runs hours late or never (12-20 to 12-22: the 02:35 UTC run never
came), while the Worker's hourly run is reliable. So whichever automatic run comes first after a full
time does the full work, and every later one before the next full time only fetches observations. The last full
run is the ``updated_at`` (its start) of the public ``verify/summary.json``; a run that ended before the
summary leaves it unchanged, so the next hourly run tries again.

  python -m public_charts.verify.due [--scheduled-full]    prints "run" (full) or "obs"

Standard library only: the workflow asks before it installs anything.
"""
import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen

URL = "https://cds.uzo1o1.party/verify/summary.json"
HOURS, MINUTE = (2, 8, 14, 20), 35  # UTC, the full cron of verify.yml


def last_slot(now):
    slots = [(now - timedelta(days=back)).replace(hour=hour, minute=MINUTE, second=0, microsecond=0)
             for back in (0, 1) for hour in HOURS]
    return max(slot for slot in slots if slot <= now)


def full_due(updated_at, now):
    return datetime.fromisoformat(updated_at) < last_slot(now)


def read_updated_at(url=URL, opener=urlopen):
    # Cloudflare refuses urllib's own User-Agent (403).
    request = Request(f"{url}?t={int(time.time())}", headers={"User-Agent": "CDS-verify/1.0"})
    with opener(request, timeout=20) as response:
        return json.load(response)["updated_at"]


def choose(scheduled_full, now=None, read=read_updated_at):
    now = now or datetime.now(timezone.utc)
    try:
        updated_at = read()
        full = full_due(updated_at, now)
    except Exception as error:  # unknown: each run does what its own schedule says
        print(f"summary unreadable ({type(error).__name__}); keeping the schedule's own kind", file=sys.stderr)
        return "run" if scheduled_full else "obs"
    print(f"last full run {updated_at}, last full time {last_slot(now).isoformat(timespec='minutes')}", file=sys.stderr)
    return "run" if full else "obs"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--scheduled-full", action="store_true")
    print(choose(parser.parse_args().scheduled_full))
