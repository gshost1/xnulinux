# SPDX-License-Identifier: GPL-2.0-only
"""Firecracker primitives: API over the Unix socket, spawn, vsock CONNECT handshake, snapshot-load body,
kill-and-reap and sparse copy. This module knows nothing about the same-moment test."""

import errno
import http.client
import json
import os
import signal
import socket
import subprocess
import time


class FcError(Exception):
    def __init__(self, message, timeout=False):
        super().__init__(message)
        self.timeout = timeout


class UConn(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.path)
        self.sock = sock


def sparse_copy(src, dst):
    """Copy only the data extents; the result is sparse like the source."""
    size = os.path.getsize(src)
    fi = os.open(src, os.O_RDONLY)
    fo = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.ftruncate(fo, size)
        off = 0
        while off < size:
            try:
                data = os.lseek(fi, off, os.SEEK_DATA)
            except OSError:
                break
            hole = os.lseek(fi, data, os.SEEK_HOLE)
            left = hole - data
            pos = data
            while left:
                try:
                    copied = os.copy_file_range(fi, fo, left, pos, pos)
                except OSError as err:
                    if err.errno != errno.EXDEV:   # image and work directory on different filesystems
                        raise
                    copied = os.pwrite(fo, os.pread(fi, min(left, 1 << 20), pos), pos)
                if copied == 0:
                    raise OSError("copy_file_range made no progress")
                pos += copied
                left -= copied
            off = hole
    finally:
        os.close(fi)
        os.close(fo)


def log_tail(directory):
    try:
        with open(os.path.join(directory, "fc.log"), errors="replace") as f:
            return f.read()[-2000:]
    except OSError:
        return ""


def api(sock_path, method, path, body, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FcError(f"{method} {path}", timeout=True)
    conn = UConn(sock_path, remaining)
    try:
        text = body if isinstance(body, str) else (json.dumps(body) if body is not None else None)
        conn.request(method, path, body=text, headers={"Content-Type": "application/json", "Accept": "application/json"})
        response = conn.getresponse()
        data = response.read()
    except (socket.timeout, TimeoutError) as e:
        raise FcError(f"{method} {path}", timeout=True) from e
    except OSError as e:
        raise FcError(f"{method} {path}: {e}") from e
    finally:
        conn.close()
    if response.status >= 300:
        raise FcError(f"{method} {path}: status {response.status}: {data.decode(errors='replace')}")
    return data


def spawn(fc_bin, directory, deadline, argv_prefix=None):
    api = os.path.join(directory, "api.sock")
    log = open(os.path.join(directory, "fc.log"), "wb")
    try:
        proc = subprocess.Popen(list(argv_prefix or []) + [fc_bin, "--api-sock", api, "--level", "Warning"],
                                cwd=directory, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)
    finally:
        log.close()
    while True:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(api)
            break
        except (FileNotFoundError, ConnectionRefusedError):
            if proc.poll() is not None:
                raise FcError(f"firecracker exited: {log_tail(directory)}")
            if time.monotonic() >= deadline:
                kill(proc)
                raise FcError(f"firecracker API socket {api}", timeout=True)
            time.sleep(0.001)
        finally:
            sock.close()
    return proc, api


def connect_port(uds_path, port, timeout):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(uds_path)
        sock.sendall(f"CONNECT {port}\n".encode())
        line = b""
        while len(line) < 4096 and not line.endswith(b"\n"):
            byte = sock.recv(1)
            if not byte:
                break
            line += byte
    except OSError as e:
        sock.close()
        raise FcError(str(e), timeout=isinstance(e, TimeoutError)) from e
    if not line.startswith(b"OK ") or not line.endswith(b"\n"):
        sock.close()
        raise FcError(f"vsock connect refused: {line!r}")
    return sock


def load_body(snapshot_path, mem_path, uds_path):
    return {"snapshot_path": snapshot_path, "mem_backend": {"backend_type": "File", "backend_path": mem_path},
            "resume_vm": False, "vsock_override": {"uds_path": uds_path}}


def kill(proc, timeout=None):
    if proc.poll() is None:
        proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=timeout)
