from datetime import datetime, timezone
from functools import lru_cache
import re


@lru_cache(maxsize=1024)
def _parse(value):
    return datetime.strptime(value, "%Y%m%d%H").replace(tzinfo=timezone.utc)


def parse_cycle(value):
    """The cycle's UTC time. Cached: the coordinator asks for the same ~60 cycles several times per
    published image, and with ~47,000 images strptime took 2 of the 3 s of every snapshot (12-22)."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{10}", value):
        raise ValueError("Cycle must be YYYYMMDDHH in UTC")
    return _parse(value)
