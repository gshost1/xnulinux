# SPDX-License-Identifier: GPL-2.0-only
"""Fork pool backend tests against the deterministic fake Firecracker and helper stand-ins."""

import importlib.machinery
import importlib.util
import os
import shutil
import signal
import socket
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)
sys.path.insert(0, HERE)

import xnu_exec_client as xe  # noqa: E402
import xnu_fork_backend  # noqa: E402


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


rd = load("xnu_runnerd", os.path.join(SCRIPTS, "xnu-runnerd"))
Fork = xnu_fork_backend.backend_class(rd.PoolBackend)
FAKE = os.path.join(HERE, "fake_firecracker.py")
HELPER = os.path.join(HERE, "fake_fork_helper.sh")


def run(t, script):
    out = []
    rc, reason = t.run(script, on_out=lambda stream, data: out.append((stream, data)), timeout=10)
    stdout = b"".join(data for stream, data in out if stream == xe.STDOUT)
    return rc, reason, stdout


class ForkPool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="smfp", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp)
        self.shm_dir = os.path.join(self.tmp, "shm")
        self.helper_dir = os.path.join(self.tmp, "helper")
        self.image_dir = os.path.join(self.tmp, "image")
        for path in (self.shm_dir, self.helper_dir, self.image_dir):
            os.makedirs(path)
        patcher = unittest.mock.patch.dict(os.environ, {"FAKE_HELPER_STATE": self.helper_dir})
        patcher.start()
        self.addCleanup(patcher.stop)
        a = types.SimpleNamespace(fc_bin=FAKE, fork_helper=HELPER, fork_image=self.image_dir,
                                  shm_dir=self.shm_dir, guest_user="xnu")
        specs = [rd.SlotSpec(i, [0], self.tmp, "/dev/xnu-g{slot}-chan1") for i in (0, 1, 5)]
        self.backend = Fork(a, specs, None)
        self.backend.setup({})

    def clean_slot(self, slot):
        self.backend.stop_guest(slot)
        self.backend.destroy_disk(slot)

    def slot(self, n):
        spec = next(spec for spec in self.backend.specs if spec.id == n)
        slot = rd.Slot(spec)
        slot.profile = types.SimpleNamespace(name="fork", env={}, ready_timeout=30)
        self.addCleanup(self.clean_slot, slot)
        return slot

    def boot(self, slot):
        self.backend.create_disk(slot)
        self.backend.start_guest(slot)
        return self.backend.wait_ready(slot, time.monotonic() + 30)

    def child_id(self, transport, slot):
        rc, reason, stdout = run(transport, "printf '%s\\n' \"$XNU_CHILD_ID\"")
        self.assertEqual((rc, reason), (0, None))
        child = stdout.decode().strip()
        self.assertRegex(child, rf"\Ac{slot}-[0-9a-f]{{32}}\Z")
        return child

    @staticmethod
    def procs_in(path):
        root = os.path.realpath(path)
        out = []
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                cwd = os.path.realpath(os.readlink(os.path.join("/proc", name, "cwd")))
            except (PermissionError, FileNotFoundError, ProcessLookupError):
                continue
            if cwd == root or cwd.startswith(root + os.sep):
                out.append(int(name))
        return out

    def broker_behind_relay(self, **kw):
        """The child's broker as a local MockBroker: the relay's vsock connect reaches it instead of a microVM."""
        mb = xe.MockBroker(os.path.join(self.tmp, "broker.sock"), **kw).start()
        self.addCleanup(mb.stop)

        def connect(uds_path, port, timeout):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(mb.path)
            return s

        p = unittest.mock.patch.object(xnu_fork_backend.fcvm, "connect_port", connect)
        p.start()
        self.addCleanup(p.stop)

    def test_stop_during_boot_kills_the_child(self):
        slot = self.slot(5)
        self.backend.create_disk(slot)
        procs = []
        real_spawn = xnu_fork_backend.fcvm.spawn

        def spawn(*args, **kw):
            out = real_spawn(*args, **kw)
            procs.append(out[0])
            self.backend.stopping.set()
            self.backend.stop_guest(slot)
            self.backend.destroy_disk(slot)
            return out

        p = unittest.mock.patch.object(xnu_fork_backend.fcvm, "spawn", spawn)
        p.start()
        self.addCleanup(p.stop)
        with self.assertRaises(rd.BootFailed) as cm:
            self.backend.start_guest(slot)
        self.assertIn("pool stopping", str(cm.exception))
        self.assertEqual(procs[0].returncode, -signal.SIGKILL)
        self.assertEqual(self.procs_in(self.shm_dir), [])

    def relay_lost_during_boot(self, stop):
        slot = self.slot(5)
        self.backend.create_disk(slot)
        self.backend.start_guest(slot)
        relays = []
        real_start = xnu_fork_backend.Relay.start

        def start(self_relay):
            out = real_start(self_relay)
            relays.append(self_relay)
            if stop:
                self.backend.stopping.set()
            self.backend.stop_guest(slot)
            self.backend.destroy_disk(slot)
            return out

        p = unittest.mock.patch.object(xnu_fork_backend.Relay, "start", start)
        p.start()
        self.addCleanup(p.stop)
        with self.assertRaises(rd.BootFailed) as cm:
            self.backend.wait_ready(slot, time.monotonic() + 30)
        relay = relays[0]
        self.assertTrue(relay.closed)
        self.assertFalse(os.path.exists(relay.listen_path))
        self.assertFalse(relay.accept_thread.is_alive())
        self.assertEqual(self.procs_in(self.shm_dir), [])
        return str(cm.exception)

    def test_stop_during_boot_closes_the_relay(self):
        self.assertIn("pool stopping", self.relay_lost_during_boot(True))

    def test_discarded_during_boot_closes_the_relay(self):
        self.assertIn("discarded while booting", self.relay_lost_during_boot(False))

    def test_stop_while_waiting_for_the_broker(self):
        self.broker_behind_relay(ready=False)
        slot = self.slot(5)
        self.backend.create_disk(slot)
        waiting = threading.Event()
        real_ready = xe.BrokerTransport.ready

        def ready(transport, timeout):
            waiting.set()
            return real_ready(transport, timeout)

        p = unittest.mock.patch.object(xe.BrokerTransport, "ready", ready)
        p.start()
        self.addCleanup(p.stop)

        def stop_when_waiting():
            waiting.wait(10)
            self.backend.stopping.set()

        threading.Thread(target=stop_when_waiting, daemon=True).start()
        t0 = time.monotonic()
        with self.assertRaises(rd.BootFailed) as cm:
            self.backend.wait_ready(slot, t0 + 30)
        self.assertIn("pool stopping", str(cm.exception))
        # A ready try is at most a 0.5 s step and a stop ends the pause at once; the deadline is 30 s.
        self.assertLess(time.monotonic() - t0, 2)

    def test_refusing_broker_is_not_asked_in_a_loop(self):
        slot = self.slot(5)
        self.backend.create_disk(slot)
        calls = []
        real_ready = xe.BrokerTransport.ready

        def ready(transport, timeout):
            calls.append(1)
            return real_ready(transport, timeout)

        p = unittest.mock.patch.object(xe.BrokerTransport, "ready", ready)
        p.start()
        self.addCleanup(p.stop)
        with self.assertLogs("xnu-runnerd", "WARNING") as logs:
            with self.assertRaises(rd.BootFailed) as cm:
                self.backend.wait_ready(slot, time.monotonic() + 3)
        self.assertIn("no broker HELLO", str(cm.exception))
        # 0.5 s steps over 3 s are about 6; the spin before this fix made thousands.
        self.assertLessEqual(len(calls), 20)
        self.assertLessEqual(sum("vsock:" in line for line in logs.output), 20)
        relay = self.backend.kids[5]["relay"]
        self.backend.stop_guest(slot)
        self.assertEqual(len(relay.threads), 0)

    def test_wait_ready_waits_for_the_broker(self):
        gate = threading.Event()
        self.broker_behind_relay(ready=gate.is_set)
        slot = self.slot(5)
        self.backend.create_disk(slot)
        waiting = threading.Event()
        done = threading.Event()
        out = {}
        real_ready = xe.BrokerTransport.ready

        def ready(transport, timeout):
            ok = real_ready(transport, timeout)
            if not ok:
                waiting.set()
            return ok

        p = unittest.mock.patch.object(xe.BrokerTransport, "ready", ready)
        p.start()
        self.addCleanup(p.stop)

        def wait():
            try:
                out["t"] = self.backend.wait_ready(slot, time.monotonic() + 30)
                out["gate_at_return"] = gate.is_set()
            except BaseException as e:
                out["e"] = e
            finally:
                waiting.set()
                done.set()

        threading.Thread(target=wait, daemon=True).start()
        self.assertTrue(waiting.wait(10))
        gate.set()
        self.assertTrue(done.wait(10))
        self.assertNotIn("e", out)
        self.assertTrue(out["gate_at_return"])
        self.assertEqual(out["t"].name, "broker")

    def test_stop_guest_closes_the_relay(self):
        slot = self.slot(5)
        self.boot(slot)
        relay = self.backend.kids[slot.spec.id]["relay"]
        self.backend.stop_guest(slot)
        self.assertTrue(relay.closed)
        self.assertFalse(os.path.exists(relay.listen_path))
        self.assertFalse(relay.accept_thread.is_alive())

    def test_pool_backend_lease_env_is_empty_by_default(self):
        base = rd.PoolBackend(types.SimpleNamespace(), [], None)
        slot = rd.Slot(rd.SlotSpec(0, [0], self.tmp, "/dev/xnu-g{slot}-chan1"))
        self.assertEqual(base.lease_env(slot), {})

    def test_child_id_is_formatted_stable_and_direct(self):
        slot = self.slot(5)
        slot.profile.env.update({"XNU_CHILD_ID": "profile-child", "XNU_HOST_IP": "203.0.113.10",
                                 "XNU_CI_SLOT": "99"})
        ready = self.boot(slot)
        env = self.backend.guest_env(slot)
        self.assertEqual(env, self.backend.guest_env(slot))
        child = env["XNU_CHILD_ID"]
        self.assertRegex(child, r"\Ac5-[0-9a-f]{32}\Z")
        lease_env = self.backend.lease_env(slot)
        self.assertEqual(lease_env, self.backend.lease_env(slot))
        self.assertEqual(lease_env, {"XNU_CHILD_ID": child, "XNU_HOST_IP": "192.168.77.1", "XNU_CI_SLOT": "5"})
        rc, reason, stdout = run(ready, 'printf "%s|%s|%s\\n" "$XNU_CHILD_ID" "$XNU_HOST_IP" "$XNU_CI_SLOT"')
        self.assertEqual((rc, reason), (0, None))
        self.assertEqual(stdout.decode().strip().split("|"), [child, "192.168.77.1", "5"])
        self.assertEqual(self.child_id(ready, 5), child)
        direct = self.backend.agent_transport(slot, 5)
        self.assertIsNotNone(direct)
        self.assertEqual(self.child_id(direct, 5), child)

    def test_same_slot_replacement_gets_a_new_child_id(self):
        slot = self.slot(0)
        first = self.child_id(self.boot(slot), 0)
        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertTrue(self.backend.destroy_disk(slot))
        second = self.child_id(self.boot(slot), 0)
        self.assertNotEqual(first, second)

    def test_one_child(self):
        slot = self.slot(5)
        ready = self.boot(slot)
        self.assertEqual(ready.name, "broker")
        t = self.backend.agent_transport(slot, 5)
        self.assertIsNotNone(t)
        rc, reason, stdout = run(t, "sh -c 'echo $XNU_CHILD_ID; exit 7'")
        self.assertEqual((rc, reason), (7, None))
        self.assertRegex(stdout.decode().strip(), r"\Ac5-[0-9a-f]{32}\Z")
        self.assertTrue(self.backend.alive(slot))
        child_dir = self.backend.slot_dir(slot)
        self.assertEqual(stat.S_IMODE(os.stat(child_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(child_dir, "agent.sock")).st_mode), 0o600)
        self.assertTrue(os.path.exists(os.path.join(self.helper_dir, "net-5")))
        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertFalse(self.backend.alive(slot))
        self.assertEqual(self.procs_in(child_dir), [])
        self.assertTrue(self.backend.destroy_disk(slot))
        self.assertFalse(os.path.exists(child_dir))
        self.assertFalse(os.path.exists(os.path.join(self.helper_dir, "net-5")))

    def test_two_children_are_separate(self):
        slot0 = self.slot(0)
        slot1 = self.slot(1)
        t0 = self.boot(slot0)
        t1 = self.boot(slot1)
        rc, reason, _ = run(t0, "echo a > only-here")
        self.assertEqual((rc, reason), (0, None))
        rc, reason, _ = run(t1, "test -e only-here")
        self.assertEqual(rc, 1)
        child0 = run(t0, "echo $XNU_CHILD_ID")[2].decode().strip()
        child1 = run(t1, "echo $XNU_CHILD_ID")[2].decode().strip()
        self.assertRegex(child0, r"\Ac0-[0-9a-f]{32}\Z")
        self.assertRegex(child1, r"\Ac1-[0-9a-f]{32}\Z")
        self.assertNotEqual(child0, child1)
        self.assertEqual(self.backend.stop_guest(slot0), "stopped")
        self.assertTrue(self.backend.destroy_disk(slot0))
        self.assertTrue(self.backend.alive(slot1))
        rc, reason, _ = run(t1, "/usr/bin/true")
        self.assertEqual((rc, reason), (0, None))

    def test_born_at_is_the_parent_birth(self):
        slot0 = self.slot(0)
        slot1 = self.slot(1)
        self.boot(slot0)
        self.boot(slot1)
        self.assertIsNotNone(self.backend.birth)
        self.assertEqual(self.backend.born_at(slot0), self.backend.birth)
        self.assertEqual(self.backend.born_at(slot1), self.backend.birth)
        self.assertLessEqual(self.backend.birth, time.monotonic())

    def test_net_up_failure(self):
        slot = self.slot(5)
        marker = os.path.join(self.helper_dir, "net-5")
        open(marker, "wb").close()
        with self.assertRaises(rd.BootFailed) as cm:
            self.backend.create_disk(slot)
        self.assertIn("net-up 5", str(cm.exception))
        self.assertIn("exists", str(cm.exception))
        self.assertTrue(self.backend.destroy_disk(slot))
        self.assertFalse(os.path.exists(self.backend.slot_dir(slot)))
        self.assertFalse(os.path.exists(marker))

    def test_stop_and_destroy_twice(self):
        slot = self.slot(0)
        self.boot(slot)
        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertTrue(self.backend.destroy_disk(slot))
        self.assertTrue(self.backend.destroy_disk(slot))
        self.assertFalse(self.backend.alive(slot))

    def test_parent_is_not_left_running(self):
        self.assertEqual(self.procs_in(self.backend.parent_dir), [])
        self.assertTrue(os.path.exists(os.path.join(self.backend.parent_dir, "vmstate")))
        self.assertTrue(os.path.exists(os.path.join(self.backend.parent_dir, "mem")))


if __name__ == "__main__":
    unittest.main()
