# SPDX-License-Identifier: GPL-2.0-only
"""Deterministic tests for synchronous batched scratch discard."""

import io
import os
import sys
import threading
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discard_batch
import prepared_scratch


EVENT_TIMEOUT_S = 5.0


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


class CountingCloseFile(io.BytesIO):
    def __init__(self, close_order=None):
        super().__init__()
        self.close_calls = 0
        self.close_order = close_order
        self.close_threads = []

    def close(self):
        self.close_calls += 1
        self.close_threads.append(threading.get_ident())
        if self.close_order is not None:
            self.close_order.append(self)
        super().close()


class ThreadRecordingCloseFile(io.BytesIO):
    def __init__(self):
        super().__init__()
        self.close_threads = []

    def close(self):
        self.close_threads.append(threading.get_ident())
        super().close()


class AdvancingCloseFile(io.BytesIO):
    def __init__(self, name, clock, amount, close_order):
        super().__init__()
        self.name = name
        self.clock = clock
        self.amount = amount
        self.close_order = close_order

    def close(self):
        self.close_order.append(self.name)
        self.clock.advance(self.amount)
        super().close()


class FlakyCloseFile(io.BytesIO):
    def __init__(self):
        super().__init__()
        self.close_calls = 0
        self.close_error = OSError("injected close failure")

    def close(self):
        self.close_calls += 1
        if self.close_calls == 1:
            raise self.close_error
        super().close()


class HeldCloseFile(io.BytesIO):
    def __init__(self, peer=None):
        super().__init__()
        self.peer = peer
        self.peer_was_returned = None
        self.entered = threading.Event()
        self.release_close = threading.Event()
        self.close_returned = threading.Event()

    def close(self):
        if self.peer is not None:
            self.peer_was_returned = self.peer.close_returned.is_set()
        self.entered.set()
        if not self.release_close.wait(EVENT_TIMEOUT_S):
            raise TimeoutError("timed out waiting for test-controlled close release")
        super().close()
        self.close_returned.set()


class ControlledLease:
    def __init__(self, error=None, gate=None, name=None, finish_order=None):
        self.error = error
        self.gate = gate
        self.name = name
        self.finish_order = finish_order
        self.release_calls = []
        self.started = threading.Event()
        self.finished = threading.Event()

    def release(self):
        self.release_calls.append(threading.get_ident())
        self.started.set()
        try:
            if self.gate is not None and not self.gate.wait(EVENT_TIMEOUT_S):
                raise TimeoutError("timed out waiting for test-controlled release")
            if self.error is not None:
                raise self.error
        finally:
            if self.finish_order is not None:
                self.finish_order.append(self.name)
            self.finished.set()


class BeforeEnqueueThreadPoolExecutor(discard_batch.concurrent.futures.ThreadPoolExecutor):
    error = RuntimeError("injected submit failure before enqueue")

    def submit(self, fn, /, *args, **kwargs):
        raise self.error


class AfterEnqueueWithoutStartExecutor(discard_batch.concurrent.futures.ThreadPoolExecutor):
    error = RuntimeError("injected worker startup failure after enqueue")

    def _adjust_thread_count(self):
        raise self.error


class AfterEnqueueStartedExecutor(discard_batch.concurrent.futures.ThreadPoolExecutor):
    error = RuntimeError("injected worker accounting failure after enqueue")

    def _adjust_thread_count(self):
        super()._adjust_thread_count()
        raise self.error


class AfterEnqueueSecondSubmitExecutor(discard_batch.concurrent.futures.ThreadPoolExecutor):
    error = RuntimeError("injected second submit failure after enqueue")
    adjust_failed = threading.Event()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.submit_calls = 0
        self.fail_next_adjust = False

    def submit(self, fn, /, *args, **kwargs):
        self.submit_calls += 1
        if self.submit_calls == 2:
            self.fail_next_adjust = True
        return super().submit(fn, *args, **kwargs)

    def _adjust_thread_count(self):
        if self.fail_next_adjust:
            self.fail_next_adjust = False
            self.adjust_failed.set()
            raise self.error
        super()._adjust_thread_count()


def pool_for(files, clock=None):
    file_iter = iter(files)
    pool = prepared_scratch.PreparedScratchPool(
        len(files), b"seed", clock=clock, file_factory=lambda: next(file_iter)
    )
    replenished = pool.replenish()
    if replenished != len(files):
        raise AssertionError(f"replenished {replenished} of {len(files)} scratches")
    return pool


def consume_ready(pool, count):
    leases = []
    for _ in range(count):
        lease = pool.try_consume()
        if lease is None:
            raise AssertionError("prepared scratch unavailable")
        leases.append(lease)
    return leases


def counting_leases(count):
    close_order = []
    files = [CountingCloseFile(close_order) for _ in range(count)]
    pool = pool_for(files)
    return pool, consume_ready(pool, count), files, close_order


def run_batch_with_timeout(testcase, leases, workers, **kwargs):
    results = []
    errors = []
    caller_threads = []

    def run_batch():
        caller_threads.append(threading.get_ident())
        try:
            results.extend(discard_batch.discard_batch(leases, workers, **kwargs))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run_batch, daemon=True)
    worker.start()
    worker.join(EVENT_TIMEOUT_S)
    testcase.assertFalse(worker.is_alive(), "discard batch did not finish")
    testcase.assertEqual(len(caller_threads), 1)
    return results, errors, caller_threads[0]


def failed_batch(testcase, leases, workers, **kwargs):
    results, errors, caller_thread = run_batch_with_timeout(
        testcase, leases, workers, **kwargs
    )
    testcase.assertEqual(results, [])
    testcase.assertEqual(len(errors), 1)
    return errors[0], caller_thread


class DiscardBatch(unittest.TestCase):
    def test_held_closes_progress_independently_within_worker_bound(self):
        first = HeldCloseFile()
        second = HeldCloseFile()
        third = HeldCloseFile(peer=second)
        files = [first, second, third]
        pool = pool_for(files)
        leases = consume_ready(pool, len(files))
        results = []
        errors = []

        def run_batch():
            try:
                results.extend(discard_batch.discard_batch(leases, 2))
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=run_batch, daemon=True)
        worker.start()
        try:
            self.assertTrue(first.entered.wait(EVENT_TIMEOUT_S), "first close did not start")
            self.assertTrue(second.entered.wait(EVENT_TIMEOUT_S), "second close did not start")
            second.release_close.set()
            self.assertTrue(third.entered.wait(EVENT_TIMEOUT_S), "third close did not start")
            self.assertFalse(first.close_returned.is_set())
            self.assertTrue(second.close_returned.is_set())
            self.assertTrue(third.peer_was_returned)
        finally:
            for fileobj in files:
                fileobj.release_close.set()
            worker.join(EVENT_TIMEOUT_S)

        self.assertFalse(worker.is_alive(), "discard worker did not finish")
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 3)
        self.assertEqual([result.error for result in results], [None, None, None])
        self.assertEqual((pool.stats().committed, pool.stats().cleanup_pending), (0, 0))

    def test_failed_close_is_returned_retained_for_retry_and_sibling_is_preserved(self):
        failing = FlakyCloseFile()
        sibling = CountingCloseFile()
        pool = pool_for([failing, sibling])
        leases = consume_ready(pool, 2)

        results = discard_batch.discard_batch(leases, 1)

        self.assertEqual(len(results), 2)
        self.assertIsInstance(results[0].error, prepared_scratch.ScratchCleanupError)
        self.assertIs(results[0].error.__cause__, failing.close_error)
        self.assertIsNone(results[1].error)
        self.assertEqual((failing.close_calls, sibling.close_calls), (1, 1))
        self.assertFalse(failing.closed)
        self.assertTrue(sibling.closed)
        stats = pool.stats()
        self.assertEqual((stats.committed, stats.cleanup_pending), (1, 1))
        self.assertEqual((stats.cleanup_attempts, stats.cleanup_failures, stats.cleanups), (2, 1, 1))

        self.assertEqual(pool.retry_failed_cleanups(), 1)
        self.assertTrue(failing.closed)
        stats = pool.stats()
        self.assertEqual((stats.committed, stats.cleanup_pending), (0, 0))

    def test_fake_clock_accounts_for_serial_queue_service_and_elapsed_time(self):
        clock = ManualClock()
        close_order = []
        files = [
            AdvancingCloseFile("first", clock, 2.0, close_order),
            AdvancingCloseFile("second", clock, 3.0, close_order),
            AdvancingCloseFile("third", clock, 1.0, close_order),
        ]
        pool = pool_for(files, clock=clock)
        leases = consume_ready(pool, len(files))
        clock.advance(4.0)

        results = discard_batch.discard_batch(leases, 1, clock=clock)

        self.assertEqual(close_order, ["first", "second", "third"])
        self.assertEqual(
            [(result.queue_s, result.service_s, result.elapsed_s) for result in results],
            [(0.0, 2.0, 2.0), (2.0, 3.0, 5.0), (5.0, 1.0, 6.0)],
        )
        self.assertEqual([result.error for result in results], [None, None, None])
        self.assertEqual(pool.stats().committed, 0)

    def test_workers_one_releases_on_caller_thread_without_executor(self):
        fileobj = ThreadRecordingCloseFile()
        pool = pool_for([fileobj])
        lease = consume_ready(pool, 1)[0]
        caller_thread = threading.get_ident()

        with unittest.mock.patch.object(
            discard_batch.concurrent.futures,
            "ThreadPoolExecutor",
            side_effect=AssertionError("workers=1 constructed an executor"),
        ) as executor:
            results = discard_batch.discard_batch([lease], 1)

        self.assertEqual(executor.call_count, 0)
        self.assertEqual(fileobj.close_threads, [caller_thread])
        self.assertEqual(len(results), 1)
        self.assertIsNone(results[0].error)
        self.assertTrue(fileobj.closed)

    def test_constructor_failure_releases_once_each_in_input_order_before_raising(self):
        pool, leases, files, close_order = counting_leases(4)
        constructor_error = RuntimeError("injected constructor failure")

        with unittest.mock.patch.object(
            discard_batch.concurrent.futures,
            "ThreadPoolExecutor",
            side_effect=constructor_error,
        ):
            error, caller_thread = failed_batch(self, leases, 3)

        self.assertEqual(len(error.results), len(leases))
        self.assertIs(error.__cause__, constructor_error)
        self.assertEqual(close_order, files)
        self.assertEqual([fileobj.close_calls for fileobj in files], [1, 1, 1, 1])
        for fileobj in files:
            self.assertEqual(fileobj.close_threads, [caller_thread])
        self.assertEqual((pool.stats().committed, pool.stats().cleanup_pending), (0, 0))

    def test_constructor_fallback_release_failure_does_not_stop_sibling_or_mask_startup(self):
        failing = FlakyCloseFile()
        sibling = CountingCloseFile()
        pool = pool_for([failing, sibling])
        leases = consume_ready(pool, 2)
        constructor_error = RuntimeError("injected constructor failure")

        with unittest.mock.patch.object(
            discard_batch.concurrent.futures,
            "ThreadPoolExecutor",
            side_effect=constructor_error,
        ):
            error, _ = failed_batch(self, leases, 3)

        self.assertEqual(len(error.results), len(leases))
        self.assertIs(error.__cause__, constructor_error)
        self.assertIsInstance(error, discard_batch.DiscardBatchError)
        self.assertIsInstance(error.results[0].error, prepared_scratch.ScratchCleanupError)
        self.assertIsNone(error.results[1].error)
        self.assertEqual((failing.close_calls, sibling.close_calls), (1, 1))
        self.assertFalse(failing.closed)
        self.assertTrue(sibling.closed)
        stats = pool.stats()
        self.assertEqual((stats.committed, stats.cleanup_pending), (1, 1))
        self.assertEqual(pool.retry_failed_cleanups(), 1)
        self.assertEqual((pool.stats().committed, pool.stats().cleanup_pending), (0, 0))

    def test_submit_failure_before_enqueue_releases_once_each_before_raising(self):
        pool, leases, files, close_order = counting_leases(4)

        with unittest.mock.patch.object(
            discard_batch.concurrent.futures,
            "ThreadPoolExecutor",
            BeforeEnqueueThreadPoolExecutor,
        ):
            error, caller_thread = failed_batch(self, leases, 3)

        self.assertEqual(len(error.results), len(leases))
        self.assertIs(error.__cause__, BeforeEnqueueThreadPoolExecutor.error)
        self.assertEqual(close_order, files)
        self.assertEqual([fileobj.close_calls for fileobj in files], [1, 1, 1, 1])
        for fileobj in files:
            self.assertEqual(fileobj.close_threads, [caller_thread])
        self.assertEqual((pool.stats().committed, pool.stats().cleanup_pending), (0, 0))

    def test_submit_failure_after_enqueue_without_start_releases_without_hanging(self):
        pool, leases, files, close_order = counting_leases(4)

        with unittest.mock.patch.object(
            discard_batch.concurrent.futures,
            "ThreadPoolExecutor",
            AfterEnqueueWithoutStartExecutor,
        ):
            error, caller_thread = failed_batch(self, leases, 3)

        self.assertEqual(len(error.results), len(leases))
        self.assertIs(error.__cause__, AfterEnqueueWithoutStartExecutor.error)
        self.assertEqual(close_order, files)
        self.assertEqual([fileobj.close_calls for fileobj in files], [1, 1, 1, 1])
        for fileobj in files:
            self.assertEqual(fileobj.close_threads, [caller_thread])
        self.assertEqual((pool.stats().committed, pool.stats().cleanup_pending), (0, 0))

    def test_submit_failure_after_enqueue_with_started_worker_releases_exactly_once(self):
        pool, leases, files, close_order = counting_leases(4)

        with unittest.mock.patch.object(
            discard_batch.concurrent.futures,
            "ThreadPoolExecutor",
            AfterEnqueueStartedExecutor,
        ):
            error, caller_thread = failed_batch(self, leases, 3)

        self.assertEqual(len(error.results), len(leases))
        self.assertIs(error.__cause__, AfterEnqueueStartedExecutor.error)
        self.assertEqual(close_order, files)
        self.assertEqual([fileobj.close_calls for fileobj in files], [1, 1, 1, 1])
        release_threads = {fileobj.close_threads[0] for fileobj in files}
        self.assertEqual(len(release_threads), 1)
        self.assertNotEqual(release_threads, {caller_thread})
        self.assertEqual((pool.stats().committed, pool.stats().cleanup_pending), (0, 0))

    def test_started_but_unregistered_worker_is_awaited_before_startup_error(self):
        slow_gate = threading.Event()
        finish_order = []
        slow = ControlledLease(gate=slow_gate, name="slow", finish_order=finish_order)
        quick = ControlledLease(name="quick", finish_order=finish_order)
        startup_error = RuntimeError("injected start failure after thread start")
        real_start = threading.Thread.start
        started_workers = []
        results = []
        errors = []
        caller_threads = []

        def start_then_raise(thread):
            real_start(thread)
            started_workers.append(thread)
            if not slow.started.wait(EVENT_TIMEOUT_S):
                raise TimeoutError("started worker did not claim the slow release")
            raise startup_error

        def run_batch():
            caller_threads.append(threading.get_ident())
            with unittest.mock.patch.object(threading.Thread, "start", start_then_raise):
                try:
                    results.extend(discard_batch.discard_batch([slow, quick], 2))
                except BaseException as exc:
                    finish_order.append("batch-error")
                    errors.append(exc)

        worker = threading.Thread(target=run_batch, daemon=True)
        worker.start()
        try:
            self.assertTrue(slow.started.wait(EVENT_TIMEOUT_S), "slow release did not start")
            self.assertTrue(quick.finished.wait(EVENT_TIMEOUT_S), "fallback release did not finish")
        finally:
            slow_gate.set()
            worker.join(EVENT_TIMEOUT_S)

        self.assertFalse(worker.is_alive(), "discard batch did not finish")
        self.assertEqual(len(started_workers), 1)
        self.assertFalse(started_workers[0].is_alive())
        self.assertEqual(results, [])
        self.assertEqual(len(errors), 1)
        self.assertEqual(len(errors[0].results), 2)
        self.assertIs(errors[0].__cause__, startup_error)
        self.assertEqual(len(caller_threads), 1)
        self.assertEqual(slow.release_calls, [started_workers[0].ident])
        self.assertEqual(quick.release_calls, [caller_threads[0]])
        self.assertEqual(finish_order, ["quick", "slow", "batch-error"])

    def test_second_submit_after_enqueue_joins_started_worker_before_raising(self):
        AfterEnqueueSecondSubmitExecutor.adjust_failed.clear()
        slow_gate = threading.Event()
        slow = ControlledLease(gate=slow_gate)
        siblings = [ControlledLease(), ControlledLease(), ControlledLease()]
        leases = [slow, *siblings]
        results = []
        errors = []
        caller_threads = []

        def run_batch():
            caller_threads.append(threading.get_ident())
            try:
                results.extend(discard_batch.discard_batch(leases, 3))
            except BaseException as exc:
                errors.append(exc)

        with unittest.mock.patch.object(
            discard_batch.concurrent.futures,
            "ThreadPoolExecutor",
            AfterEnqueueSecondSubmitExecutor,
        ):
            worker = threading.Thread(target=run_batch, daemon=True)
            worker.start()
            try:
                self.assertTrue(slow.started.wait(EVENT_TIMEOUT_S), "slow release did not start")
                self.assertTrue(
                    AfterEnqueueSecondSubmitExecutor.adjust_failed.wait(EVENT_TIMEOUT_S),
                    "second submit fault did not happen",
                )
                self.assertTrue(worker.is_alive(), "discard finished before the held release")
            finally:
                slow_gate.set()
                worker.join(EVENT_TIMEOUT_S)

        self.assertFalse(worker.is_alive(), "discard batch did not finish")
        self.assertEqual(results, [])
        self.assertEqual(len(errors), 1)
        self.assertEqual(len(errors[0].results), len(leases))
        self.assertIs(errors[0].__cause__, AfterEnqueueSecondSubmitExecutor.error)
        self.assertEqual(len(caller_threads), 1)
        self.assertEqual(
            [len(lease.release_calls) for lease in leases],
            [1, 1, 1, 1],
        )
        release_threads = {
            thread for lease in leases for thread in lease.release_calls
        }
        self.assertTrue(
            any(thread != caller_threads[0] for thread in release_threads),
            "started worker did not run on a real thread",
        )

    def test_parallel_results_keep_input_order_and_exact_errors_on_real_threads(self):
        slow_gate = threading.Event()
        release_error = OSError("injected release failure")
        slow = ControlledLease(gate=slow_gate)
        failing = ControlledLease(error=release_error)
        quick = ControlledLease()
        leases = [slow, failing, quick]
        results = []
        errors = []
        caller_threads = []

        def run_batch():
            caller_threads.append(threading.get_ident())
            try:
                results.extend(discard_batch.discard_batch(leases, 3))
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=run_batch, daemon=True)
        worker.start()
        try:
            self.assertTrue(slow.started.wait(EVENT_TIMEOUT_S), "slow release did not start")
            self.assertTrue(failing.started.wait(EVENT_TIMEOUT_S), "failing release did not start")
            self.assertTrue(quick.started.wait(EVENT_TIMEOUT_S), "quick release did not start")
            self.assertTrue(failing.finished.wait(EVENT_TIMEOUT_S), "failing release did not finish")
            self.assertTrue(quick.finished.wait(EVENT_TIMEOUT_S), "quick release did not finish")
        finally:
            slow_gate.set()
            worker.join(EVENT_TIMEOUT_S)

        self.assertFalse(worker.is_alive(), "discard batch did not finish")
        self.assertEqual(errors, [])
        self.assertEqual(len(caller_threads), 1)
        self.assertEqual(len(results), 3)
        self.assertIsNone(results[0].error)
        self.assertIs(results[1].error, release_error)
        self.assertIsNone(results[2].error)
        self.assertEqual(
            [len(lease.release_calls) for lease in leases],
            [1, 1, 1],
        )
        release_threads = {
            thread for lease in leases for thread in lease.release_calls
        }
        self.assertTrue(
            any(thread != caller_threads[0] for thread in release_threads),
            "parallel discard did not use a real worker thread",
        )

    def test_parallel_fake_clock_queue_service_and_elapsed_remain_truthful(self):
        clock = ManualClock()
        close_order = []
        files = [
            AdvancingCloseFile("first", clock, 2.0, close_order),
            AdvancingCloseFile("second", clock, 3.0, close_order),
            AdvancingCloseFile("third", clock, 1.0, close_order),
        ]
        pool = pool_for(files, clock=clock)
        leases = consume_ready(pool, len(files))
        clock.advance(4.0)

        results = discard_batch.discard_batch(leases, 3, clock=clock)

        self.assertEqual(len(results), 3)
        self.assertEqual([result.error for result in results], [None, None, None])
        for result in results:
            self.assertGreaterEqual(result.queue_s, 0.0)
            self.assertGreater(result.service_s, 0.0)
            self.assertEqual(result.queue_s + result.service_s, result.elapsed_s)
            self.assertGreaterEqual(result.elapsed_s, result.service_s)
        self.assertEqual(pool.stats().committed, 0)

    def test_invalid_workers_and_duplicate_leases_are_rejected_before_effects(self):
        fileobj = CountingCloseFile()
        pool = pool_for([fileobj])
        lease = consume_ready(pool, 1)[0]

        for workers in (0, -1, True, 1.5, "1"):
            with self.assertRaises(ValueError):
                discard_batch.discard_batch([lease], workers)
        with self.assertRaises(ValueError):
            discard_batch.discard_batch([lease, lease], 1)

        self.assertEqual(fileobj.close_calls, 0)
        self.assertEqual((pool.stats().in_use, pool.stats().committed), (1, 1))
        lease.release()
        self.assertEqual(fileobj.close_calls, 1)


if __name__ == "__main__":
    unittest.main()
