"""Bounded image IO; reservations and publication callbacks stay on the caller."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections import deque
from threading import local
import time


class UploadBudgetExceeded(OverflowError):
    def __init__(self, size):
        super().__init__("Image budget reached; publish retention cleanup before continuing")
        self.size = size


def _hash_file(path):
    import hashlib
    digest, size = hashlib.sha256(), 0
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk); size += len(chunk)
    return digest.hexdigest(), size


class UploadPool:
    def __init__(self, store, workers=1, *, mirror=None, r2_only=False):
        if workers not in (1, 2, 3, 4):
            raise ValueError("Use one to four upload workers")
        self.store, self.workers = store, workers
        # Optional R2 copy made on the same IO thread, after the Drive upload succeeded.
        self.mirror = mirror
        # With r2_only the image goes to R2 alone; Drive is used only if that upload fails.
        self.r2_only = r2_only
        self.drive_fallbacks = 0
        self.local = local()
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="chart-upload") if workers > 1 else None

    def upload(self, item):
        if self.r2_only and self.mirror is not None:
            from . import r2, policy
            sha256, size = _hash_file(item["path"])
            name = self.mirror.mirror(item["path"], item["key"], sha256, only=getattr(self.store, "detached", False),
                                      coarse=bool(item.get("coarse")))
            if name:
                model, cycle = policy.KEY_PATTERN.fullmatch(item["key"]).groups()[:2]
                return {"file_id": r2.r2_file_id(name), "url": r2.public_url(model, cycle, name), "size": size,
                        "sha256": sha256, "key": item["key"], "r2": name, "storage_account": r2.R2_ACCOUNT}
            self.drive_fallbacks += 1
            return self._drive(item)
        info = self._drive(item)
        if self.mirror is not None:
            name = self.mirror.mirror(item["path"], item["key"], info["sha256"], coarse=bool(item.get("coarse")))
            if name:
                info = {**info, "r2": name}
        return info

    def _drive(self, item):
        if self.executor is None:
            info = self.store.upload_image(item["path"], item["key"])
        else:
            if not hasattr(self.local, "store"):
                self.local.store = self.store.new_upload_worker()
            info = self.local.store.upload_image(item["path"], item["key"])
        return info

    def run(self, items, reserve, release, record):
        """Drain successful in-flight uploads even when another image fails."""
        if self.executor is None:
            for item in items:
                reserve(item)
                try:
                    info = self.upload(item)
                finally:
                    release(item)
                record(item, info)
            return
        remaining, pending, failure = list(reversed(items)), {}, None
        try:
            while remaining or pending:
                while remaining and len(pending) < self.workers and failure is None:
                    item = remaining[-1]
                    try:
                        reserve(item)
                    except UploadBudgetExceeded as exception:
                        if not pending:
                            failure = exception
                        break
                    remaining.pop()
                    pending[self.executor.submit(self.upload, item)] = item
                if not pending:
                    break
                completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    item = pending.pop(future)
                    release(item)
                    try:
                        record(item, future.result())
                    except Exception as exception:
                        failure = failure or exception
                if failure:
                    remaining.clear()
            if failure:
                raise failure
        finally:
            for future in pending:
                future.cancel()
            if pending:
                wait(pending)

    def close(self):
        if self.executor:
            self.executor.shutdown(wait=True, cancel_futures=True)


class StreamingUploads:
    """One coordinator feeds all leads into the same bounded upload pool."""

    sending = False   # an image is recorded as soon as it is stored, so no publication waits for it

    def __init__(self, pool, reserve, release, record, skip=None):
        """``skip(item, exception)`` returns True when production can go on without this image."""
        self.pool, self.reserve, self.release, self.record = pool, reserve, release, record
        self.skip = skip
        self.waiting, self.pending = deque(), {}
        self.failure = None

    def enqueue(self, items):
        self.waiting.extend(items)

    def discard(self, unwanted):
        """Forget images that are not being sent yet."""
        self.waiting = deque(item for item in self.waiting if not unwanted(item))

    @property
    def backlog(self):
        return len(self.waiting) + len(self.pending)

    def finish(self):
        pass

    def close(self):
        pass

    def _failed(self, item, exception):
        if self.skip is None or not self.skip(item, exception):
            self.failure = self.failure or exception

    def __bool__(self):
        return bool(self.waiting or self.pending)

    def upload(self, item):
        started = time.monotonic()
        return self.pool.upload(item), round(time.monotonic() - started, 3)

    def poll(self, *, block=False):
        if self.failure:
            self.waiting.clear()
        # Keep the IO threads fed while the coordinator saves/publishes a manifest.
        while self.waiting and len(self.pending) < self.pool.workers * 8 and self.failure is None:
            item = self.waiting[0]
            try:
                self.reserve(item)
            except Exception as exception:
                self.failure = exception
                self.waiting.clear()
                break
            self.waiting.popleft()
            if self.pool.executor is None:
                try:
                    info, seconds = self.upload(item)
                    self.record({**item, "upload_seconds": seconds}, info)
                except Exception as exception:
                    self._failed(item, exception)
                finally:
                    self.release(item)
                break
            self.pending[self.pool.executor.submit(self.upload, item)] = item
        if self.pending:
            done, _ = wait(self.pending, timeout=.2 if block else 0, return_when=FIRST_COMPLETED)
            for future in done:
                item = self.pending.pop(future)
                self.release(item)
                try:
                    info, seconds = future.result()
                    self.record({**item, "upload_seconds": seconds}, info)
                except Exception as exception:
                    self._failed(item, exception)
        if self.failure and not self.pending:
            raise self.failure

    def drain(self):
        while self:
            self.poll(block=True)


# An interval brings a median of 13 images and at most 137 (12-22); a pack holds at most this much, so that one
# request stays short and a lost one costs little.
PACK_IMAGES = 32
PACK_BYTES = 8 * 1024 ** 2
PACK_WORKERS = 2
# The last images of an interval leave this long before the page's list is written: about one request.
PACK_LEAD_SECONDS = 2
# A list that is due waits at most this long for a pack on its way.
PACK_GRACE_SECONDS = 5
# After this many packs that R2 did not take, the rest of the run sends single images again.
PACK_FAILURES = 2


class PackedUploads:
    """StreamingUploads that stores the images of one publication interval as one object (R2 bills writes).

    The page shows an image only once the next list names it, so waiting for the others of the same interval costs
    almost no time. ``record`` is called when the pack is stored. With ``singles`` every image is stored on its own
    first, as without packs. The images of a pack that R2 does not take are sent one by one.
    """

    def __init__(self, pool, reserve, release, record, skip=None, *, interval, published_at, singles=False,
                 clock=time.monotonic):
        """``published_at()`` is the time of the last publication on ``clock``, ``interval`` their spacing."""
        self.pool, self.reserve, self.release, self.record = pool, reserve, release, record
        self.single = StreamingUploads(pool, reserve, release, self._stored_alone, skip)
        # Its own threads: with ``singles`` a pack would otherwise queue behind images of the next one.
        self.executor = ThreadPoolExecutor(PACK_WORKERS, thread_name_prefix="chart-pack") if pool.executor else None
        self.singles, self.clock = singles, clock
        self.wait, self.published_at = max(0, interval - PACK_LEAD_SECONDS), published_at
        self.loose, self.packs = deque(), {}   # (item, its own record or None); {future: such pairs}
        self.sealed_at, self.failures, self.closing = float("-inf"), 0, False

    @property
    def packing(self):
        return self.failures < PACK_FAILURES

    @property
    def sending(self):
        return bool(self.packs)

    @property
    def waiting(self):
        return [*self.single.waiting, *(item for item, _ in self.loose)]

    @property
    def backlog(self):
        return self.single.backlog + len(self.packs)   # loose images leave by themselves: at most one pack

    def __bool__(self):
        return bool(self.single or self.loose or self.packs)

    def enqueue(self, items):
        if self.packing and not self.singles:
            self.loose.extend((item, None) for item in items)
        else:
            self.single.enqueue(items)

    def discard(self, unwanted):
        self.single.discard(unwanted)
        self.loose = deque(entry for entry in self.loose if not unwanted(entry[0]))

    def finish(self):
        """No more images will come: what is left need not wait for the next publication."""
        self.closing = True

    def close(self):
        if self.executor:
            self.executor.shutdown(wait=True, cancel_futures=True)

    def _stored_alone(self, item, info):
        if self.packing and self.singles:
            self.loose.append((item, info))
        else:
            self.record(item, info)

    def _record(self, item, info):
        try:
            self.record(item, info)
        except Exception as exception:
            self.single._failed(item, exception)

    def _without_pack(self, entries):
        for item, info in entries:
            if info is None:
                self.single.enqueue([item])
            else:
                self._record(item, info)

    def _due(self):
        if self.closing and not self.single:
            return True
        # Once per publication, even when that is late or has nothing to show.
        return self.clock() - max(self.published_at(), self.sealed_at) >= self.wait

    def _next_pack(self):
        """The oldest images that fill a pack, or all of them once the next publication is near."""
        entries, size = [], 0
        for entry in self.loose:
            if len(entries) == PACK_IMAGES or entries and size + entry[0]["size"] > PACK_BYTES:
                return entries
            entries.append(entry)
            size += entry[0]["size"]
        if len(entries) < PACK_IMAGES and size < PACK_BYTES:
            if not self._due():
                return []
            self.sealed_at = self.clock()
        return entries

    def _seal(self):
        while self.loose and self.packing and self.single.failure is None:
            entries = []
            for item, info in self._next_pack():
                if info is None:
                    try:
                        self.reserve(item)
                    except Exception as exception:
                        self.single.failure = exception
                        break
                entries.append((item, info))
            if not entries:
                return
            for _ in entries:
                self.loose.popleft()
            if self.executor is None:
                self._finished(entries, lambda: self._send(entries))
            else:
                self.packs[self.executor.submit(self._send, entries)] = entries

    def _send(self, entries):
        started = time.monotonic()
        return self.pool.mirror.pack(entries), round(time.monotonic() - started, 3)

    def _finished(self, entries, result):
        for item, info in entries:
            if info is None:
                self.release(item)
        try:
            records, seconds = result()
        except Exception:   # reported by ImageMirror.pack
            self.failures += 1
            self._without_pack(entries)
            return
        for (item, _), info in zip(entries, records):
            self._record({**item, "upload_seconds": seconds}, info)

    def poll(self, *, block=False):
        try:
            self.single.poll()
        except Exception as exception:
            if exception is not self.single.failure:
                raise   # its own failure is raised below, once the packs on their way are recorded too
        self._seal()
        if self.single.failure is not None or not self.packing:
            # After a failure nothing new is sent, but what is stored on its own already is kept.
            entries, self.loose = self.loose, deque()
            self._without_pack(entry for entry in entries if self.single.failure is None or entry[1] is not None)
        futures = [*self.single.pending, *self.packs]
        if futures:
            done, _ = wait(futures, timeout=.2 if block else 0, return_when=FIRST_COMPLETED)
            for future in done:
                if future in self.packs:
                    self._finished(self.packs.pop(future), future.result)
        elif block and self.loose:
            time.sleep(.2)
        if self.single.failure is not None and not self.single.pending and not self.packs:
            raise self.single.failure

    def drain(self):
        self.finish()
        while self:
            self.poll(block=True)
