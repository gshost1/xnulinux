# SPDX-License-Identifier: GPL-2.0-only
"""Deterministic shutdown tests for the prepared scratch pool."""

import io
import os
import sys
import threading
import unittest
from unittest.mock import patch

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
        self.started = threading.Event()

    def __call__(self):
        value = super().__call__()
        self.started.set()
        return value


class TrackedFile(io.BytesIO):
    def __init__(self, close_failures=0):
        super().__init__()
        self.close_failures = close_failures
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        if self.close_calls <= self.close_failures:
            raise OSError("injected close failure")
        super().close()


class WriteFailingTrackedFile(TrackedFile):
    def write(self, data):
        raise OSError("injected write failure")


class ScratchDrain(unittest.TestCase):
    def assert_closed_error(self, func):
        with self.assertRaises(prepared_scratch.ScratchPoolClosed) as cm:
            func()
        self.assertEqual(str(cm.exception), "prepared scratch pool is closed")

    def test_idle_prefill_close_releases_everything_and_stops_admission(self):
        files = [TrackedFile(), TrackedFile()]
        file_iter = iter(files)
        pool = prepared_scratch.PreparedScratchPool(
            2, b"seed", file_factory=lambda: next(file_iter)
        )
        self.assertEqual(pool.replenish(), 2)
        self.assertEqual((pool.stats().available, pool.stats().committed), (2, 2))

        self.assertTrue(pool.close())

        self.assertEqual([fileobj.closed for fileobj in files], [True, True])
        self.assertEqual([fileobj.close_calls for fileobj in files], [1, 1])
        stats = pool.stats()
        self.assertEqual((stats.available, stats.in_use, stats.preparing, stats.committed), (0, 0, 0, 0))
        self.assertEqual((stats.cleanup_attempts, stats.cleanups, stats.cleanup_failures), (2, 2, 0))
        self.assertTrue(pool.close())

        self.assert_closed_error(pool.try_consume)
        self.assert_closed_error(pool.consume)
        self.assert_closed_error(pool.replenish)

    def test_close_wakes_blocked_consume_with_clear_error(self):
        clock = WaitingClock()
        pool = prepared_scratch.PreparedScratchPool(1, b"seed", clock=clock)
        errors = []

        def consume():
            try:
                pool.consume()
            except BaseException as exc:
                errors.append(exc)

        consumer = threading.Thread(target=consume)
        consumer.start()
        clock.started.wait()
        clock.advance(3.0)

        self.assertTrue(pool.close())
        consumer.join()

        self.assertFalse(consumer.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], prepared_scratch.ScratchPoolClosed)
        self.assertEqual(str(errors[0]), "prepared scratch pool is closed")
        stats = pool.stats()
        self.assertEqual((stats.misses, stats.queue_waits), (1, 1))
        self.assertEqual((stats.queue_wait_total, stats.queue_wait_max), (3.0, 3.0))

    def test_close_releases_idle_files_without_stealing_in_use_lease(self):
        files = [TrackedFile(), TrackedFile()]
        file_iter = iter(files)
        pool = prepared_scratch.PreparedScratchPool(
            2, b"seed", file_factory=lambda: next(file_iter)
        )
        self.assertEqual(pool.replenish(), 2)
        lease = pool.consume()
        in_use_file = lease.file
        idle_file = files[1] if in_use_file is files[0] else files[0]

        self.assertFalse(pool.close())

        self.assertTrue(idle_file.closed)
        self.assertFalse(in_use_file.closed)
        stats = pool.stats()
        self.assertEqual((stats.available, stats.in_use, stats.committed), (0, 1, 1))
        self.assertEqual((stats.cleanup_attempts, stats.cleanups), (1, 1))

        lease.release()
        self.assertTrue(in_use_file.closed)
        self.assertTrue(pool.close())
        stats = pool.stats()
        self.assertEqual((stats.in_use, stats.committed, stats.cleanup_pending), (0, 0, 0))
        self.assertEqual((stats.cleanup_attempts, stats.cleanups, stats.cleanup_failures), (2, 2, 0))

    def test_interrupted_idle_close_preserves_lease_and_retries_owned_records(self):
        files = [TrackedFile(), TrackedFile(), TrackedFile()]
        file_iter = iter(files)
        pool = prepared_scratch.PreparedScratchPool(
            3, b"seed", file_factory=lambda: next(file_iter)
        )
        self.assertEqual(pool.replenish(), 3)
        lease = pool.consume()
        in_use_file = lease.file
        idle_files = [fileobj for fileobj in files if fileobj is not in_use_file]
        original_cleanup = pool._cleanup_record

        def interrupt(record):
            raise KeyboardInterrupt()

        pool._cleanup_record = interrupt
        with self.assertRaises(KeyboardInterrupt):
            pool.close()
        pool._cleanup_record = original_cleanup

        self.assertEqual([fileobj.close_calls for fileobj in files], [0, 0, 0])
        stats = pool.stats()
        self.assertEqual((stats.available, stats.in_use, stats.preparing, stats.committed), (0, 3, 0, 3))
        self.assertEqual((stats.cleanup_attempts, stats.cleanups), (0, 0))

        self.assertFalse(pool.close())

        self.assertEqual([fileobj.closed for fileobj in idle_files], [True, True])
        self.assertEqual([fileobj.close_calls for fileobj in idle_files], [1, 1])
        self.assertFalse(in_use_file.closed)
        self.assertEqual(in_use_file.close_calls, 0)
        stats = pool.stats()
        self.assertEqual((stats.in_use, stats.committed), (1, 1))
        self.assertEqual((stats.cleanup_attempts, stats.cleanups), (2, 2))

        lease.release()
        lease.release()  # A retried release must not close the same file twice.
        self.assertTrue(in_use_file.closed)
        self.assertTrue(pool.close())
        self.assertEqual([fileobj.close_calls for fileobj in files], [1, 1, 1])
        stats = pool.stats()
        self.assertEqual((stats.in_use, stats.committed, stats.cleanup_pending), (0, 0, 0))
        self.assertEqual((stats.cleanup_attempts, stats.cleanups, stats.cleanup_failures), (3, 3, 0))

    def test_interrupted_close_before_publish_retries_without_double_close(self):
        prepared_file = TrackedFile()
        close_results = []

        def contents():
            close_results.append(pool.close())
            return b"seed"

        pool = prepared_scratch.PreparedScratchPool(
            1, contents, file_factory=lambda: prepared_file
        )
        original_cleanup = pool._cleanup_record

        def interrupt(record):
            raise KeyboardInterrupt()

        pool._cleanup_record = interrupt
        with self.assertRaises(KeyboardInterrupt):
            pool.replenish()
        pool._cleanup_record = original_cleanup

        self.assertEqual(close_results, [False])
        self.assertFalse(prepared_file.closed)
        self.assertEqual(prepared_file.close_calls, 0)
        stats = pool.stats()
        self.assertEqual((stats.available, stats.in_use, stats.preparing, stats.committed), (0, 1, 0, 1))
        self.assertEqual((stats.prepared, stats.cleanup_attempts, stats.cleanups), (1, 0, 0))

        self.assertTrue(pool.close())

        self.assertTrue(prepared_file.closed)
        self.assertEqual(prepared_file.close_calls, 1)
        stats = pool.stats()
        self.assertEqual((stats.in_use, stats.committed, stats.cleanup_pending), (0, 0, 0))
        self.assertEqual((stats.cleanup_attempts, stats.cleanups), (1, 1))
        self.assertTrue(pool.close())
        self.assertEqual(prepared_file.close_calls, 1)

    def test_failed_preparation_close_failure_during_shutdown_retries_once(self):
        failing_file = WriteFailingTrackedFile(close_failures=1)
        close_results = []

        def contents():
            close_results.append(pool.close())
            return b"seed"

        pool = prepared_scratch.PreparedScratchPool(
            1, contents, file_factory=lambda: failing_file
        )
        with self.assertRaises(prepared_scratch.ScratchPreparationError) as cm:
            pool.replenish()

        self.assertEqual(str(cm.exception), "scratch preparation failed: injected write failure")
        self.assertEqual(close_results, [False])
        self.assertFalse(failing_file.closed)
        self.assertEqual(failing_file.close_calls, 1)
        stats = pool.stats()
        self.assertEqual((stats.available, stats.in_use, stats.preparing, stats.committed), (0, 1, 0, 1))
        self.assertEqual((stats.cleanup_pending, stats.prep_failures), (1, 1))
        self.assertEqual((stats.cleanup_attempts, stats.cleanups, stats.cleanup_failures), (1, 0, 1))

        self.assertTrue(pool.close())

        self.assertTrue(failing_file.closed)
        self.assertEqual(failing_file.close_calls, 2)
        stats = pool.stats()
        self.assertEqual((stats.in_use, stats.committed, stats.cleanup_pending), (0, 0, 0))
        self.assertEqual((stats.cleanup_attempts, stats.cleanups, stats.cleanup_failures), (2, 1, 1))
        self.assertTrue(pool.close())
        self.assertEqual(failing_file.close_calls, 2)

    def test_interrupted_file_close_skips_busy_retry_then_recovers(self):
        fileobj = TrackedFile()
        pool = prepared_scratch.PreparedScratchPool(1, b"seed", file_factory=lambda: fileobj)
        pool.replenish()
        with patch.object(fileobj, "close", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                pool.close()
        self.assertEqual(pool.stats().cleanup_pending, 1)
        record, = pool._outstanding
        # Model a retry already holding the lock. Fail instead of deadlocking on reentry.
        with record.cleanup_lock, patch.object(pool, "_cleanup_record", side_effect=AssertionError):
            self.assertFalse(pool.close())
        self.assertTrue(pool.close())
        self.assertEqual(fileobj.close_calls, 1)
        self.assertEqual(pool.stats().cleanup_pending, 0)

    def test_close_failure_remains_pending_and_close_retry_cleans_it(self):
        failing = TrackedFile(close_failures=1)
        good = TrackedFile()
        files = iter((failing, good))
        pool = prepared_scratch.PreparedScratchPool(2, b"seed", file_factory=lambda: next(files))
        self.assertEqual(pool.replenish(), 2)

        self.assertFalse(pool.close())

        self.assertEqual((failing.close_calls, good.close_calls), (1, 1))
        self.assertFalse(failing.closed)
        self.assertTrue(good.closed)
        stats = pool.stats()
        self.assertEqual((stats.available, stats.in_use, stats.cleanup_pending, stats.committed), (0, 1, 1, 1))
        self.assertEqual((stats.cleanup_attempts, stats.cleanup_failures, stats.cleanups), (2, 1, 1))

        self.assertTrue(pool.close())

        self.assertEqual((failing.close_calls, good.close_calls), (2, 1))
        self.assertTrue(failing.closed)
        stats = pool.stats()
        self.assertEqual((stats.in_use, stats.cleanup_pending, stats.committed), (0, 0, 0))
        self.assertEqual((stats.cleanup_attempts, stats.cleanup_failures, stats.cleanups), (3, 1, 2))

    def test_close_racing_preparation_closes_without_publishing(self):
        entered_contents = threading.Event()
        finish_contents = threading.Event()
        prepared_file = TrackedFile()
        errors = []
        made = []

        def contents():
            entered_contents.set()
            finish_contents.wait()
            return b"seed"

        pool = prepared_scratch.PreparedScratchPool(
            1, contents, file_factory=lambda: prepared_file
        )

        def replenish():
            try:
                made.append(pool.replenish())
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=replenish)
        worker.start()
        entered_contents.wait()

        self.assertFalse(pool.close())
        self.assertEqual(pool.stats().preparing, 1)

        finish_contents.set()
        worker.join()

        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(made, [0])
        self.assertTrue(prepared_file.closed)
        self.assertEqual(prepared_file.close_calls, 1)
        stats = pool.stats()
        self.assertEqual((stats.available, stats.preparing, stats.in_use, stats.committed), (0, 0, 0, 0))
        self.assertEqual((stats.prepared, stats.cleanup_attempts, stats.cleanups), (1, 1, 1))
        self.assertTrue(pool.close())
        self.assert_closed_error(pool.try_consume)


if __name__ == "__main__":
    unittest.main()
