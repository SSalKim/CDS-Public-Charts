"""Keep a model cycle's charts appearing in lead order when two compute pools finish out of order."""
import time

from . import policy

# A lead waits for earlier leads at most this long, so a stuck lead cannot hide later ones.
HOLD_SECONDS = 600


class PublishOrder:
    def __init__(self, *, hold_seconds=HOLD_SECONDS, clock=time.monotonic, report=None):
        self.hold_seconds, self.clock, self.report = hold_seconds, clock, report
        self.since = {}
        self.expired = set()

    def held(self, rows, waiting, unfinished, uploading=()):
        """Keys in waiting to keep out of the public manifest for now.

        rows: {key: row} of every uploaded image. waiting: keys uploaded in this run and not yet
        public. unfinished: {(model, cycle): {hour: expected keys}} of leads still being made or
        ready to start. uploading: keys whose upload has not finished. An image waits while an
        earlier lead of its model cycle is unfinished and still lacks the same product and domain,
        or is uploading it. A lead waits at most hold_seconds from its first wait. The earlier key is
        built without policy.key, since an earlier lead may not carry the product at all (UKMO
        00/12Z leads up to 144 h are Korea precipitation only) and is then simply not waited for."""
        now = self.clock()
        unfinished = {cycle:{hour:frozenset(keys) for hour,keys in hours.items()} for cycle,hours in unfinished.items()}
        for key in uploading:
            match = policy.KEY_PATTERN.fullmatch(key)
            if match and key not in rows:
                hours = unfinished.setdefault((match[1],match[2]),{})
                hours[int(match[3])] = hours.get(int(match[3]),frozenset()) | {key}
        held, present = set(), set()
        for key in waiting:
            row = rows.get(key)
            if row is None:
                continue
            model, cycle, hour = lead = row["model"], row["cycle"], row["hour"]
            present.add(lead)
            # Our ECMWF Korea charts of KMA's leads never hold back the 252-360 h charts, which nobody else has.
            behind = [earlier for earlier,expected in unfinished.get((model,cycle),{}).items()
                      if earlier < hour and policy.korea_only(model,cycle,earlier) == policy.korea_only(model,cycle,hour) and (missing := f"{model}/{cycle}/{earlier:03}/{row['product']}/{row['domain']}")
                      in expected and missing not in rows]
            if not behind:
                continue
            if lead not in self.since:
                self.since[lead] = now
                self._report("publication_held",lead,behind_hour=min(behind))
            if now-self.since[lead] < self.hold_seconds:
                held.add(key)
            elif lead not in self.expired:
                self.expired.add(lead)
                self._report("publication_hold_expired",lead,behind_hour=min(behind),
                             held_seconds=round(now-self.since[lead],1))
        self.since = {lead:value for lead,value in self.since.items() if lead in present}
        self.expired &= present
        return held

    def held_seconds(self, row):
        """Seconds the row's lead waited, while it is still tracked."""
        since = self.since.get((row["model"],row["cycle"],row["hour"]))
        return None if since is None else round(self.clock()-since,1)

    def _report(self, event, lead, **extra):
        if self.report:
            self.report({"event":event,"model":lead[0],"cycle":lead[1],"hour":lead[2],**extra})
