# SPDX-License-Identifier: GPL-2.0-only
"""Behavioral and bounded performance tests for scratch seed clones."""

import contextlib
import errno
import os
import sys
import tempfile
import time
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discard_batch
import prepared_scratch
import scratch_clone


FICLONE_IOCTL = 0x40049409
MIB = 1024 * 1024


def payload_bytes(size, start=0):
    block = bytes((start + index) % 256 for index in range(256))
    return (block * (size // len(block) + 1))[:size]


@contextlib.contextmanager
def read_only_seed(payload, offset=0):
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "seed")
        with open(path, "wb") as seed_file:
            seed_file.write(payload)
        os.chmod(path, 0o400)
        seed_fd = os.open(path, os.O_RDONLY)
        try:
            os.lseek(seed_fd, offset, os.SEEK_SET)
            yield seed_fd
        finally:
            os.close(seed_fd)


def open_fd_count():
    return len(os.listdir("/proc/self/fd"))


class TrackedTemporaryFile:
    def __init__(self, backing):
        self._backing = backing
        self.close_calls = 0
        self.truncate_calls = 0

    def __getattr__(self, name):
        return getattr(self._backing, name)

    def close(self):
        self.close_calls += 1
        self._backing.close()

    def truncate(self, *args):
        self.truncate_calls += 1
        return self._backing.truncate(*args)


@contextlib.contextmanager
def tracked_temporary_files():
    real_temporary_file = tempfile.TemporaryFile
    made = []

    def make_tracked(*args, **kwargs):
        fileobj = TrackedTemporaryFile(real_temporary_file(*args, **kwargs))
        made.append(fileobj)
        return fileobj

    with unittest.mock.patch.object(
        scratch_clone.tempfile, "TemporaryFile", side_effect=make_tracked
    ):
        yield made


def consume_ready(testcase, pool, count, label):
    leases = []
    for index in range(count):
        lease = pool.try_consume()
        testcase.assertIsNotNone(lease, f"{label} slot {index}: try_consume missed")
        leases.append(lease)
    return leases


def drain_pool(pool):
    while True:
        lease = pool.try_consume()
        if lease is None:
            return
        lease.release()


def unsupported_clone_error(error_number=errno.EOPNOTSUPP):
    return OSError(error_number, os.strerror(error_number))


def require_file_bytes(testcase, fileobj, expected, label):
    testcase.assertFalse(fileobj.closed, f"{label}: file is closed")
    fileobj.seek(0)
    actual = fileobj.read()
    testcase.assertTrue(
        actual == expected,
        f"{label}: expected {len(expected)} seed bytes, got {len(actual)} or different contents",
    )


class ScratchCloneFactoryTest(unittest.TestCase):
    def test_rejects_a_nonregular_seed_fd(self):
        with tempfile.TemporaryDirectory() as directory:
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaises(ValueError):
                    scratch_clone.ScratchCloneFactory(directory_fd)
            finally:
                os.close(directory_fd)

    def test_real_clone_matches_seed_and_preserves_seed_offset(self):
        payload = payload_bytes(257 * 1024 + 13, start=19)
        with read_only_seed(payload, offset=31) as seed_fd:
            factory = scratch_clone.ScratchCloneFactory(seed_fd)
            clone = factory()
            try:
                self.assertIn(
                    factory.last_method,
                    (factory.METHOD_FICLONE, factory.METHOD_STREAM),
                )
                self.assertEqual(clone.tell(), 0)
                require_file_bytes(self, clone, payload, "real clone")
                self.assertEqual(os.lseek(seed_fd, 0, os.SEEK_CUR), 31)
            finally:
                clone.close()
            self.assertEqual(os.lseek(seed_fd, 0, os.SEEK_CUR), 31)

    def test_stream_fallback_is_exact_and_preserves_seed_offset(self):
        payload = payload_bytes(100003, start=77)
        with read_only_seed(payload, offset=len(payload) - 3) as seed_fd:
            factory = scratch_clone.ScratchCloneFactory(seed_fd)
            with tracked_temporary_files() as made:
                with unittest.mock.patch.object(
                    scratch_clone.fcntl,
                    "ioctl",
                    side_effect=unsupported_clone_error(),
                ) as ioctl:
                    clone = factory()
            try:
                self.assertEqual(ioctl.call_count, 1)
                self.assertEqual(len(made), 1)
                self.assertEqual(made[0].truncate_calls, 0)
                self.assertEqual(factory.last_method, factory.METHOD_STREAM)
                require_file_bytes(self, clone, payload, "stream fallback clone")
                self.assertEqual(os.lseek(seed_fd, 0, os.SEEK_CUR), len(payload) - 3)
            finally:
                clone.close()

    def test_closed_or_reused_seed_fails_before_making_destination(self):
        payload = payload_bytes(4097, start=21)
        with read_only_seed(payload) as base_fd:
            for reuse in (False, True):
                with self.subTest(reuse=reuse):
                    seed_fd = os.dup(base_fd)
                    seed_open = True
                    try:
                        factory = scratch_clone.ScratchCloneFactory(seed_fd)
                        if reuse:
                            with tempfile.TemporaryFile(mode="w+b") as replacement:
                                replacement.write(payload_bytes(len(payload), start=99))
                                replacement.flush()
                                os.dup2(replacement.fileno(), seed_fd)
                            before = open_fd_count()
                            with tracked_temporary_files() as made:
                                with self.assertRaises(scratch_clone.ScratchCloneError):
                                    factory()
                        else:
                            os.close(seed_fd)
                            seed_open = False
                            before = open_fd_count()
                            with tracked_temporary_files() as made:
                                with self.assertRaises(scratch_clone.ScratchCloneError):
                                    factory()
                        self.assertEqual(len(made), 0)
                        self.assertEqual(open_fd_count(), before)
                        self.assertIsNone(factory.last_method)
                    finally:
                        if seed_open:
                            os.close(seed_fd)

    def test_recycled_seed_number_during_ioctl_keeps_exact_copy(self):
        payload = payload_bytes(8192, start=51)
        replacement_payload = payload_bytes(8192, start=201)
        with read_only_seed(payload) as base_fd:
            seed_fd = os.dup(base_fd)
            try:
                factory = scratch_clone.ScratchCloneFactory(seed_fd)
                with tempfile.TemporaryFile(mode="w+b") as replacement:
                    replacement.write(replacement_payload)
                    replacement.flush()
                    source_fds = []

                    def swapping_ioctl(destination_fd, request, source_fd):
                        source_fds.append(source_fd)
                        os.dup2(replacement.fileno(), seed_fd)
                        raise unsupported_clone_error()

                    with unittest.mock.patch.object(
                        scratch_clone.fcntl, "ioctl", side_effect=swapping_ioctl
                    ):
                        clone = factory()
                    try:
                        self.assertEqual(len(source_fds), 1)
                        self.assertNotEqual(source_fds[0], seed_fd)
                        self.assertEqual(factory.last_method, factory.METHOD_STREAM)
                        require_file_bytes(self, clone, payload, "clone after ioctl seed swap")
                    finally:
                        clone.close()
            finally:
                os.close(seed_fd)

    def test_recycled_seed_number_during_stream_keeps_exact_copy(self):
        payload = payload_bytes(MIB + 37, start=43)
        replacement_payload = payload_bytes(MIB + 37, start=211)
        with read_only_seed(payload) as base_fd:
            seed_fd = os.dup(base_fd)
            try:
                factory = scratch_clone.ScratchCloneFactory(seed_fd)
                with tempfile.TemporaryFile(mode="w+b") as replacement:
                    replacement.write(replacement_payload)
                    replacement.flush()
                    real_pread = os.pread
                    pread_fds = []
                    swapped = []

                    def swapping_pread(fd, length, offset):
                        pread_fds.append(fd)
                        chunk = real_pread(fd, length, offset)
                        if not swapped:
                            os.dup2(replacement.fileno(), seed_fd)
                            swapped.append(True)
                        return chunk

                    with unittest.mock.patch.object(
                        scratch_clone.fcntl,
                        "ioctl",
                        side_effect=unsupported_clone_error(),
                    ):
                        with unittest.mock.patch.object(
                            scratch_clone.os, "pread", side_effect=swapping_pread
                        ):
                            clone = factory()
                    try:
                        self.assertEqual(swapped, [True])
                        self.assertGreater(len(pread_fds), 1)
                        self.assertTrue(all(fd != seed_fd for fd in pread_fds))
                        self.assertEqual(factory.last_method, factory.METHOD_STREAM)
                        require_file_bytes(self, clone, payload, "clone after stream seed swap")
                    finally:
                        clone.close()
            finally:
                os.close(seed_fd)

    def test_partial_clone_result_is_discarded_before_stream_fallback(self):
        payload = payload_bytes(4097, start=71)
        with read_only_seed(payload) as seed_fd:
            factory = scratch_clone.ScratchCloneFactory(seed_fd)

            def partial_unsupported_ioctl(destination_fd, request, source_fd):
                os.write(destination_fd, b"partial")
                raise unsupported_clone_error()

            with tracked_temporary_files() as made:
                with unittest.mock.patch.object(
                    scratch_clone.fcntl, "ioctl", side_effect=partial_unsupported_ioctl
                ):
                    clone = factory()
            try:
                self.assertEqual(len(made), 2)
                self.assertEqual(made[0].close_calls, 1)
                self.assertTrue(all(fileobj.truncate_calls == 0 for fileobj in made))
                require_file_bytes(self, clone, payload, "fallback after partial clone")
            finally:
                clone.close()

    def test_seed_size_growth_during_stream_copy_is_rejected(self):
        payload = payload_bytes(4097, start=91)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "seed")
            with open(path, "wb") as seed_file:
                seed_file.write(payload)
            seed_fd = os.open(path, os.O_RDONLY)
            writer_fd = os.open(path, os.O_WRONLY)
            try:
                factory = scratch_clone.ScratchCloneFactory(seed_fd)
                before = open_fd_count()
                real_pread = os.pread
                grown = []

                def growing_pread(fd, length, offset):
                    chunk = real_pread(fd, length, offset)
                    if not grown:
                        os.ftruncate(writer_fd, len(payload) + 1)
                        grown.append(True)
                    return chunk

                with tracked_temporary_files() as made:
                    with unittest.mock.patch.object(
                        scratch_clone.fcntl,
                        "ioctl",
                        side_effect=unsupported_clone_error(),
                    ):
                        with unittest.mock.patch.object(
                            scratch_clone.os, "pread", side_effect=growing_pread
                        ):
                            with self.assertRaises(scratch_clone.ScratchCloneError) as raised:
                                factory()
                self.assertEqual(grown, [True])
                self.assertIn("seed size changed", str(raised.exception))
                self.assertEqual(len(made), 1)
                self.assertEqual(made[0].close_calls, 1)
                self.assertEqual(open_fd_count(), before)
                self.assertIsNone(factory.last_method)
            finally:
                os.close(writer_fd)
                os.close(seed_fd)

    def test_ficlone_success_path_skips_streaming(self):
        payload = payload_bytes(65537, start=141)
        with read_only_seed(payload, offset=9) as seed_fd:
            factory = scratch_clone.ScratchCloneFactory(seed_fd)

            def fake_ioctl(destination_fd, request, source_fd):
                if request != FICLONE_IOCTL:
                    raise OSError(errno.ENOTTY, "wrong clone ioctl")
                source_stat = os.fstat(source_fd)
                seed_stat = os.fstat(seed_fd)
                same_file = (source_stat.st_dev, source_stat.st_ino) == (
                    seed_stat.st_dev,
                    seed_stat.st_ino,
                )
                if source_fd == seed_fd or not same_file:
                    raise OSError(errno.EBADF, "wrong source fd")
                written = 0
                remaining = memoryview(payload)
                while written < len(payload):
                    count = os.pwrite(destination_fd, remaining[written:], written)
                    if count <= 0:
                        raise OSError(errno.EIO, "test clone write made no progress")
                    written += count
                return 0

            with unittest.mock.patch.object(
                scratch_clone.os,
                "pread",
                side_effect=AssertionError("streaming fallback was used"),
            ) as pread:
                with unittest.mock.patch.object(
                    scratch_clone.fcntl, "ioctl", side_effect=fake_ioctl
                ) as ioctl:
                    clone = factory()
            try:
                self.assertEqual(ioctl.call_count, 1)
                self.assertEqual(pread.call_count, 0)
                self.assertEqual(factory.last_method, factory.METHOD_FICLONE)
                require_file_bytes(self, clone, payload, "ficlone clone")
                self.assertEqual(os.lseek(seed_fd, 0, os.SEEK_CUR), 9)
            finally:
                clone.close()

    def test_sibling_writes_are_isolated_from_each_other_and_seed(self):
        payload = payload_bytes(MIB, start=3)
        replacement = payload_bytes(MIB, start=201)
        with read_only_seed(payload) as seed_fd:
            factory = scratch_clone.ScratchCloneFactory(seed_fd)
            first = factory()
            second = factory()
            try:
                first.seek(0)
                written = first.write(replacement)
                self.assertEqual(written, len(replacement))
                first.flush()

                require_file_bytes(self, first, replacement, "written sibling")
                require_file_bytes(self, second, payload, "unwritten sibling")
                seed_contents = os.pread(seed_fd, len(payload), 0)
                self.assertTrue(
                    seed_contents == payload,
                    "seed bytes changed after a sibling write",
                )
            finally:
                first.close()
                second.close()

    def test_short_stream_reads_and_writes_are_completed_exactly(self):
        payload = payload_bytes(100003, start=31)
        with read_only_seed(payload, offset=5) as seed_fd:
            factory = scratch_clone.ScratchCloneFactory(seed_fd)
            real_pread = os.pread
            real_write = os.write
            pread_calls = []
            write_calls = []

            def short_pread(fd, length, offset):
                pread_calls.append((length, offset))
                return real_pread(fd, min(length, 17), offset)

            def short_write(fd, data):
                write_calls.append(len(data))
                amount = min(len(data), 11)
                return real_write(fd, data[:amount])

            with unittest.mock.patch.object(
                scratch_clone.fcntl,
                "ioctl",
                side_effect=unsupported_clone_error(),
            ):
                with unittest.mock.patch.object(scratch_clone.os, "pread", side_effect=short_pread):
                    with unittest.mock.patch.object(scratch_clone.os, "write", side_effect=short_write):
                        clone = factory()
            try:
                self.assertEqual(factory.last_method, factory.METHOD_STREAM)
                require_file_bytes(self, clone, payload, "short-io stream clone")
                self.assertGreater(len(pread_calls), len(payload) // (17 * 2))
                self.assertGreater(len(write_calls), len(payload) // (11 * 2))
                self.assertEqual(os.lseek(seed_fd, 0, os.SEEK_CUR), 5)
            finally:
                clone.close()

    def test_zero_length_stream_write_fails_and_closes_the_output(self):
        payload = payload_bytes(4097, start=81)
        with read_only_seed(payload) as seed_fd:
            before_factory = open_fd_count()
            factory = scratch_clone.ScratchCloneFactory(seed_fd)
            before = open_fd_count()
            with tracked_temporary_files() as made:
                with unittest.mock.patch.object(
                    scratch_clone.fcntl,
                    "ioctl",
                    side_effect=unsupported_clone_error(),
                ):
                    with unittest.mock.patch.object(scratch_clone.os, "write", return_value=0):
                        with self.assertRaises(scratch_clone.ScratchCloneError) as raised:
                            factory()
            self.assertEqual(len(made), 1)
            self.assertEqual(made[0].close_calls, 1)
            self.assertEqual(open_fd_count(), before)
            self.assertEqual(open_fd_count(), before_factory)
            self.assertIn("short scratch write", str(raised.exception))
            self.assertIsNone(factory.last_method)

    def test_stream_read_and_write_errors_close_the_output(self):
        payload = payload_bytes(4097, start=91)
        cases = (
            ("read", "pread", errno.EIO),
            ("write", "write", errno.ENOSPC),
        )
        for action, patched_name, error_number in cases:
            with self.subTest(action=action):
                with read_only_seed(payload) as seed_fd:
                    before_factory = open_fd_count()
                    factory = scratch_clone.ScratchCloneFactory(seed_fd)
                    before = open_fd_count()
                    failure = OSError(error_number, os.strerror(error_number))
                    with tracked_temporary_files() as made:
                        with unittest.mock.patch.object(
                            scratch_clone.fcntl,
                            "ioctl",
                            side_effect=unsupported_clone_error(),
                        ):
                            with unittest.mock.patch.object(
                                scratch_clone.os, patched_name, side_effect=failure
                            ):
                                with self.assertRaises(scratch_clone.ScratchCloneError) as raised:
                                    factory()
                    self.assertEqual(len(made), 1)
                    self.assertEqual(made[0].close_calls, 1)
                    self.assertEqual(open_fd_count(), before)
                    self.assertEqual(open_fd_count(), before_factory)
                    self.assertEqual(raised.exception.errno, error_number)
                    self.assertIn(action, str(raised.exception))
                    self.assertIsNone(factory.last_method)

    def test_ficlone_io_failure_does_not_fall_back_and_closes_the_output(self):
        payload = payload_bytes(4097, start=111)
        with read_only_seed(payload) as seed_fd:
            before_factory = open_fd_count()
            factory = scratch_clone.ScratchCloneFactory(seed_fd)
            before = open_fd_count()
            with tracked_temporary_files() as made:
                with unittest.mock.patch.object(
                    scratch_clone.os,
                    "pread",
                    side_effect=AssertionError("streaming fallback was used"),
                ) as pread:
                    with unittest.mock.patch.object(
                        scratch_clone.fcntl,
                        "ioctl",
                        side_effect=OSError(errno.EIO, os.strerror(errno.EIO)),
                    ):
                        with self.assertRaises(scratch_clone.ScratchCloneError) as raised:
                            factory()
            self.assertEqual(len(made), 1)
            self.assertEqual(made[0].close_calls, 1)
            self.assertEqual(open_fd_count(), before)
            self.assertEqual(open_fd_count(), before_factory)
            self.assertEqual(pread.call_count, 0)
            self.assertEqual(raised.exception.errno, errno.EIO)
            self.assertIsNone(factory.last_method)

    def test_empty_seed_clones_to_an_empty_file(self):
        with read_only_seed(b"", offset=7) as seed_fd:
            factory = scratch_clone.ScratchCloneFactory(seed_fd)
            with unittest.mock.patch.object(
                scratch_clone.fcntl,
                "ioctl",
                side_effect=unsupported_clone_error(),
            ):
                clone = factory()
            try:
                self.assertEqual(factory.last_method, factory.METHOD_STREAM)
                self.assertEqual(os.fstat(clone.fileno()).st_size, 0)
                require_file_bytes(self, clone, b"", "empty clone")
                self.assertEqual(os.lseek(seed_fd, 0, os.SEEK_CUR), 7)
            finally:
                clone.close()

    def test_factory_is_a_prepared_scratch_pool_file_factory(self):
        payload = payload_bytes(8192, start=161)
        replacement = payload_bytes(8192, start=17)
        with read_only_seed(payload) as seed_fd:
            factory = scratch_clone.ScratchCloneFactory(seed_fd)
            pool = prepared_scratch.PreparedScratchPool(2, b"", file_factory=factory)
            self.assertEqual(pool.replenish(), 2)
            with pool.consume() as first, pool.consume() as second:
                require_file_bytes(self, first.file, payload, "first pooled clone")
                require_file_bytes(self, second.file, payload, "second pooled clone")
                first.file.seek(0)
                self.assertEqual(first.file.write(replacement), len(replacement))
                first.file.flush()
                require_file_bytes(self, second.file, payload, "pooled sibling after write")
            self.assertEqual((pool.stats().committed, pool.stats().cleanup_pending), (0, 0))

    def test_no_descriptors_leak_after_successes_and_failures(self):
        payload = payload_bytes(8192, start=51)
        with read_only_seed(payload) as seed_fd:
            factory = scratch_clone.ScratchCloneFactory(seed_fd)
            before = open_fd_count()

            with unittest.mock.patch.object(
                scratch_clone.fcntl,
                "ioctl",
                side_effect=OSError(errno.EIO, os.strerror(errno.EIO)),
            ):
                with self.assertRaises(scratch_clone.ScratchCloneError):
                    factory()

            for _ in range(3):
                clone = factory()
                clone.close()

            with unittest.mock.patch.object(
                scratch_clone.fcntl,
                "ioctl",
                side_effect=unsupported_clone_error(),
            ):
                with unittest.mock.patch.object(
                    scratch_clone.os,
                    "pread",
                    side_effect=OSError(errno.EIO, os.strerror(errno.EIO)),
                ):
                    with self.assertRaises(scratch_clone.ScratchCloneError):
                        factory()
            self.assertIsNone(factory.last_method)

            for _ in range(3):
                clone = factory()
                clone.close()

            self.assertEqual(open_fd_count(), before)


class ScratchCloneComparison(unittest.TestCase):
    def test_eight_1mib_fresh_vs_factory_is_bounded(self):
        count = 8
        seed_payload = payload_bytes(MIB, start=3)
        work_payload = payload_bytes(MIB, start=211)
        fresh_pool = None
        clone_pool = None
        fresh_leases = []
        clone_leases = []

        with read_only_seed(seed_payload) as seed_fd:
            try:
                fresh_pool = prepared_scratch.PreparedScratchPool(count, seed_payload)
                started = time.monotonic()
                fresh_made = fresh_pool.replenish()
                fresh_ready_s = time.monotonic() - started
                self.assertEqual(fresh_made, count)

                factory = scratch_clone.ScratchCloneFactory(seed_fd)
                clone_pool = prepared_scratch.PreparedScratchPool(
                    count, b"", file_factory=factory
                )
                started = time.monotonic()
                clone_made = clone_pool.replenish()
                clone_ready_s = time.monotonic() - started
                self.assertEqual(clone_made, count)
                method = factory.last_method
                self.assertIn(method, (factory.METHOD_FICLONE, factory.METHOD_STREAM))

                fresh_leases = consume_ready(self, fresh_pool, count, "fresh comparison")
                clone_leases = consume_ready(self, clone_pool, count, "clone comparison")
                for index, lease in enumerate(fresh_leases + clone_leases):
                    require_file_bytes(self, lease.file, seed_payload, f"prepared lease {index}")

                for lease in fresh_leases + clone_leases:
                    lease.file.seek(0)
                    written = lease.file.write(work_payload)
                    if written != len(work_payload):
                        raise AssertionError(
                            f"worked scratch short write: {written} of {len(work_payload)} bytes"
                        )
                    lease.file.flush()
                for index, lease in enumerate(fresh_leases + clone_leases):
                    require_file_bytes(self, lease.file, work_payload, f"worked lease {index}")

                started = time.monotonic()
                fresh_results = discard_batch.discard_batch(fresh_leases, 1)
                fresh_discard_s = time.monotonic() - started

                started = time.monotonic()
                clone_results = discard_batch.discard_batch(clone_leases, 1)
                clone_discard_s = time.monotonic() - started

                self.assertEqual([result.error for result in fresh_results], [None] * count)
                self.assertEqual([result.error for result in clone_results], [None] * count)
                self.assertEqual(fresh_pool.stats().committed, 0)
                self.assertEqual(clone_pool.stats().committed, 0)
                self.assertLess(fresh_ready_s, 1.0)
                self.assertLess(clone_ready_s, 1.0)
                self.assertLess(fresh_discard_s, 0.25)
                self.assertLess(clone_discard_s, 0.25)
                print(
                    "8x1MiB PreparedScratchPool comparison: "
                    f"method={method} "
                    f"fresh_readiness={fresh_ready_s * 1000:.3f}ms "
                    f"clone_readiness={clone_ready_s * 1000:.3f}ms "
                    f"fresh_sync_worked_discard={fresh_discard_s * 1000:.3f}ms "
                    f"clone_sync_worked_discard={clone_discard_s * 1000:.3f}ms"
                )
            finally:
                for lease in fresh_leases + clone_leases:
                    if not lease.file.closed:
                        lease.release()
                for pool in (fresh_pool, clone_pool):
                    if pool is not None:
                        drain_pool(pool)


if __name__ == "__main__":
    unittest.main()
