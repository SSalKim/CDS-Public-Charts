"""When each model's charts are late, for the stall alert (cloudflare/watch.js).

The coordinator heartbeat carries ``fields()``, so the Worker holds no model knowledge: a changed
model, lead list or limit takes effect with a merge, not a Worker deployment.

``LIMITS`` are minutes after the cycle time by which the first and the last chart are public.
They sit 35-60 minutes after the usual time and beyond every normal cycle of 2026-12-14..21
(run logs, 14 cycles per row; usual first/last in the comments).
"""
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from . import policy, r2_refusals

LIMITS = {
    ("aifs", 0): (370, 395), ("aifs", 6): (370, 395),      # 325/334, 324/334
    ("aigfs", 0): (265, 315), ("aigfs", 6): (265, 315),    # 219/255, 217/254
    ("cmc", 0): (280, 380),                                # 235/316
    ("ecmwf", 0): (475, 520), ("ecmwf", 6): (435, 460),    # 459/464 (425/458 since 12-20), 388/398
    ("ecmwf01", 6): (560, 600),                            # the 0.1 deg open data comes at 507
    ("gfs", 0): (260, 370), ("gfs", 6): (260, 370),        # 213/309, 211/309
    ("icon", 0): (210, 265), ("icon", 6): (210, 255),      # 162/207, 160/194
    ("ukmo", 0): (410, 500), ("ukmo", 6): (380, 435),      # 363/~440 (waits for KMA's 144 h), 333/372
}
# The KMA APIHUB ingest (stage/ecmwf/{cycle}/done.json, 00/12Z): first lead ~350, last ~456 minutes.
INGEST_LIMITS = (400, 510)
# policy.ECMWF_OPEN_CYCLES: no ingest; 252-360 h from the 0.25 deg files (454), the Korea charts from the 0.1 deg
# ones (574). An estimate: no such cycle had been drawn yet.
OPEN_LIMITS = (500, 780)
KEEP = timedelta(hours=30)
# 12-22 06Z was drawn hours late on purpose (the user's first look at the 0.1 deg charts).
WATCH_START = {policy.ECMWF_FINE: "2026122218"}


def _due(name, start, limits, count):
    return {"run": name, "first_by": (start + timedelta(minutes=limits[0])).isoformat(timespec="minutes"),
            "complete_by": (start + timedelta(minutes=limits[1])).isoformat(timespec="minutes"), "count": count}


@lru_cache(maxsize=256)
def chart_count(model, cycle):
    return sum(len(policy.expected_keys(model, cycle, hour)) for hour in policy.hours(model, cycle))


def due(now=None):
    """Every cycle of the last 30 hours with its limits and its full chart count."""
    now = now or datetime.now(timezone.utc)
    cycle = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    cycle -= timedelta(hours=cycle.hour % 6)
    result = []
    while cycle >= now - KEEP:
        name = cycle.strftime("%Y%m%d%H")
        for model in policy.RETENTION:
            if policy.supports_cycle(model, name) and name >= policy.start_cycle(model, WATCH_START.get(model)):
                limits = (OPEN_LIMITS if model == "ecmwf" and name in policy.ECMWF_OPEN_CYCLES
                          else LIMITS[model, cycle.hour % 12])
                result.append(_due(f"{model}/{name}", cycle, limits, chart_count(model, name)))
        if cycle.hour in (0, 12) and name not in policy.ECMWF_OPEN_CYCLES:
            result.append(_due(f"ingest/{name}", cycle, INGEST_LIMITS, 0))
        cycle -= timedelta(hours=6)
    return result


def fields():
    """What the coordinator heartbeat adds for the alert."""
    return r2_refusals.mark({"due": due()})
