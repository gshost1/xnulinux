# SPDX-License-Identifier: GPL-2.0-only
"""Firecracker primitive tests against Unix-socket stand-ins."""

import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts"))
sys.path.insert(0, SCRIPTS)
import fcvm


class Fcvm(unittest.TestCase):
    def tempdir(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        return directory

    def listener(self, directory):
        path = os.path.join(directory, "v.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        listener.listen(1)
        self.addCleanup(listener.close)
        return listener, path

    def test_connect_port_ok_leaves_following_bytes(self):
        directory = self.tempdir()
        listener, path = self.listener(directory)
        request = [b""]
        release = threading.Event()

        def serve():
            conn, _ = listener.accept()
            with conn:
                while not request[0].endswith(b"\n"):
                    byte = conn.recv(1)
                    if not byte:
                        break
                    request[0] += byte
                conn.sendall(b"OK 123\n" + b"hello")
                release.wait()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(release.set)
        sock = fcvm.connect_port(path, 52, 2)
        self.addCleanup(sock.close)
        data = b""
        while len(data) < 5:
            data += sock.recv(5 - len(data))
        release.set()
        thread.join()
        self.assertEqual(request[0], b"CONNECT 52\n")
        self.assertEqual(data, b"hello")

    def test_connect_port_refused(self):
        directory = self.tempdir()
        listener, path = self.listener(directory)

        def serve():
            conn, _ = listener.accept()
            with conn:
                while conn.recv(1) not in (b"\n", b""):   # as Firecracker: read the request line, then answer
                    pass
                conn.sendall(b"FAIL\n")

        thread = threading.Thread(target=serve)
        thread.start()
        with self.assertRaises(fcvm.FcError) as caught:
            fcvm.connect_port(path, 52, 2)
        thread.join()
        self.assertTrue(str(caught.exception).startswith("vsock connect refused:"))

    def test_connect_port_timeout(self):
        directory = self.tempdir()
        listener, path = self.listener(directory)
        start = time.monotonic()
        with self.assertRaises(fcvm.FcError) as caught:
            fcvm.connect_port(path, 52, 0.2)
        elapsed = time.monotonic() - start
        self.assertTrue(caught.exception.timeout)
        self.assertLess(elapsed, 5)

    def test_sparse_copy(self):
        directory = self.tempdir()
        src = os.path.join(directory, "src")
        dst = os.path.join(directory, "dst")
        size = 16 << 20
        with open(src, "wb") as f:
            os.ftruncate(f.fileno(), size)
            os.pwrite(f.fileno(), b"A" * 4096, 0)
            os.pwrite(f.fileno(), b"B" * 4096, 8 << 20)
        fcvm.sparse_copy(src, dst)
        self.assertEqual(os.path.getsize(dst), size)
        with open(src, "rb") as a, open(dst, "rb") as b:
            self.assertEqual(a.read(), b.read())
        self.assertLessEqual(os.stat(dst).st_blocks * 512, 1 << 20)

    def test_load_body(self):
        self.assertEqual(fcvm.load_body("/s/vmstate", "/s/mem", "/g/v.sock"), {
            "snapshot_path": "/s/vmstate",
            "mem_backend": {"backend_type": "File", "backend_path": "/s/mem"},
            "resume_vm": False,
            "vsock_override": {"uds_path": "/g/v.sock"},
        })


if __name__ == "__main__":
    unittest.main()
