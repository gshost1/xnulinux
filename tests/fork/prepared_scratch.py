# SPDX-License-Identifier: GPL-2.0-only
"""Bounded pool of prepared private temporary scratch files.

The pool is synchronous by design: scratch files are prepared only by an
explicit replenish() call, and capacity is returned only after a consumed
scratch's close completes. There are no timers, background workers, or
implicit cleanup passes.
"""

import dataclasses
import tempfile
import threading
import time
from collections import deque


class ScratchError(RuntimeError):
    """Base class for prepared scratch pool errors."""


class ScratchPreparationError(ScratchError):
    """One scratch preparation attempt failed."""


class ScratchCleanupError(ScratchError):
    """One scratch cleanup attempt failed."""


class ScratchPoolClosed(ScratchError):
    """The prepared scratch pool has been closed."""


@dataclasses.dataclass(frozen=True)
class ScratchStats:
    capacity: int
    available: int
    in_use: int
    cleanup_pending: int
    preparing: int
    committed: int
    misses: int
    queue_waits: int
    queue_wait_total: float
    queue_wait_max: float
    prepared: int
    prep_failures: int
    cleanup_attempts: int
    cleanups: int
    cleanup_failures: int
    cleanup_duration_total: float
    cleanup_duration_max: float

    def as_dict(self):
        return dataclasses.asdict(self)


class _Record:
    __slots__ = ("file", "state", "cleanup_lock")

    def __init__(self, fileobj):
        self.file = fileobj
        self.state = "preparing"
        self.cleanup_lock = threading.Lock()


class ScratchLease:
    """Exclusive handle for one prepared scratch file."""

    def __init__(self, pool, record):
        self._pool = pool
        self._record = record
        self.file = record.file

    def release(self):
        self._pool._cleanup_record(self._record)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


class PreparedScratchPool:
    """Prepare bounded private temporary copies of synthetic bytes.

    try_consume() returns None when no prepared scratch is available.
    consume() blocks for a prepared scratch and is for explicit waiting.
    Neither method prepares a replacement; replenishment is only through
    replenish(). close() stops admission permanently and synchronously
    releases unconsumed scratches.
    """

    def __init__(self, capacity, contents, *, clock=None, file_factory=None):
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity <= 0:
            raise ValueError("capacity must be a positive integer")
        self.capacity = capacity
        self._clock = time.monotonic if clock is None else clock
        if callable(contents):
            self._contents = contents
        else:
            payload = bytes(contents)
            self._contents = lambda: payload
        if file_factory is None:
            self._file_factory = lambda: tempfile.TemporaryFile(mode="w+b")
        else:
            self._file_factory = file_factory

        self._cond = threading.Condition()
        self._closed = False
        self._available = deque()
        self._outstanding = set()
        self._preparing = 0
        self._misses = 0
        self._queue_waits = 0
        self._queue_wait_total = 0.0
        self._queue_wait_max = 0.0
        self._prepared = 0
        self._prep_failures = 0
        self._cleanup_attempts = 0
        self._cleanups = 0
        self._cleanup_failures = 0
        self._cleanup_duration_total = 0.0
        self._cleanup_duration_max = 0.0

    def _prepare_one(self):
        data = bytes(self._contents())
        fileobj = self._file_factory()
        record = _Record(fileobj)
        try:
            written = fileobj.write(data)
            if written != len(data):
                raise OSError(f"short scratch write: {written} of {len(data)} bytes")
            fileobj.flush()
            fileobj.seek(0)
        except BaseException as exc:
            return record, exc
        return record, None

    def _close_failed_preparation(self, record):
        start = self._clock()
        try:
            record.file.close()
        except BaseException as exc:
            return exc, self._clock() - start
        return None, self._clock() - start

    def _finish_failed_preparation(self, record=None, cleanup_error=None, cleanup_duration=0.0):
        with self._cond:
            self._preparing -= 1
            self._prep_failures += 1
            if record is None:
                return
            self._cleanup_attempts += 1
            self._cleanup_duration_total += cleanup_duration
            self._cleanup_duration_max = max(self._cleanup_duration_max, cleanup_duration)
            if cleanup_error is None:
                self._cleanups += 1
                record.state = "cleaned"
            else:
                self._cleanup_failures += 1
                record.state = "cleanup_failed"
                self._outstanding.add(record)

    @staticmethod
    def _raise_preparation_failure(error):
        if isinstance(error, Exception):
            raise ScratchPreparationError(f"scratch preparation failed: {error}") from error
        raise error

    def replenish(self, limit=None):
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise ValueError("limit must be a non-negative integer or None")
        with self._cond:
            if self._closed:
                raise ScratchPoolClosed("prepared scratch pool is closed")
        effective_limit = self.capacity if limit is None else limit
        made = 0
        while made < effective_limit:
            with self._cond:
                if self._closed:
                    break
                committed = len(self._available) + len(self._outstanding) + self._preparing
                if committed >= self.capacity:
                    break
                self._preparing += 1
            try:
                record, preparation_error = self._prepare_one()
            except BaseException as exc:
                self._finish_failed_preparation()
                self._raise_preparation_failure(exc)
            if preparation_error is not None:
                cleanup_error, cleanup_duration = self._close_failed_preparation(record)
                self._finish_failed_preparation(record, cleanup_error, cleanup_duration)
                self._raise_preparation_failure(preparation_error)
            close_before_publish = False
            with self._cond:
                self._preparing -= 1
                self._prepared += 1
                if self._closed:
                    record.state = "closing"
                    self._outstanding.add(record)
                    close_before_publish = True
                else:
                    record.state = "ready"
                    self._available.append(record)
                    made += 1
                    self._cond.notify()
            if close_before_publish:
                self._cleanup_record(record)
        return made

    def _take_available_locked(self):
        record = self._available.popleft()
        record.state = "in_use"
        self._outstanding.add(record)
        return record

    def try_consume(self):
        with self._cond:
            if self._closed:
                raise ScratchPoolClosed("prepared scratch pool is closed")
            if not self._available:
                self._misses += 1
                return None
            record = self._take_available_locked()
        return ScratchLease(self, record)

    def _record_queue_wait_locked(self, wait_start):
        if wait_start is None:
            return
        waited = self._clock() - wait_start
        self._queue_waits += 1
        self._queue_wait_total += waited
        self._queue_wait_max = max(self._queue_wait_max, waited)

    def consume(self):
        wait_start = None
        with self._cond:
            while not self._available:
                if self._closed:
                    self._record_queue_wait_locked(wait_start)
                    raise ScratchPoolClosed("prepared scratch pool is closed")
                if wait_start is None:
                    wait_start = self._clock()
                    self._misses += 1
                self._cond.wait()
            record = self._take_available_locked()
            self._record_queue_wait_locked(wait_start)
        return ScratchLease(self, record)

    def close(self):
        """Stop admission and synchronously release every unconsumed scratch.

        Returns True when nothing is preparing or outstanding. In-use leases are
        left untouched; retry close() after they are released or after a failed
        cleanup has been repaired.
        """
        with self._cond:
            self._closed = True
            self._cond.notify_all()
            # Keep ownership until every idle record is tracked. An interrupted
            # drain can leave records in closing before cleanup even starts.
            for record in self._available:
                record.state = "closing"
                self._outstanding.add(record)
            self._available.clear()
            records = [
                record for record in self._outstanding
                if record.state in ("closing", "cleanup_failed")
                and not record.cleanup_lock.locked()
            ]

        fatal_error = None
        for record in records:
            try:
                self._cleanup_record(record)
            except ScratchCleanupError:
                pass
            except BaseException as exc:
                if fatal_error is None:
                    fatal_error = exc
        if fatal_error is not None:
            raise fatal_error

        with self._cond:
            return not self._available and not self._outstanding and self._preparing == 0

    def retry_failed_cleanups(self):
        with self._cond:
            records = [record for record in self._outstanding if record.state == "cleanup_failed"]
        cleaned = 0
        for record in records:
            if self._cleanup_record(record):
                cleaned += 1
        return cleaned

    def _cleanup_record(self, record):
        with record.cleanup_lock:
            with self._cond:
                if record.state == "cleaned":
                    return False
            start = self._clock()
            try:
                record.file.close()
            except BaseException as exc:
                duration = self._clock() - start
                with self._cond:
                    self._cleanup_attempts += 1
                    self._cleanup_failures += 1
                    self._cleanup_duration_total += duration
                    self._cleanup_duration_max = max(self._cleanup_duration_max, duration)
                    record.state = "cleanup_failed"
                    self._outstanding.add(record)
                if isinstance(exc, Exception):
                    raise ScratchCleanupError(f"scratch cleanup failed: {exc}") from exc
                raise
            duration = self._clock() - start
            with self._cond:
                self._cleanup_attempts += 1
                self._cleanups += 1
                self._cleanup_duration_total += duration
                self._cleanup_duration_max = max(self._cleanup_duration_max, duration)
                record.state = "cleaned"
                self._outstanding.discard(record)
                self._cond.notify()
            return True

    def stats(self):
        with self._cond:
            cleanup_pending = sum(1 for record in self._outstanding if record.state == "cleanup_failed")
            committed = len(self._available) + len(self._outstanding) + self._preparing
            return ScratchStats(
                capacity=self.capacity,
                available=len(self._available),
                in_use=len(self._outstanding),
                cleanup_pending=cleanup_pending,
                preparing=self._preparing,
                committed=committed,
                misses=self._misses,
                queue_waits=self._queue_waits,
                queue_wait_total=self._queue_wait_total,
                queue_wait_max=self._queue_wait_max,
                prepared=self._prepared,
                prep_failures=self._prep_failures,
                cleanup_attempts=self._cleanup_attempts,
                cleanups=self._cleanups,
                cleanup_failures=self._cleanup_failures,
                cleanup_duration_total=self._cleanup_duration_total,
                cleanup_duration_max=self._cleanup_duration_max,
            )
