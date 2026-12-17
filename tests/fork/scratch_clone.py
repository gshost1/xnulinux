# SPDX-License-Identifier: GPL-2.0-only
"""Anonymous temporary-file factory cloned from a caller-owned seed fd."""

import errno
import fcntl
import os
import stat
import tempfile


_FICLONE = 0x40049409
_COPY_CHUNK_SIZE = 1024 * 1024
_CLONE_UNSUPPORTED_ERRNOS = frozenset(
    (errno.EINVAL, errno.ENOSYS, errno.ENOTTY, errno.EOPNOTSUPP, errno.EXDEV)
)


class ScratchCloneError(OSError):
    """One scratch seed clone operation failed."""


def _raise_io(action, error):
    detail = error.strerror or str(error)
    raise ScratchCloneError(error.errno, f"{action}: {detail}") from error


class ScratchCloneFactory:
    """Make fresh anonymous temporary files initialized from a regular seed fd.

    The seed fd is expected to be open read-only. It remains owned by its caller
    and is never written or repositioned. Instances are directly usable as
    PreparedScratchPool file factories with empty pool contents; non-empty pool
    contents are written at offset zero and would overwrite the clone prefix.
    """

    METHOD_FICLONE = "ficlone"
    METHOD_STREAM = "stream-fallback"

    def __init__(self, seed_fd):
        if isinstance(seed_fd, bool) or not isinstance(seed_fd, int):
            raise TypeError("seed fd must be an integer file descriptor")
        seed_stat = self._regular_seed_stat(seed_fd, "stat seed")
        self._seed_fd = seed_fd
        self._seed_identity = (seed_stat.st_dev, seed_stat.st_ino)
        self._ficlone_usable = True
        self._last_method = None

    @property
    def last_method(self):
        return self._last_method

    @staticmethod
    def _regular_seed_stat(fd, action):
        try:
            seed_stat = os.fstat(fd)
        except OSError as exc:
            _raise_io(action, exc)
        if not stat.S_ISREG(seed_stat.st_mode):
            raise ValueError("seed fd must be a regular file")
        return seed_stat

    def _validated_seed_stat(self, fd, action):
        seed_stat = self._regular_seed_stat(fd, action)
        if (seed_stat.st_dev, seed_stat.st_ino) != self._seed_identity:
            raise ScratchCloneError(
                errno.EBADF, "seed descriptor no longer refers to the construction file"
            )
        return seed_stat

    def _duplicate_seed(self):
        self._validated_seed_stat(self._seed_fd, "stat seed")
        try:
            duplicate_fd = fcntl.fcntl(self._seed_fd, fcntl.F_DUPFD_CLOEXEC, 0)
        except OSError as exc:
            _raise_io("duplicate seed", exc)
        try:
            return duplicate_fd, self._validated_seed_stat(duplicate_fd, "stat duplicate seed")
        except BaseException:
            os.close(duplicate_fd)
            raise

    def _verify_seed_size(self, seed_fd, expected_size):
        seed_stat = self._validated_seed_stat(seed_fd, "restat seed")
        if seed_stat.st_size != expected_size:
            raise ScratchCloneError(
                errno.EIO,
                f"seed size changed during clone: expected {expected_size} bytes, got {seed_stat.st_size}",
            )

    @staticmethod
    def _verify_size(fileobj, expected_size):
        try:
            actual_size = os.fstat(fileobj.fileno()).st_size
        except OSError as exc:
            _raise_io("stat scratch clone", exc)
        if actual_size != expected_size:
            raise ScratchCloneError(
                errno.EIO,
                f"scratch clone size mismatch: expected {expected_size} bytes, got {actual_size}",
            )

    @staticmethod
    def _empty_destination(fileobj):
        try:
            destination_size = os.fstat(fileobj.fileno()).st_size
            fileobj.seek(0)
        except OSError as exc:
            _raise_io("check scratch clone destination", exc)
        if destination_size == 0:
            return fileobj
        try:
            fileobj.close()
        except OSError as exc:
            _raise_io("discard partial scratch clone", exc)
        return tempfile.TemporaryFile(mode="w+b")

    @staticmethod
    def _finish(fileobj):
        try:
            fileobj.flush()
            fileobj.seek(0)
        except OSError as exc:
            _raise_io("finish scratch clone", exc)

    def _stream_copy(self, fileobj, seed_fd, seed_size):
        destination_fd = fileobj.fileno()
        copied = 0
        while copied < seed_size:
            requested = min(_COPY_CHUNK_SIZE, seed_size - copied)
            try:
                chunk = os.pread(seed_fd, requested, copied)
            except OSError as exc:
                _raise_io(f"read seed at byte {copied}", exc)
            if not chunk:
                raise ScratchCloneError(
                    errno.EIO,
                    f"short seed read at byte {copied}: expected {requested} bytes, got end of file",
                )

            written = 0
            remaining = memoryview(chunk)
            while written < len(chunk):
                try:
                    count = os.write(destination_fd, remaining[written:])
                except OSError as exc:
                    _raise_io(f"write scratch clone at byte {copied + written}", exc)
                if count <= 0:
                    raise ScratchCloneError(
                        errno.EIO,
                        f"short scratch write at byte {copied + written}: wrote {count} bytes",
                    )
                written += count
            copied += len(chunk)

        try:
            fileobj.flush()
        except OSError as exc:
            _raise_io("flush scratch clone", exc)

    def __call__(self):
        self._last_method = None
        seed_copy_fd, seed_stat = self._duplicate_seed()
        fileobj = None
        try:
            seed_size = seed_stat.st_size
            fileobj = tempfile.TemporaryFile(mode="w+b")
            if self._ficlone_usable:
                try:
                    fcntl.ioctl(fileobj.fileno(), _FICLONE, seed_copy_fd)
                except OSError as exc:
                    if exc.errno not in _CLONE_UNSUPPORTED_ERRNOS:
                        _raise_io("clone seed with FICLONE", exc)
                    self._ficlone_usable = False
                else:
                    self._verify_size(fileobj, seed_size)
                    self._verify_seed_size(seed_copy_fd, seed_size)
                    self._finish(fileobj)
                    self._last_method = self.METHOD_FICLONE
                    return fileobj

            fileobj = self._empty_destination(fileobj)
            self._stream_copy(fileobj, seed_copy_fd, seed_size)
            self._verify_size(fileobj, seed_size)
            self._verify_seed_size(seed_copy_fd, seed_size)
            self._finish(fileobj)
            self._last_method = self.METHOD_STREAM
            return fileobj
        except BaseException:
            if fileobj is not None:
                fileobj.close()
            raise
        finally:
            os.close(seed_copy_fd)
