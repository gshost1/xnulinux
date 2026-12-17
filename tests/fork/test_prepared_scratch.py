# SPDX-License-Identifier: GPL-2.0-only
"""Deterministic tests for the bounded prepared scratch pool."""

import io
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import prepared_scratch


class ManualClock:
    def __init__(self):
        self.value = 0.0
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.value

    def advance(self, amount):
        with self.lock:
            self.value += amount


class WaitingClock(ManualClock):
    def __init__(self):
        super().__init__()
        self.calls = 0
        self.second_wait_started = threading.Event()

    def __call__(self):
        with self.lock:
            self.calls += 1
            if self.calls == 2:
                self.second_wait_started.set()
            return self.value


class FlakyCloseFile(io.BytesIO):
    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        self.clock.advance(2.0)
        if self.close_calls == 1:
            raise OSError("injected close failure")
        super().close()


class FailingWriteFile(io.BytesIO):
    def __init__(self, close_failures, write_error=None):
        super().__init__()
        self.close_failures = close_failures
        self.write_error = OSError("injected write failure") if write_error is None else write_error
        self.close_error = OSError("injected close failure")
        self.close_calls = 0
        self.committed_during_close = []
        self.pool = None

    def write(self, data):
        raise self.write_error

    def close(self):
        self.close_calls += 1
        if self.pool is not None:
            self.committed_during_close.append(self.pool.stats().committed)
        if self.close_calls <= self.close_failures:
            raise self.close_error
        super().close()


class PreparedScratch(unittest.TestCase):
    def test_capacity_returns_after_cleanup_and_next_copy_is_fresh(self):
        pool = prepared_scratch.PreparedScratchPool(1, b"seed")
        self.assertEqual(pool.replenish(), 1)
        self.assertEqual(pool.replenish(), 0)

        with pool.consume() as first:
            self.assertEqual(first.file.read(), b"seed")
            first_file = first.file
            first.file.seek(0)
            first.file.write(b"used")
            first.file.flush()
            self.assertEqual(pool.replenish(), 0)
            self.assertEqual(pool.stats().in_use, 1)

        stats = pool.stats()
        self.assertEqual((stats.committed, stats.in_use, stats.cleanup_pending), (0, 0, 0))
        self.assertEqual(pool.replenish(), 1)
        with pool.consume() as second:
            self.assertIsNot(second.file, first_file)
            self.assertEqual(second.file.read(), b"seed")
        self.assertEqual(pool.stats().committed, 0)

    def test_concurrent_consumers_misses_queue_wait_and_exclusive_leases(self):
        clock = WaitingClock()

        def contents():
            clock.advance(1.0)
            return b"chunk"

        pool = prepared_scratch.PreparedScratchPool(2, contents, clock=clock)
        first_acquired = threading.Event()
        results = {}
        errors = []

        def consume_one(index):
            try:
                with pool.consume() as lease:
                    results[index] = (lease.file, lease.file.read())
                    first_acquired.set()
            except BaseException as exc:
                errors.append((index, exc))

        threads = [threading.Thread(target=consume_one, args=(index,)) for index in (0, 1)]
        for thread in threads:
            thread.start()

        clock.second_wait_started.wait()
        waiting_stats = pool.stats()
        self.assertEqual(pool.replenish(1), 1)
        first_acquired.wait()
        self.assertEqual(pool.replenish(1), 1)
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(sorted(results), [0, 1])
        self.assertIsNot(results[0][0], results[1][0])
        self.assertEqual((results[0][1], results[1][1]), (b"chunk", b"chunk"))
        self.assertEqual((waiting_stats.misses, waiting_stats.queue_waits), (2, 0))
        stats = pool.stats()
        self.assertEqual((stats.misses, stats.queue_waits), (2, 2))
        self.assertEqual(stats.queue_wait_total, 3.0)
        self.assertEqual(stats.queue_wait_max, 2.0)

    def test_try_consume_miss_is_nonblocking_and_separate_from_queue_waits(self):
        pool = prepared_scratch.PreparedScratchPool(1, b"seed")
        self.assertIsNone(pool.try_consume())
        stats = pool.stats()
        self.assertEqual((stats.misses, stats.queue_waits), (1, 0))

        self.assertEqual(pool.replenish(), 1)
        lease = pool.try_consume()
        self.assertIsNotNone(lease)
        with lease:
            self.assertEqual(lease.file.read(), b"seed")
        stats = pool.stats()
        self.assertEqual((stats.misses, stats.queue_waits), (1, 0))
        self.assertEqual((stats.committed, stats.available, stats.in_use), (0, 0, 0))

    def test_zero_capacity_is_rejected(self):
        with self.assertRaises(ValueError):
            prepared_scratch.PreparedScratchPool(0, b"seed")

    def test_default_replenish_is_capped_at_capacity_when_slots_are_recycled(self):
        content_calls = 0
        recycled = 0
        pool = None

        def contents():
            nonlocal content_calls, recycled
            content_calls += 1
            if content_calls == 2:
                lease = pool.consume()
                lease.release()
                recycled += 1
            elif content_calls > 2:
                raise RuntimeError("default replenish was not capped")
            return b"seed"

        pool = prepared_scratch.PreparedScratchPool(2, contents)
        self.assertEqual(pool.replenish(), 2)
        self.assertEqual((content_calls, recycled), (2, 1))
        stats = pool.stats()
        self.assertEqual((stats.prepared, stats.available, stats.committed), (2, 1, 1))
        with pool.consume():
            pass

    def test_capacity_is_committed_while_replenishment_is_preparing(self):
        entered = threading.Event()
        release_contents = threading.Event()
        errors = []
        made = []

        def contents():
            entered.set()
            release_contents.wait()
            return b"seed"

        pool = prepared_scratch.PreparedScratchPool(1, contents)

        def replenish():
            try:
                made.append(pool.replenish())
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=replenish)
        worker.start()
        entered.wait()
        stats_during = pool.stats()
        second_result = pool.replenish()
        release_contents.set()
        worker.join()

        self.assertEqual(errors, [])
        self.assertFalse(worker.is_alive())
        self.assertEqual(made, [1])
        self.assertEqual(second_result, 0)
        self.assertEqual((stats_during.preparing, stats_during.committed, stats_during.available), (1, 1, 0))
        self.assertEqual((pool.stats().preparing, pool.stats().available), (0, 1))
        with pool.consume():
            pass

    def test_preparation_failure_is_counted_and_replenishment_can_retry(self):
        calls = []

        def contents():
            calls.append(None)
            if len(calls) == 1:
                raise OSError("injected preparation failure")
            return b"seed"

        pool = prepared_scratch.PreparedScratchPool(1, contents)
        with self.assertRaises(prepared_scratch.ScratchPreparationError) as cm:
            pool.replenish()
        self.assertIsInstance(cm.exception.__cause__, OSError)
        stats = pool.stats()
        self.assertEqual((stats.prepared, stats.prep_failures, stats.committed), (0, 1, 0))

        self.assertEqual(pool.replenish(), 1)
        stats = pool.stats()
        self.assertEqual((stats.prepared, stats.prep_failures, stats.available), (1, 1, 1))
        with pool.consume():
            pass

    def test_preparation_teardown_holds_reservation_and_successful_close_returns_capacity(self):
        failing_file = FailingWriteFile(close_failures=0)
        replacement_file = io.BytesIO()
        files = iter((failing_file, replacement_file))
        pool = prepared_scratch.PreparedScratchPool(1, b"seed", file_factory=lambda: next(files))
        failing_file.pool = pool

        with self.assertRaises(prepared_scratch.ScratchPreparationError) as cm:
            pool.replenish()
        self.assertIs(cm.exception.__cause__, failing_file.write_error)
        self.assertEqual(failing_file.committed_during_close, [1])
        self.assertTrue(failing_file.closed)
        stats = pool.stats()
        self.assertEqual((stats.preparing, stats.committed, stats.cleanup_pending), (0, 0, 0))
        self.assertEqual((stats.prep_failures, stats.cleanup_attempts, stats.cleanups), (1, 1, 1))

        self.assertEqual(pool.replenish(), 1)
        with pool.consume() as lease:
            self.assertIs(lease.file, replacement_file)

    def test_failed_write_and_failed_close_are_retained_for_retry_without_masking_write(self):
        failing_file = FailingWriteFile(close_failures=1)
        replacement_file = io.BytesIO()
        files = iter((failing_file, replacement_file))
        pool = prepared_scratch.PreparedScratchPool(1, b"seed", file_factory=lambda: next(files))
        failing_file.pool = pool

        with self.assertRaises(prepared_scratch.ScratchPreparationError) as cm:
            pool.replenish()
        self.assertIs(cm.exception.__cause__, failing_file.write_error)
        self.assertEqual(failing_file.committed_during_close, [1])
        self.assertFalse(failing_file.closed)
        stats = pool.stats()
        self.assertEqual((stats.preparing, stats.committed, stats.cleanup_pending), (0, 1, 1))
        self.assertEqual((stats.prep_failures, stats.cleanup_attempts, stats.cleanup_failures), (1, 1, 1))
        self.assertEqual(stats.cleanups, 0)
        self.assertEqual(pool.replenish(), 0)

        self.assertEqual(pool.retry_failed_cleanups(), 1)
        self.assertTrue(failing_file.closed)
        stats = pool.stats()
        self.assertEqual((stats.committed, stats.cleanup_pending), (0, 0))
        self.assertEqual((stats.cleanup_attempts, stats.cleanup_failures, stats.cleanups), (2, 1, 1))

        self.assertEqual(pool.replenish(), 1)
        with pool.consume() as lease:
            self.assertIs(lease.file, replacement_file)

    def test_baseexception_does_not_leak_preparing(self):
        class FatalPreparation(BaseException):
            pass

        failure = FatalPreparation("injected base preparation failure")
        failing_file = FailingWriteFile(close_failures=0, write_error=failure)
        files = iter((failing_file,))
        pool = prepared_scratch.PreparedScratchPool(1, b"seed", file_factory=lambda: next(files))
        failing_file.pool = pool

        with self.assertRaises(FatalPreparation) as cm:
            pool.replenish()
        self.assertIs(cm.exception, failure)
        self.assertEqual(failing_file.committed_during_close, [1])
        self.assertTrue(failing_file.closed)
        stats = pool.stats()
        self.assertEqual((stats.preparing, stats.prep_failures, stats.committed), (0, 1, 0))
        self.assertEqual((stats.cleanup_attempts, stats.cleanups), (1, 1))

    def test_cleanup_failure_is_preserved_for_retry_and_timed(self):
        clock = ManualClock()
        flaky = FlakyCloseFile(clock)
        pool = prepared_scratch.PreparedScratchPool(
            1, b"seed", clock=clock, file_factory=lambda: flaky
        )
        self.assertEqual(pool.replenish(), 1)
        lease = pool.consume()

        with self.assertRaises(prepared_scratch.ScratchCleanupError):
            lease.release()
        stats = pool.stats()
        self.assertEqual((stats.committed, stats.cleanup_pending), (1, 1))
        self.assertEqual((stats.cleanup_attempts, stats.cleanup_failures, stats.cleanups), (1, 1, 0))
        self.assertEqual((stats.cleanup_duration_total, stats.cleanup_duration_max), (2.0, 2.0))
        self.assertEqual(pool.replenish(), 0)

        self.assertEqual(pool.retry_failed_cleanups(), 1)
        stats = pool.stats()
        self.assertEqual((stats.committed, stats.cleanup_pending), (0, 0))
        self.assertEqual((stats.cleanup_attempts, stats.cleanup_failures, stats.cleanups), (2, 1, 1))
        self.assertEqual((stats.cleanup_duration_total, stats.cleanup_duration_max), (4.0, 2.0))
        lease.release()
        self.assertEqual(flaky.close_calls, 2)


if __name__ == "__main__":
    unittest.main()
