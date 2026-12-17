# SPDX-License-Identifier: GPL-2.0-only
"""tart backend tests against the fake tart stand-in."""

import contextlib
import dataclasses
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

TOOLS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools", "samemoment"))
sys.path.insert(0, TOOLS)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def load(name, filename):
    path = os.path.join(TOOLS, filename)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


assertions = load("assertions", "assertions.py")
heartbeat = load("heartbeat", "heartbeat.py")
backends = load("backends", "backends.py")
samemoment = load("samemoment", "samemoment.py")
tart_backend = load("tart_backend", "tart_backend.py")
import fake_tart

STAND_IN_EXEC_NS = 1_000_000


class FixedExecDuration:
    """A backend view whose exec reports a fixed duration and passes everything else through."""

    def __init__(self, backend, ns):
        self._backend = backend
        self._ns = ns

    def __getattr__(self, name):
        return getattr(self._backend, name)

    def exec(self, g, argv, *args, **kwargs):
        r = self._backend.exec(g, argv, *args, **kwargs)
        return dataclasses.replace(r, host_ns_end=r.host_ns_start + self._ns)


def fix_exec_durations(case):
    """A8's exec samples take their durations from case.exec_ns, not the clock: the host's scheduler is not under test."""
    case.exec_ns = {"pre": STAND_IN_EXEC_NS, "post": STAND_IN_EXEC_NS}
    real = samemoment._exec_samples

    def samples(backend, g, rec, phase, count):
        return real(FixedExecDuration(backend, case.exec_ns[phase]), g, rec, phase, count)

    patcher = mock.patch.object(samemoment, "_exec_samples", samples)
    patcher.start()
    case.addCleanup(patcher.stop)


def quiet(fn, *args, **kwargs):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = fn(*args, **kwargs)
    return rc, out.getvalue()


def fail_set(verdict):
    return {r["id"] for rep in verdict["reps"] for r in rep["rows"] if r["status"] == "FAIL"}


class TartFake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="smtart", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "tart-home")
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.fake = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_tart.py"))
        for name in ("tart", "lsof", "footprint", "ssh"):
            os.symlink(self.fake, os.path.join(self.bin, name))
        self.env = mock.patch.dict(os.environ, {"TART_HOME": self.home,
                                                "PATH": self.bin + os.pathsep + os.environ["PATH"]})
        self.env.start()
        self.addCleanup(self.env.stop)
        fake_tart.make_vm(self.home, "base")
        fake_tart.make_vm(self.home, "foreign")
        fake_tart.make_vm(self.home, "sm-deadbeef-1")
        self.foreign_proc = subprocess.Popen([os.path.join(self.bin, "tart"), "run", "--no-graphics",
                                              "--suspendable", "sm-deadbeef-1"], stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                             start_new_session=True)
        deadline = time.monotonic() + 5
        while not fake_tart.running("sm-deadbeef-1", self.home):
            if time.monotonic() >= deadline:
                raise RuntimeError("foreign fake tart VM did not start")
            time.sleep(0.01)
        self.addCleanup(self.stop_foreign)
        # Every tart call from here on is the backend's: the cleanup below runs after backend.close.
        self.calls = os.path.join(self.tmp, "tart-calls.jsonl")
        calls_env = mock.patch.dict(os.environ, {"FAKE_TART_CALLS": self.calls})
        calls_env.start()
        self.addCleanup(calls_env.stop)
        self.addCleanup(self.assert_no_auto_prune)
        self.works = 0
        fix_exec_durations(self)

    def tart_calls(self):
        if not os.path.exists(self.calls):
            return []
        with open(self.calls) as f:
            return [json.loads(line) for line in f]

    def assert_no_auto_prune(self):
        missing = [c["argv"] for c in self.tart_calls() if c["TART_NO_AUTO_PRUNE"] != "1"]
        self.assertEqual(missing, [], "tart calls without TART_NO_AUTO_PRUNE=1")

    def stop_foreign(self):
        if self.foreign_proc.poll() is None:
            try:
                os.killpg(self.foreign_proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            self.foreign_proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        vz = fake_tart.read_pid(os.path.join(self.home, "vms", "sm-deadbeef-1", "vz.pid"))
        deadline = time.monotonic() + 2
        while vz and fake_tart.pid_alive(vz) and time.monotonic() < deadline:
            time.sleep(0.01)

    def make_backend(self, **kwargs):
        self.works += 1
        args = {"exec_mode": "agent", **kwargs}
        backend = tart_backend.TartBackend(os.path.join(self.bin, "tart"), "base",
                                           os.path.join(self.tmp, f"w{self.works}"), **args)
        self.addCleanup(backend.close)
        return backend

    def run_backend(self, backend, out, **kwargs):
        return quiet(samemoment.run, backend, out, heartbeat=False, reps=1, **kwargs)

    def verdict(self, out):
        with open(os.path.join(out, "verdict.json")) as f:
            return json.load(f)

    def assert_swept(self, backend):
        root = os.path.join(self.home, "vms")
        names = set(os.listdir(root)) if os.path.isdir(root) else set()
        self.assertFalse([name for name in names if name.startswith(backend.prefix)])
        self.assertIn("foreign", names)
        self.assertIn("sm-deadbeef-1", names)
        self.assertEqual(fake_tart.state_of("foreign", self.home), "stopped")
        self.assertEqual(fake_tart.state_of("sm-deadbeef-1", self.home), "running")
        self.assertIsNone(self.foreign_proc.poll())
        self.assertEqual([p.poll() for p in backend.started if p.poll() is None], [])

    def test_full_driver_run(self):
        backend = self.make_backend()
        out = os.path.join(self.tmp, "out")
        rc, text = self.run_backend(backend, out)
        self.assertLessEqual({"clone", "run", "suspend", "stop", "delete", "list", "exec"},
                             {c["argv"][0] for c in self.tart_calls()})
        self.assert_no_auto_prune()
        verdict = self.verdict(out)
        rows = {r["id"]: r for r in verdict["reps"][0]["rows"]}
        self.assertEqual(rc, 1, text)
        self.assertEqual([rows[f"A{i}"]["status"] for i in (1, 2, 3, 4, 5, 6, 8)], ["PASS"] * 7)
        self.assertEqual(rows["A7"]["status"], "NOT EVALUATED")
        self.assertEqual(rows["A7"]["reason"], "heartbeat-off")
        self.assertIsInstance(verdict["reps"][0]["ready_ns"], int)
        self.assert_swept(backend)

    def test_child_ready_excludes_parent_teardown_and_clone(self):
        delay_ns = 1_000_000_000
        with mock.patch.dict(os.environ, {"FAKE_TART_DELAY_STOP_S": "1", "FAKE_TART_DELAY_CLONE_S": "1"}):
            backend = self.make_backend()
            out = os.path.join(self.tmp, "out")
            rc, text = self.run_backend(backend, out)
        self.assertEqual(rc, 1, text)
        with open(os.path.join(backend.work, "timings.jsonl")) as f:
            restore = [r for r in map(json.loads, f) if r["op"] == "restore"]
        self.assertEqual(len(restore), 1)
        self.assertGreaterEqual(restore[0]["discard_ns"], delay_ns)
        self.assertGreaterEqual(restore[0]["clone_ns"], delay_ns)
        self.assertGreaterEqual(restore[0]["run_to_exec_ns"], restore[0]["run_spawn_ns"])
        with open(os.path.join(out, "records.jsonl")) as f:
            t_req = next(r["host_ns"] for r in map(json.loads, f) if r["ev"] == "restore_request")
        # The driver's child-ready clock starts at t_req: the stop and the clone are over before it.
        self.assertGreater(t_req, restore[0]["clone_end_host_ns"])
        self.assertIsInstance(self.verdict(out)["reps"][0]["ready_ns"], int)
        self.assert_swept(backend)

    def test_controls_fail_exactly_as_expected(self):
        expected = {
            "a": {"A1", "A2", "A4", "A5", "A6"},
            "a2": {"A1", "A2", "A4", "A5", "A6"},
            "b": {"A1", "A2", "A4", "A5", "A6"},
            "c": {"A1", "A3", "A4", "A5"},
        }
        for letter in ("c", "a", "a2", "b"):
            with self.subTest(control=letter):
                backend = self.make_backend()
                control = backends.CONTROLS[letter](backend)
                out = os.path.join(self.tmp, f"out-{letter}")
                rc, text = self.run_backend(control, out, expect_fail=sorted(control.expected_fails()))
                verdict = self.verdict(out)
                self.assertEqual(rc, 0, text)
                self.assertEqual(fail_set(verdict), expected[letter])
                self.assert_swept(backend)

    def test_clock_ran_on_fails_a4_a5(self):
        backend = self.make_backend()
        out = os.path.join(self.tmp, "out")
        with mock.patch.dict(os.environ, {"FAKE_TART_DEFECT": "clock_ran_on"}):
            rc, text = self.run_backend(backend, out)
        self.assertEqual(fail_set(self.verdict(out)), {"A4", "A5"})
        self.assert_swept(backend)

    def test_mute_after_restore_is_restore_timeout_and_cleans_up(self):
        backend = self.make_backend()
        backend.RESTORE_TIMEOUT_S = 2
        out = os.path.join(self.tmp, "out")
        with mock.patch.dict(os.environ, {"FAKE_TART_DEFECT": "mute_after_restore"}):
            rc, text = self.run_backend(backend, out)
        verdict = self.verdict(out)
        self.assertEqual(rc, 4)
        self.assertTrue(verdict["reps"][0]["error"].startswith("timeout: restore"), verdict["reps"][0]["error"])
        self.assert_swept(backend)

    def test_clone_drops_state_is_not_implemented(self):
        backend = self.make_backend()
        out = os.path.join(self.tmp, "out")
        with mock.patch.dict(os.environ, {"FAKE_TART_DEFECT": "clone_drops_state"}):
            rc, text = self.run_backend(backend, out)
        verdict = self.verdict(out)
        self.assertEqual(rc, 3)
        self.assertIn("NOT IMPLEMENTED", verdict["reps"][0]["error"])
        self.assert_swept(backend)

        backend = self.make_backend()
        g = backend.start_parent()
        backends.helper_call(backend, g, None, "start")
        snap = backend.freeze(g)
        with mock.patch.dict(os.environ, {"FAKE_TART_DEFECT": "clone_drops_state"}):
            with self.assertRaises(NotImplementedError):
                backend.fork(snap, 1)
        backend.free(snap)
        backend.close()
        self.assert_swept(backend)

    def test_fork_tokens_memory_discard_free_and_close(self):
        backend = self.make_backend()
        g = backend.start_parent()
        start = backends.helper_call(backend, g, None, "start")
        snap = backend.freeze(g)
        with self.assertRaisesRegex(NotImplementedError, "MAC"):
            backend.fork(snap, 2)
        with self.assertRaisesRegex(NotImplementedError, "MAC address"):
            backend.fork(snap, 1)
        backend.discard(g)
        kids = backend.fork(snap, 1)
        self.assertEqual(len(kids), 1)
        kid = kids[0]
        reply = backends.helper_call(backend, kid, None, "query")
        self.assertEqual(reply["secret_sha256"], start["secret_sha256"])
        token_path = os.path.join(self.home, "vms", kid.handle.name, "token")
        with open(token_path) as f:
            self.assertEqual(f.read(), kid.token)
        report = backend.mem_report(kid)
        self.assertEqual(set(report), {"rss_kb", "footprint_kb", "state_kb"})
        self.assertTrue(all(isinstance(v, int) and v > 0 for v in report.values()))
        backend.discard(kid)
        self.assertIsNotNone(kid.handle.proc.poll())
        self.assertNotIn(kid.handle.name, backend._list())
        snap_vm = snap.state["vm"]
        backend.free(snap)
        self.assertNotIn(snap_vm, backend._list())
        with open(os.path.join(backend.work, "timings.jsonl")) as f:
            rows = [json.loads(line) for line in f if line.strip()]
        self.assertEqual([r["op"] for r in rows], ["freeze", "fork"])
        self.assertEqual(set(rows[0]), {"op", "suspend_ns", "clone_ns", "resume_ns"})
        self.assertEqual(set(rows[1]), {"op", "child", "clone_ns", "run_spawn_ns", "run_to_exec_ns"})
        backend.close()
        self.assert_swept(backend)

    def test_suspended_base_is_refused(self):
        with open(os.path.join(self.home, "vms", "base", "state.vzvmsave"), "wb") as f:
            f.write(b"saved")
        backend = self.make_backend()
        with self.assertRaisesRegex(backends.RunBroken, "base VM base is suspended"):
            backend.start_parent()
        self.assert_swept(backend)

    def test_foreign_vms_are_never_touched(self):
        backend = self.make_backend()
        for name in ("foreign", "sm-deadbeef-1"):
            guest = backends.Guest("x", "d", "r", handle=tart_backend._Vm(name, None, ""))
            with self.assertRaises(backends.RunBroken):
                backend.discard(guest)
            with self.assertRaises(backends.RunBroken):
                backend.free(backends.Snap(guest=guest, host_ns=0, state={"vm": name}))
        self.assertEqual(fake_tart.state_of("foreign", self.home), "stopped")
        self.assertEqual(fake_tart.state_of("sm-deadbeef-1", self.home), "running")
        backend.close()
        self.assert_swept(backend)

    def test_ssh_mode_full_driver_run(self):
        probe_backend = self.make_backend(exec_mode="ssh", ssh_key=os.path.join(self.tmp, "key"), ssh_user="user")
        g = probe_backend.start_parent()
        marker = os.path.join(self.home, "vms", g.handle.name, "ssh-refuse")
        with open(marker, "w"):
            pass
        with self.assertRaises(backends.RunBroken):
            probe_backend.exec(g, ["/usr/bin/true"])
        probe_backend.close()
        self.assert_swept(probe_backend)

        backend = self.make_backend(exec_mode="ssh", ssh_key=os.path.join(self.tmp, "key"), ssh_user="user")
        out = os.path.join(self.tmp, "out-ssh")
        rc, text = self.run_backend(backend, out)
        verdict = self.verdict(out)
        rows = {r["id"]: r for r in verdict["reps"][0]["rows"]}
        self.assertEqual(rc, 1, text)
        self.assertEqual([rows[f"A{i}"]["status"] for i in (1, 2, 3, 4, 5, 6, 8)], ["PASS"] * 7)
        self.assertEqual(rows["A7"]["reason"], "heartbeat-off")
        self.assert_swept(backend)

    def test_cli(self):
        out = os.path.join(self.tmp, "out-cli-missing")
        argv = ["run", "--backend", "tart", "--tart-bin", os.path.join(self.bin, "tart"),
                "--tart-work", os.path.join(self.tmp, "cw-missing"), "--heartbeat", "off", "--out", out]
        rc, text = quiet(samemoment.main, argv)
        self.assertEqual(rc, 4)

        argv = ["run", "--backend", "tart", "--tart-bin", os.path.join(self.bin, "tart"), "--tart-base", "base",
                "--tart-work", os.path.join(self.tmp, "cw-ssh"), "--tart-exec", "ssh",
                "--heartbeat", "off", "--out", os.path.join(self.tmp, "out-cli-ssh")]
        rc, text = quiet(samemoment.main, argv)
        self.assertEqual(rc, 4)

        out = os.path.join(self.tmp, "out-cli")
        argv = ["run", "--backend", "tart", "--tart-bin", os.path.join(self.bin, "tart"), "--tart-base", "base",
                "--tart-work", os.path.join(self.tmp, "cw"), "--heartbeat", "off",
                "--out", out]
        rc, text = quiet(samemoment.main, argv)
        self.assertEqual(rc, 1, text)
        verdict = self.verdict(out)
        rows = {r["id"]: r for r in verdict["reps"][0]["rows"]}
        self.assertEqual([rows[f"A{i}"]["status"] for i in (1, 2, 3, 4, 5, 6, 8)], ["PASS"] * 7)
        self.assertEqual(rows["A7"]["reason"], "heartbeat-off")
        names = set(os.listdir(os.path.join(self.home, "vms")))
        self.assertEqual(names, {"base", "foreign", "sm-deadbeef-1"})

    def test_unpinned_heartbeat(self):
        backend = self.make_backend()
        path = os.path.join(self.tmp, "hb.jsonl")
        hb = backend.make_heartbeat(path)
        hb.start()
        hb.wait_ready(10)
        t0 = hb.ready_ns - 1_000_000_000
        hb.stop()
        gaps = heartbeat.max_gaps(path, t0, hb.ready_ns - 500_000_000, cpus=backend.host_cpus())
        self.assertEqual(set(gaps), set(backend.host_cpus()))
        self.assertTrue(all(isinstance(v, int) for v in gaps.values()), gaps)
        backend.close()
        self.assert_swept(backend)

    def test_one_clock_for_heartbeat_and_driver(self):
        # macOS Python 3.9 restarts time.monotonic_ns near 0 in every process; CLOCK_UPTIME_RAW is shared.
        shared, own = 7_000_000_000_000, 1_000
        uptime = types.SimpleNamespace(CLOCK_UPTIME_RAW=8, clock_gettime_ns=lambda clk: {8: shared}[clk],
                                       monotonic_ns=lambda: own)
        backend = self.make_backend()
        hb = tart_backend.UnpinnedHeartbeat([0], os.path.join(self.tmp, "hb.jsonl"), 0)
        self.addCleanup(hb.stop)
        with mock.patch.object(tart_backend, "time", uptime):
            self.assertEqual(backend.host_ns(), shared)
            hb.start()
            hb.wait_ready(10)
            self.assertEqual(tart_backend._now_ns(), shared)
        self.assertEqual((hb.started_ns, hb.ready_ns), (shared, shared))
        with mock.patch.object(tart_backend, "time", types.SimpleNamespace(monotonic_ns=lambda: own)):
            self.assertEqual(tart_backend._now_ns(), own)


def live_tart_reason():
    if not os.environ.get("SAMEMOMENT_TART_BASE"):
        return "live tart run needs SAMEMOMENT_TART_BASE"
    if not shutil.which("tart"):
        return "live tart run needs tart in PATH"
    return None


@unittest.skipIf(live_tart_reason(), live_tart_reason())
class TartLive(unittest.TestCase):
    def test_live_driver_run(self):
        tmp = tempfile.mkdtemp(prefix="smtl", dir="/tmp")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        print(subprocess.run(["tart", "--version"], capture_output=True, text=True, timeout=10).stdout.strip(),
              file=sys.stderr)
        exec_mode = os.environ.get("SAMEMOMENT_TART_EXEC", "agent")
        backend = tart_backend.TartBackend("tart", os.environ["SAMEMOMENT_TART_BASE"], os.path.join(tmp, "w"),
                                           exec_mode=exec_mode,
                                           guestd=os.environ.get("SAMEMOMENT_TART_GUESTD",
                                                                 "/usr/local/bin/samemoment-guestd"),
                                           ssh_key=os.environ.get("SAMEMOMENT_TART_SSH_KEY"),
                                           ssh_user=os.environ.get("SAMEMOMENT_TART_SSH_USER"))
        self.addCleanup(backend.close)
        out = os.path.join(tmp, "out")
        rc, text = quiet(samemoment.run, backend, out, heartbeat=True, reps=1)
        with open(os.path.join(out, "verdict.json")) as f:
            verdict = json.load(f)
        rep = verdict["reps"][0]
        for row in rep.get("rows", []):
            print(f"{row['id']} {row['status']} {row['reason'] or ''} {row['detail']}", file=sys.stderr)
        timings = os.path.join(backend.work, "timings.jsonl")
        if os.path.exists(timings):
            with open(timings) as f:
                print(f.read(), file=sys.stderr)
        self.assertIsNone(rep["error"], rep["error"])
        self.assertEqual(fail_set(verdict), set(), text)


if __name__ == "__main__":
    unittest.main()
