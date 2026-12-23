"""Tell the Cloudflare scheduler that this coordinator's main loop is still running.

The coordinator runs in a GitHub concurrency group, so the next run waits until this one ends.
When a hosted runner is lost, GitHub can take three quarters of an hour to fail the job (run
2156 on 2026-12-15 went silent at about 22:35Z and was failed at 23:21Z), and charts wait that
long. The main loop calls ``beat()`` on every pass; a background thread writes the time of the
latest pass to ``status/coordinator.json`` on R2 every three minutes, so a slow R2 request never
holds the loop. The scheduler cancels a run whose own heartbeat has not moved for eight minutes.
"""
from datetime import datetime, timezone
import json
import threading
import time

from . import r2_refusals
from .r2_keys import STATUS_COORDINATOR

KEY = STATUS_COORDINATOR
CACHE_CONTROL = "no-store"
SCHEMA = 1
# The Worker cancels a run whose loop_at is 8 minutes old, so one failed write in between is harmless.
INTERVAL_SECONDS = 180


def utcnow():
    return datetime.now(timezone.utc)


class CoordinatorHeartbeat:
    def __init__(self, client, run_id, attempt, *, wall=utcnow, interval=INTERVAL_SECONDS, emit=None, extra=None):
        if not str(run_id).isdigit() or not str(attempt).isdigit():
            raise ValueError("Heartbeat needs a numeric GitHub run id and attempt")
        self.client, self.run_id, self.attempt = client, int(run_id), int(attempt)
        self.wall, self.interval = wall, interval
        self.emit = emit or (lambda item: print(json.dumps(item), flush=True))
        self.extra = extra   # fields of the stall alert (watch_targets.fields)
        self.loop_at = wall()
        self.failures = 0
        self.stop = threading.Event()
        self.thread = None

    @classmethod
    def from_env(cls, env, **kwargs):
        from . import r2, watch_targets
        kwargs.setdefault("extra", watch_targets.fields)
        return cls(r2.client_from_env(env), env["GITHUB_RUN_ID"], env.get("GITHUB_RUN_ATTEMPT", "1"), **kwargs)

    def beat(self):
        """Called by the main loop on every pass; only records the time."""
        self.loop_at = self.wall()

    def _extra(self):
        try:
            return self.extra() if self.extra else {}
        except Exception as error:  # the scheduler still needs the times
            self.emit({"event": "coordinator_heartbeat_extra_failed", "error": type(error).__name__})
            return {}

    def write(self):
        body = json.dumps({**self._extra(), "schema": SCHEMA, "run_id": self.run_id, "attempt": self.attempt,
                           "loop_at": self.loop_at.isoformat(), "written_at": self.wall().isoformat()},
                          separators=(",", ":")).encode()
        try:
            self.client.put(KEY, body, cache_control=CACHE_CONTROL)
        except Exception as error:  # a heartbeat never stops chart production
            self.failures += 1
            if self.failures in (1, 5) or self.failures % 30 == 0:
                self.emit({"event": "coordinator_heartbeat_failed", "error": type(error).__name__,
                           "failures": self.failures})
            return False
        self.failures = 0
        return True

    def _loop(self):
        while True:
            self.write()
            if self.stop.wait(self.interval):
                return

    def start(self):
        self.thread = threading.Thread(target=self._loop, name="coordinator-heartbeat", daemon=True)
        self.thread.start()
        return self

    def close(self, timeout=10):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=timeout)
            if r2_refusals.summary():   # a short run may end before the next write, and the stall alert reads this
                self.write()
