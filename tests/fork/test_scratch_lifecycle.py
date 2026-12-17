# SPDX-License-Identifier: GPL-2.0-only
"""End-to-end in-memory lifecycle checks for prepared scratch discard."""

import io
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discard_batch
import prepared_scratch


CAPACITY = 32
FAILURE_INDEX = 12
TEMPLATE_SIZE = 96


def template_bytes():
    return bytes((0x35 + index * 11) % 256 for index in range(TEMPLATE_SIZE))


def payload_bytes(wave, index):
    seed = (wave * 40 + index) % 256
    return bytes((seed + offset * 3) % 256 for offset in range(TEMPLATE_SIZE))


def require(condition, message):
    if not condition:
        raise AssertionError(message)


class MemoryScratchFile(io.BytesIO):
    def __init__(self, allocation_index, fail_close_once=False):
        super().__init__()
        self.allocation_index = allocation_index
        self.close_calls = 0
        self.close_error = (
            OSError(f"injected close failure {allocation_index}") if fail_close_once else None
        )

    def close(self):
        self.close_calls += 1
        if self.close_error is not None and self.close_calls == 1:
            raise self.close_error
        super().close()


class ScratchFactory:
    def __init__(self):
        self.allocations = []

    def make_file(self, allocation_index):
        return MemoryScratchFile(
            allocation_index, fail_close_once=allocation_index == FAILURE_INDEX
        )

    def __call__(self):
        allocation_index = len(self.allocations)
        fileobj = self.make_file(allocation_index)
        self.allocations.append(fileobj)
        return fileobj


class AliasedBackingFactory(ScratchFactory):
    def make_file(self, allocation_index):
        if allocation_index == 7:
            return self.allocations[3]
        return super().make_file(allocation_index)


class PrematureReuseFactory(ScratchFactory):
    def __init__(self):
        super().__init__()
        self.reused_while_open = False

    def make_file(self, allocation_index):
        if allocation_index == CAPACITY:
            reused = self.allocations[FAILURE_INDEX]
            self.reused_while_open = not reused.closed
            return reused
        return super().make_file(allocation_index)


def close_factory_quietly(factory):
    seen = set()
    for fileobj in factory.allocations:
        if id(fileobj) in seen:
            continue
        seen.add(id(fileobj))
        fileobj.close_error = None
        if not fileobj.closed:
            fileobj.close()


def require_template_unchanged(template_backing, template_snapshot, label):
    require(
        bytes(template_backing) == template_snapshot,
        f"{label}: original template changed",
    )


def require_file_bytes(fileobj, expected, label):
    require(not fileobj.closed, f"{label} backing is closed")
    length = fileobj.seek(0, os.SEEK_END)
    require(
        length == len(expected),
        f"{label} length: expected {len(expected)}, got {length}",
    )
    fileobj.seek(0)
    actual = fileobj.read()
    require(
        len(actual) == len(expected),
        f"{label} read length: expected {len(expected)}, got {len(actual)}",
    )
    for offset, (want, got) in enumerate(zip(expected, actual)):
        require(
            got == want,
            f"{label} byte {offset}: expected 0x{want:02x}, got 0x{got:02x}",
        )


def consume_exact(pool, count, label):
    leases = []
    for index in range(count):
        lease = pool.try_consume()
        require(lease is not None, f"{label} slot {index}: try_consume missed")
        leases.append(lease)
    return leases


def verify_pristine(leases, wave, template):
    for index, lease in enumerate(leases):
        require_file_bytes(
            lease.file, template, f"wave {wave} slot {index} pristine"
        )


def write_payloads(leases, wave):
    for index, lease in enumerate(leases):
        payload = payload_bytes(wave, index)
        label = f"wave {wave} slot {index} write"
        require(not lease.file.closed, f"{label} backing is closed")
        lease.file.seek(0)
        written = lease.file.write(payload)
        require(
            written == len(payload),
            f"{label}: expected {len(payload)} bytes written, got {written}",
        )
        lease.file.flush()
        lease.file.truncate(len(payload))


def verify_payloads(leases, wave):
    for index, lease in enumerate(leases):
        require_file_bytes(
            lease.file,
            payload_bytes(wave, index),
            f"wave {wave} slot {index} payload",
        )


def require_stats(stats, label, **expected):
    actual = {name: getattr(stats, name) for name in expected}
    require(actual == expected, f"{label} stats: expected {expected}, got {actual}")


def verify_first_discard(results, factory):
    require(
        len(results) == CAPACITY,
        f"first discard result count: expected {CAPACITY}, got {len(results)}",
    )
    error_positions = [
        index for index, result in enumerate(results) if result.error is not None
    ]
    require(
        error_positions == [FAILURE_INDEX],
        f"first discard error order: expected [{FAILURE_INDEX}], got {error_positions}",
    )
    failing = factory.allocations[FAILURE_INDEX]
    error = results[FAILURE_INDEX].error
    require(
        isinstance(error, prepared_scratch.ScratchCleanupError),
        f"first discard error type: expected ScratchCleanupError, got {type(error).__name__}",
    )
    require(
        error.__cause__ is failing.close_error,
        "first discard error cause was not the injected close failure",
    )
    require(
        str(error) == f"scratch cleanup failed: injected close failure {FAILURE_INDEX}",
        f"first discard error text changed: {error}",
    )
    closed_positions = [
        index
        for index, fileobj in enumerate(factory.allocations[:CAPACITY])
        if fileobj.closed
    ]
    expected_closed = [index for index in range(CAPACITY) if index != FAILURE_INDEX]
    require(
        closed_positions == expected_closed,
        f"first discard closed order: expected {expected_closed}, got {closed_positions}",
    )
    close_calls = [fileobj.close_calls for fileobj in factory.allocations[:CAPACITY]]
    require(
        close_calls == [1] * CAPACITY,
        f"first discard close attempts: expected {[1] * CAPACITY}, got {close_calls}",
    )
    require(not failing.closed, "first discard failure was not held pending")


def verify_second_discard(results):
    require(
        len(results) == CAPACITY,
        f"second discard result count: expected {CAPACITY}, got {len(results)}",
    )
    error_positions = [
        index for index, result in enumerate(results) if result.error is not None
    ]
    require(
        error_positions == [],
        f"second discard error order: expected [], got {error_positions}",
    )


def exercise_lifecycle(workers, factory):
    template_snapshot = template_bytes()
    template_backing = bytearray(template_snapshot)
    pool = prepared_scratch.PreparedScratchPool(
        CAPACITY, lambda: template_backing, file_factory=factory
    )

    made = pool.replenish()
    require(made == CAPACITY, f"initial replenish: expected {CAPACITY}, got {made}")
    require_template_unchanged(template_backing, template_snapshot, "after initial replenish")

    first = consume_exact(pool, CAPACITY, "first wave")
    verify_pristine(first, 1, template_snapshot)
    require_template_unchanged(template_backing, template_snapshot, "after first pristine reads")
    write_payloads(first, 1)
    require_template_unchanged(template_backing, template_snapshot, "after first writes")
    verify_payloads(first, 1)

    first_results = discard_batch.discard_batch(first, workers)
    verify_first_discard(first_results, factory)
    require_template_unchanged(template_backing, template_snapshot, "after first discard")
    require_stats(
        pool.stats(),
        "after first discard",
        capacity=CAPACITY,
        available=0,
        in_use=1,
        cleanup_pending=1,
        preparing=0,
        committed=1,
        misses=0,
        queue_waits=0,
        queue_wait_total=0.0,
        queue_wait_max=0.0,
        prepared=CAPACITY,
        prep_failures=0,
        cleanup_attempts=CAPACITY,
        cleanups=CAPACITY - 1,
        cleanup_failures=1,
    )

    made = pool.replenish()
    require(
        made == CAPACITY - 1,
        f"pending refill: expected {CAPACITY - 1}, got {made}",
    )
    second = consume_exact(pool, CAPACITY - 1, "second wave refill")
    extra = pool.try_consume()
    require(extra is None, "32nd second-wave try_consume before retry did not miss")

    retried = pool.retry_failed_cleanups()
    require(retried == 1, f"retry cleanup count: expected 1, got {retried}")
    require(
        factory.allocations[FAILURE_INDEX].closed,
        "retry did not close the first-wave failure",
    )
    made = pool.replenish()
    require(made == 1, f"replacement refill: expected 1, got {made}")
    replacement = pool.try_consume()
    require(replacement is not None, "replacement try_consume missed")
    require(
        all(replacement.file is not lease.file for lease in first),
        "replacement backing was reused from the first wave",
    )
    second.append(replacement)
    require(
        len(second) == CAPACITY,
        f"second wave size: expected {CAPACITY}, got {len(second)}",
    )

    verify_pristine(second, 2, template_snapshot)
    require_template_unchanged(template_backing, template_snapshot, "after second pristine reads")
    write_payloads(second, 2)
    require_template_unchanged(template_backing, template_snapshot, "after second writes")
    verify_payloads(second, 2)

    second_results = discard_batch.discard_batch(second, workers)
    verify_second_discard(second_results)
    require_template_unchanged(template_backing, template_snapshot, "after second discard")

    require(
        len(factory.allocations) == CAPACITY * 2,
        f"allocation count: expected {CAPACITY * 2}, got {len(factory.allocations)}",
    )
    expected_close_calls = [
        2 if index == FAILURE_INDEX else 1 for index in range(CAPACITY * 2)
    ]
    close_calls = [fileobj.close_calls for fileobj in factory.allocations]
    require(
        close_calls == expected_close_calls,
        f"final close attempts: expected {expected_close_calls}, got {close_calls}",
    )
    open_positions = [
        index for index, fileobj in enumerate(factory.allocations) if not fileobj.closed
    ]
    require(
        open_positions == [],
        f"final open backing order: expected [], got {open_positions}",
    )
    require_stats(
        pool.stats(),
        "final",
        capacity=CAPACITY,
        available=0,
        in_use=0,
        cleanup_pending=0,
        preparing=0,
        committed=0,
        misses=1,
        queue_waits=0,
        queue_wait_total=0.0,
        queue_wait_max=0.0,
        prepared=CAPACITY * 2,
        prep_failures=0,
        cleanup_attempts=CAPACITY * 2 + 1,
        cleanups=CAPACITY * 2,
        cleanup_failures=1,
    )


class ScratchLifecycle(unittest.TestCase):
    def test_two_wave_lifecycle_for_serial_and_batched_worker_counts(self):
        for workers in (1, 4, 8):
            with self.subTest(workers=workers):
                factory = ScratchFactory()
                try:
                    exercise_lifecycle(workers, factory)
                finally:
                    close_factory_quietly(factory)

    def test_negative_control_aliased_backing_is_caught_by_payload_readback(self):
        factory = AliasedBackingFactory()
        try:
            with self.assertRaises(AssertionError) as cm:
                exercise_lifecycle(1, factory)
            self.assertEqual(
                str(cm.exception),
                "wave 1 slot 3 payload byte 0: expected 0x2b, got 0x2f",
            )
            self.assertIs(factory.allocations[7], factory.allocations[3])
        finally:
            close_factory_quietly(factory)

    def test_negative_control_premature_capacity_reuse_is_caught_as_closed(self):
        factory = PrematureReuseFactory()
        try:
            with self.assertRaises(AssertionError) as cm:
                exercise_lifecycle(1, factory)
            self.assertEqual(
                str(cm.exception), "wave 2 slot 0 pristine backing is closed"
            )
            self.assertIs(factory.allocations[CAPACITY], factory.allocations[FAILURE_INDEX])
            self.assertTrue(factory.reused_while_open)
        finally:
            close_factory_quietly(factory)


if __name__ == "__main__":
    unittest.main()
