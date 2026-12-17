# SPDX-License-Identifier: GPL-2.0-only
"""Synchronous fork-child stop lifecycle tests with fake relay and process objects."""

import importlib.machinery
import importlib.util
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import types
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)

import xnu_fork_backend  # noqa: E402


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


rd = load("xnu_runnerd", os.path.join(SCRIPTS, "xnu-runnerd"))
Fork = xnu_fork_backend.backend_class(rd.PoolBackend)


class CloseGate:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self):
        self.entered.set()
        if not self.release.wait(5):
            raise RuntimeError("test close gate was not released")


class FakeRelay:
    def __init__(self, errors=(), gate=None):
        self.errors = list(errors)
        self.gate = gate
        self.close_calls = 0
        self.close_threads = []
        self.lock = threading.Lock()

    def close(self):
        with self.lock:
            self.close_calls += 1
            self.close_threads.append(threading.get_ident())
        if self.gate is not None:
            self.gate()
        if self.errors:
            raise self.errors.pop(0)


class FakeProc:
    def __init__(self, wait_errors=()):
        self.wait_errors = list(wait_errors)
        self.signals = []
        self.signal_threads = []
        self.wait_calls = 0
        self.wait_threads = []
        self.returncode = None

    def poll(self):
        return self.returncode

    def send_signal(self, signum):
        self.signals.append(signum)
        self.signal_threads.append(threading.get_ident())
        self.returncode = -signum

    def wait(self, timeout=None):
        self.wait_calls += 1
        self.wait_threads.append(threading.get_ident())
        if self.wait_errors:
            raise self.wait_errors.pop(0)
        if self.returncode is None:
            self.returncode = -signal.SIGKILL
        return self.returncode


class WitnessLock:
    """A lock that proves a second same-slot operation reached the serialization point."""

    def __init__(self):
        self.lock = threading.Lock()
        self.count_lock = threading.Lock()
        self.enter_calls = 0
        self.second_enter = threading.Event()

    def __enter__(self):
        with self.count_lock:
            self.enter_calls += 1
            if self.enter_calls == 2:
                self.second_enter.set()
        self.lock.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.lock.release()
        return False


class StopLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fcstop", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp)
        os.makedirs(os.path.join(self.tmp, "shm"))
        a = types.SimpleNamespace(shm_dir=os.path.join(self.tmp, "shm"))
        specs = [rd.SlotSpec(n, [0], self.tmp, "/dev/xnu-g{slot}-chan1") for n in (0, 1)]
        self.backend = Fork(a, specs, None)

    def slot(self, n):
        return rd.Slot(next(spec for spec in self.backend.specs if spec.id == n))

    def install(self, n, relay=None, proc=None):
        entry = {"proc": proc, "relay": relay, "child_id": f"c{n}-fake"}
        self.backend.kids[n] = entry
        return entry

    def fake_helper(self):
        calls = []

        def helper(*args):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        self.backend._helper = helper
        return calls

    @staticmethod
    def join(thread):
        thread.join(5)
        if thread.is_alive():
            raise AssertionError(f"thread {thread.name} did not finish")

    def check_late_cleanup_retry(self, key, removed):
        slot = self.slot(0)
        helper_calls = self.fake_helper()
        if removed:
            self.assertNotIn(0, self.backend.kids)
        else:
            self.install(0)
        self.backend.stopping.set()
        made = FakeProc() if key == "proc" else FakeRelay()
        fault = OSError("late cleanup failed")
        undo_calls = []

        def fail(handle):
            undo_calls.append(handle)
            raise fault

        with self.assertRaises(OSError) as caught:
            self.backend._keep(0, key, made, fail)
        self.assertIs(caught.exception, fault)
        self.assertEqual(undo_calls, [made])
        self.assertIs(self.backend.kids.get(0, {}).get(key), made)

        with self.assertLogs("xnu-runnerd", "ERROR"):
            self.assertFalse(self.backend.destroy_disk(slot))
        self.assertEqual(helper_calls, [])
        self.assertIs(self.backend.kids.get(0, {}).get(key), made)

        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertEqual(made.wait_calls if key == "proc" else made.close_calls, 1)
        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertEqual(made.wait_calls if key == "proc" else made.close_calls, 1)
        self.assertEqual(undo_calls, [made])

        self.assertTrue(self.backend.destroy_disk(slot))
        self.assertEqual(helper_calls, [("net-down", 0)])
        self.assertNotIn(0, self.backend.kids)

    def test_relay_close_failure_still_kills_process_and_retry_recovers(self):
        relay_error = RuntimeError("relay close failed")
        relay = FakeRelay([relay_error])
        proc = FakeProc()
        entry = self.install(0, relay, proc)
        slot = self.slot(0)

        with self.assertRaises(RuntimeError) as caught:
            self.backend.stop_guest(slot)
        self.assertIs(caught.exception, relay_error)

        self.assertEqual(relay.close_calls, 1)
        self.assertEqual(proc.signals, [signal.SIGKILL])
        self.assertEqual(proc.wait_calls, 1)
        self.assertIs(entry["relay"], relay)
        self.assertIsNone(entry["proc"])

        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertEqual(relay.close_calls, 2)
        self.assertEqual(proc.signals, [signal.SIGKILL])
        self.assertEqual(proc.wait_calls, 1)
        self.assertIsNone(entry["relay"])
        self.assertIsNone(entry["proc"])

    def test_process_wait_failure_keeps_process_and_does_not_reclose_relay(self):
        wait_error = RuntimeError("process wait failed")
        relay = FakeRelay()
        proc = FakeProc([wait_error])
        entry = self.install(0, relay, proc)
        slot = self.slot(0)

        with self.assertRaises(RuntimeError) as caught:
            self.backend.stop_guest(slot)
        self.assertIs(caught.exception, wait_error)

        self.assertEqual(relay.close_calls, 1)
        self.assertIsNone(entry["relay"])
        self.assertIs(entry["proc"], proc)
        self.assertEqual(proc.wait_calls, 1)

        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertEqual(relay.close_calls, 1)
        self.assertEqual(proc.signals, [signal.SIGKILL])
        self.assertEqual(proc.wait_calls, 2)
        self.assertIsNone(entry["proc"])

    def test_both_cleanup_failures_are_attempted_and_reported(self):
        relay_error = RuntimeError("relay close failed")
        wait_error = RuntimeError("process wait failed")
        relay = FakeRelay([relay_error])
        proc = FakeProc([wait_error])
        entry = self.install(0, relay, proc)
        slot = self.slot(0)

        with self.assertRaises(xnu_fork_backend.ForkStopError) as caught:
            self.backend.stop_guest(slot)
        self.assertEqual(caught.exception.errors, (("relay", relay_error), ("process", wait_error)))
        self.assertIn("relay close failed", str(caught.exception))
        self.assertIn("process wait failed", str(caught.exception))

        self.assertEqual(relay.close_calls, 1)
        self.assertEqual(proc.wait_calls, 1)
        self.assertIs(entry["relay"], relay)
        self.assertIs(entry["proc"], proc)

        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertEqual(relay.close_calls, 2)
        self.assertEqual(proc.wait_calls, 2)
        self.assertIsNone(entry["relay"])
        self.assertIsNone(entry["proc"])

    def test_successful_stop_is_idempotent_and_runs_on_the_caller(self):
        relay = FakeRelay()
        proc = FakeProc()
        self.install(0, relay, proc)
        slot = self.slot(0)
        caller = threading.get_ident()

        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertEqual(relay.close_calls, 1)
        self.assertEqual(proc.wait_calls, 1)
        self.assertEqual(relay.close_threads, [caller])
        self.assertEqual(proc.signal_threads, [caller])
        self.assertEqual(proc.wait_threads, [caller])

    def test_missing_child_stop_is_idempotent(self):
        slot = self.slot(0)
        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertEqual(self.backend.stop_guest(slot), "stopped")

    def test_destroy_disk_keeps_a_pending_entry_until_stop_retry_recovers(self):
        relay = FakeRelay([RuntimeError("relay close failed")])
        proc = FakeProc()
        entry = self.install(0, relay, proc)
        slot = self.slot(0)
        helper_calls = self.fake_helper()
        slot_dir = self.backend.slot_dir(slot)
        os.makedirs(slot_dir)
        with open(os.path.join(slot_dir, "marker"), "w") as f:
            f.write("keep")

        with self.assertRaises(RuntimeError):
            self.backend.stop_guest(slot)
        with self.assertLogs("xnu-runnerd", "ERROR"):
            self.assertFalse(self.backend.destroy_disk(slot))
        self.assertEqual(helper_calls, [])
        self.assertTrue(os.path.exists(os.path.join(slot_dir, "marker")))
        self.assertIs(self.backend.kids[0], entry)
        self.assertIs(entry["relay"], relay)

        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        self.assertTrue(self.backend.destroy_disk(slot))
        self.assertEqual(helper_calls, [("net-down", 0)])
        self.assertFalse(os.path.exists(slot_dir))
        self.assertNotIn(0, self.backend.kids)

    def test_create_disk_refuses_to_overwrite_a_pending_child(self):
        relay = FakeRelay()
        proc = FakeProc()
        entry = self.install(0, relay, proc)
        helper_calls = self.fake_helper()

        with self.assertRaisesRegex(rd.BootFailed, "previous child is not stopped"):
            self.backend.create_disk(self.slot(0))
        self.assertEqual(helper_calls, [])
        self.assertIs(self.backend.kids[0], entry)
        self.assertIs(entry["relay"], relay)
        self.assertIs(entry["proc"], proc)

    def test_late_keep_cannot_add_a_handle_after_stop_starts(self):
        entry = self.install(0)
        slot = self.slot(0)
        self.assertEqual(self.backend.stop_guest(slot), "stopped")
        made = object()
        undone = []

        with self.assertRaisesRegex(rd.BootFailed, "discarded while booting"):
            self.backend._keep(0, "proc", made, undone.append)
        self.assertEqual(undone, [made])
        self.assertIsNone(entry["proc"])

    def test_late_proc_cleanup_failure_with_present_entry_retries_once_before_destroy(self):
        self.check_late_cleanup_retry("proc", removed=False)

    def test_late_proc_cleanup_failure_with_removed_entry_retries_once_before_destroy(self):
        self.check_late_cleanup_retry("proc", removed=True)

    def test_late_relay_cleanup_failure_with_present_entry_retries_once_before_destroy(self):
        self.check_late_cleanup_retry("relay", removed=False)

    def test_late_relay_cleanup_failure_with_removed_entry_retries_once_before_destroy(self):
        self.check_late_cleanup_retry("relay", removed=True)

    def test_same_slot_stops_are_serialized(self):
        gate = CloseGate()
        relay = FakeRelay(gate=gate)
        proc = FakeProc()
        self.install(0, relay, proc)
        witness = WitnessLock()
        self.backend.slot_locks[0] = witness
        slot = self.slot(0)
        out = {}

        def stop(name):
            try:
                out[name] = self.backend.stop_guest(slot)
            except BaseException as e:
                out[name] = e

        first = threading.Thread(target=stop, args=("first",), name="stop-first", daemon=True)
        first.start()
        if not gate.entered.wait(5):
            raise AssertionError("first stop did not enter relay close")
        second = threading.Thread(target=stop, args=("second",), name="stop-second", daemon=True)
        second.start()
        if not witness.second_enter.wait(5):
            gate.release.set()
            raise AssertionError("second stop did not reach the slot lock")
        self.assertNotIn("second", out)

        gate.release.set()
        self.join(first)
        self.join(second)
        self.assertEqual(out, {"first": "stopped", "second": "stopped"})
        self.assertEqual(relay.close_calls, 1)
        self.assertEqual(proc.wait_calls, 1)
        self.assertEqual(witness.enter_calls, 2)

    def test_destroy_waits_for_an_active_same_slot_stop(self):
        gate = CloseGate()
        relay = FakeRelay(gate=gate)
        proc = FakeProc()
        entry = self.install(0, relay, proc)
        witness = WitnessLock()
        self.backend.slot_locks[0] = witness
        helper_calls = self.fake_helper()
        slot = self.slot(0)
        slot_dir = self.backend.slot_dir(slot)
        os.makedirs(slot_dir)
        out = {}

        def run(name, fn):
            try:
                out[name] = fn()
            except BaseException as e:
                out[name] = e

        stopping = threading.Thread(target=run, args=("stop", lambda: self.backend.stop_guest(slot)),
                                    name="stop-active", daemon=True)
        stopping.start()
        if not gate.entered.wait(5):
            raise AssertionError("stop did not enter relay close")
        destroying = threading.Thread(target=run, args=("destroy", lambda: self.backend.destroy_disk(slot)),
                                      name="destroy-waiting", daemon=True)
        destroying.start()
        if not witness.second_enter.wait(5):
            gate.release.set()
            raise AssertionError("destroy did not reach the slot lock")
        self.assertEqual(helper_calls, [])
        self.assertIs(self.backend.kids[0], entry)

        gate.release.set()
        self.join(stopping)
        self.join(destroying)
        self.assertEqual(out, {"stop": "stopped", "destroy": True})
        self.assertEqual(helper_calls, [("net-down", 0)])
        self.assertNotIn(0, self.backend.kids)
        self.assertFalse(os.path.exists(slot_dir))

    def test_one_slot_stops_while_another_slot_is_blocked(self):
        gate = CloseGate()
        relay0 = FakeRelay(gate=gate)
        proc0 = FakeProc()
        relay1 = FakeRelay()
        proc1 = FakeProc()
        self.install(0, relay0, proc0)
        self.install(1, relay1, proc1)
        slot0 = self.slot(0)
        slot1 = self.slot(1)
        out = {}
        done1 = threading.Event()

        def stop0():
            try:
                out["slot0"] = self.backend.stop_guest(slot0)
            except BaseException as e:
                out["slot0"] = e

        def stop1():
            try:
                out["slot1"] = self.backend.stop_guest(slot1)
            except BaseException as e:
                out["slot1"] = e
            finally:
                done1.set()

        blocked = threading.Thread(target=stop0, name="stop-slot0", daemon=True)
        blocked.start()
        if not gate.entered.wait(5):
            raise AssertionError("slot 0 stop did not enter relay close")
        independent = threading.Thread(target=stop1, name="stop-slot1", daemon=True)
        independent.start()
        if not done1.wait(5):
            gate.release.set()
            self.join(blocked)
            self.join(independent)
            self.fail("slot 1 stop did not complete while slot 0 was blocked")
        self.assertEqual(out["slot1"], "stopped")
        self.assertEqual(relay1.close_calls, 1)
        self.assertEqual(proc1.wait_calls, 1)

        gate.release.set()
        self.join(blocked)
        self.join(independent)
        self.assertEqual(out["slot0"], "stopped")
        self.assertEqual(relay0.close_calls, 1)
        self.assertEqual(proc0.wait_calls, 1)


if __name__ == "__main__":
    unittest.main()
