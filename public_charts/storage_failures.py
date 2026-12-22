"""What to do when R2 does not take a chart image.

One refused image used to end the whole run: on 2026-12-23 a new model whose name was missing from
the storage rules stopped every model for 18 minutes. Now the image is left out and production goes
on. The run still ends as failed after drawing the rest, and the refusal reaches the stall alert
(r2_refusals). Three kinds of failure:

- The storage itself: wrong credentials, or several images in a row lost to transport or 5xx errors.
  Every later image would fail as well, so the run stops at once, as before.
- One model: a refusal by rule (a name outside r2_keys, a file too large) repeats on every image of
  that model. After MODEL_LIMIT of them in a row the model rests.
- One image: its lead is drawn again later.

Refusals by rule repeat until the code changes, so a resting model or lead is kept in the private
state and tried again only after 10, 20, 40 and then every 60 minutes, or at once with new code.
"""
from datetime import datetime, timedelta, timezone

from . import r2_refusals

MODEL_LIMIT = 3      # refused images in a row, with none of its images stored, before a model rests
STORAGE_LIMIT = 5    # images in a row lost to transport or 5xx errors, with none stored in between
AUTH = ("http 401", "http 403")
FIRST_WAIT, LONGEST_WAIT = timedelta(minutes=10), timedelta(minutes=60)


class StorageFailures:
    def __init__(self, saved=None, *, code="", now=lambda: datetime.now(timezone.utc)):
        self.code, self.now = code, now
        self.in_a_row = 0
        self.refused = {}    # model: refused images in a row
        self.resting = set()   # models and leads that rest since this run
        self.saved = {}
        for name, item in (saved or {}).items():
            try:
                if item["code"] == code and datetime.fromisoformat(item["until"]) > self.now() - 2 * LONGEST_WAIT:
                    self.saved[name] = {key: item[key] for key in ("code", "until", "count", "reason")}
            except (KeyError, TypeError, ValueError):
                continue   # written by other code: try again at once

    def waiting(self):
        """{"gfs" or "gfs/2026122212/048": seconds} still to wait at the start of a run."""
        return {name: left for name, item in self.saved.items()
                if (left := (datetime.fromisoformat(item["until"]) - self.now()).total_seconds()) > 0}

    def remind(self):
        """Keep the stall alert open while something still rests: every run starts with an empty list."""
        for name in self.waiting():
            r2_refusals.note_reason(r2_refusals.chart_family(name.split("/")[0]), self.saved[name]["reason"])

    def _rest(self, name, reason):
        if name in self.resting:
            return
        self.resting.add(name)
        count = min(int(self.saved.get(name, {}).get("count", 0)) + 1, 10)
        wait = min(FIRST_WAIT * 2 ** (count - 1), LONGEST_WAIT)
        self.saved[name] = {"code": self.code, "count": count, "reason": reason,
                            "until": (self.now() + wait).isoformat(timespec="seconds")}

    def stored(self, model, cycle, hour):
        self.in_a_row = self.refused[model] = 0
        for name in (model, f"{model}/{cycle}/{int(hour):03}"):
            if name not in self.resting:
                self.saved.pop(name, None)

    def failed(self, model, cycle, hour, reason):
        """``"storage"`` (stop the run), ``"model"`` (this model rests now) or ``"image"``."""
        if reason in AUTH:
            return "storage"
        if r2_refusals.transient(reason):
            self.in_a_row += 1
            return "storage" if self.in_a_row >= STORAGE_LIMIT else "image"
        self._rest(f"{model}/{cycle}/{int(hour):03}", reason)
        self.refused[model] = self.refused.get(model, 0) + 1
        if self.refused[model] < MODEL_LIMIT or model in self.resting:
            return "image"
        self._rest(model, reason)
        return "model"
