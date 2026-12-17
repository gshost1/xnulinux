# SPDX-License-Identifier: GPL-2.0-only
"""Broker relay tests against the deterministic fake Firecracker stand-in."""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts"))
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fcvm
import xnu_exec_client
import fake_firecracker

FAKE = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_firecracker.py"))


def boot(directory):
    image = os.path.join(directory, "image")
    fake_firecracker.make_image(image)
    deadline = time.monotonic() + 10
    proc, api = fcvm.spawn(FAKE, directory, deadline)
    fcvm.api(api, "PUT", "/boot-source", {"kernel_image_path": "/dev/null"}, deadline)
    fcvm.api(api, "PUT", "/drives/scratch", {
        "drive_id": "scratch",
        "path_on_host": os.path.join(image, "scratch.ext4"),
        "is_root_device": False,
        "is_read_only": False,
    }, deadline)
    fcvm.api(api, "PUT", "/vsock", {"guest_cid": 3, "uds_path": "v.sock"}, deadline)
    fcvm.api(api, "PUT", "/actions", {"action_type": "InstanceStart"}, deadline)
    return proc, api


class VsockBrokerClient(xnu_exec_client.BrokerClient):
    def connect(self):
        s = fcvm.connect_port(self.path, self.port, self.connect_timeout)
        s.setblocking(False)
        self.sock = s


class FakeRelay(unittest.TestCase):
    def tempdir(self):
        directory = tempfile.mkdtemp(prefix="smf", dir="/tmp")
        self.addCleanup(shutil.rmtree, directory)
        return directory

    def boot(self, directory):
        proc, api = boot(directory)
        self.addCleanup(fcvm.kill, proc)
        return proc, api

    def client(self, directory):
        client = VsockBrokerClient(os.path.join(directory, "v.sock"))
        client.port = fake_firecracker.BROKER_PORT
        return client

    def run_echo(self, directory):
        out = []
        client = self.client(directory)
        result = client.run(
            ["/bin/sh", "-c", "echo hi; exit 3"], env={"PATH": "/usr/bin:/bin"},
            on_out=lambda stream, data: out.append((stream, data)), timeout_ms=10000)
        return client, result, out

    def assert_echo(self, client, result, out):
        self.assertEqual(result.kind, xnu_exec_client.EXITED)
        self.assertEqual(result.value, 3)
        stdout = b"".join(data for stream, data in out if stream == xnu_exec_client.STDOUT)
        self.assertEqual(stdout, b"hi\n")
        self.assertIsNotNone(client.peer_epoch)

    def test_broker_exec_through_vsock_relay(self):
        directory = self.tempdir()
        self.boot(directory)
        client, result, out = self.run_echo(directory)
        self.assert_echo(client, result, out)

    def test_snapshot_child_gets_a_broker_of_its_own(self):
        dir_a = self.tempdir()
        proc_a, api_a = self.boot(dir_a)
        client_a, result_a, out_a = self.run_echo(dir_a)
        self.assert_echo(client_a, result_a, out_a)
        epoch_a = client_a.peer_epoch
        deadline = time.monotonic() + 10
        fcvm.api(api_a, "PATCH", "/vm", {"state": "Paused"}, deadline)
        snap = os.path.join(dir_a, "snap")
        mem = os.path.join(dir_a, "mem")
        fcvm.api(api_a, "PUT", "/snapshot/create", {"snapshot_path": snap, "mem_file_path": mem}, deadline)

        dir_b = self.tempdir()
        proc_b, api_b = fcvm.spawn(FAKE, dir_b, deadline)
        self.addCleanup(fcvm.kill, proc_b)
        body = fcvm.load_body(snap, mem, "v.sock")
        body["resume_vm"] = True
        fcvm.api(api_b, "PUT", "/snapshot/load", body, deadline)

        client_b, result_b, out_b = self.run_echo(dir_b)
        self.assert_echo(client_b, result_b, out_b)
        self.assertNotEqual(client_b.peer_epoch, epoch_a)
        self.assertTrue(os.path.exists(os.path.join(dir_b, "broker.sock")))

        fcvm.kill(proc_a)
        with self.assertRaises(fcvm.FcError):
            fcvm.connect_port(os.path.join(dir_a, "v.sock"), fake_firecracker.BROKER_PORT, 2)

        ping = fcvm.connect_port(os.path.join(dir_b, "v.sock"), fake_firecracker.AGENT_PORT, 2)
        try:
            ping.settimeout(2)
            ping.sendall(b'{"ping": true}\n')
            line = b""
            while not line.endswith(b"\n"):
                part = ping.recv(1)
                if not part:
                    break
                line += part
            self.assertIs(json.loads(line)["ok"], True)
        finally:
            ping.close()
        with self.assertRaises(fcvm.FcError):
            fcvm.connect_port(os.path.join(dir_b, "v.sock"), 5003, 2)


if __name__ == "__main__":
    unittest.main()
