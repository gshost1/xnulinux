# SPDX-License-Identifier: GPL-2.0-only
"""LocalBackend integration tests with the Linux stand-in helper, plus a real heartbeat smoke test."""

import contextlib
import dataclasses
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

TOOLS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools", "samemoment"))
sys.path.insert(0, TOOLS)


def load(name, filename):
    path = os.path.join(TOOLS, filename)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


heartbeat = load("heartbeat", "heartbeat.py")
backends = load("backends", "backends.py")
samemoment = load("samemoment", "samemoment.py")
HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_guestd.py")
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

    patcher = unittest.mock.patch.object(samemoment, "_exec_samples", samples)
    patcher.start()
    case.addCleanup(patcher.stop)


def helper_processes(state_root):
    found = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmdline = f.read().decode(errors="replace").replace("\0", " ")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if state_root in cmdline and "fake_guestd.py" in cmdline and " start " in cmdline and not cmdline.startswith("bash "):
            found.append((int(pid), cmdline))
    return found


def quiet_samemoment_run(backend, out):
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        rc = samemoment.run(backend, out, reps=1, heartbeat=False)
    return rc, stream.getvalue()


class DriverLocal(unittest.TestCase):
    def setUp(self):
        fix_exec_durations(self)

    def run_local(self, *extra):
        out = io.StringIO()
        state_root = tempfile.TemporaryDirectory()
        self.addCleanup(state_root.cleanup)
        with tempfile.TemporaryDirectory() as d:
            argv = ["run", "--backend", "local", "--guestd", HELPER, "--heartbeat", "off",
                    "--out", d, *extra]
            with unittest.mock.patch.object(tempfile, "tempdir", state_root.name):
                with contextlib.redirect_stdout(out):
                    rc = samemoment.main(argv)
            verdict = None
            path = os.path.join(d, "verdict.json")
            if os.path.exists(path):
                with open(path) as f:
                    verdict = json.load(f)
        self.assertEqual(helper_processes(state_root.name), [])
        return rc, out.getvalue(), verdict


    def test_helper_processes_are_limited_to_the_state_root(self):
        foreign_root = tempfile.TemporaryDirectory()
        own_root = tempfile.TemporaryDirectory()
        self.addCleanup(foreign_root.cleanup)
        self.addCleanup(own_root.cleanup)
        foreign_dir = os.path.join(foreign_root.name, "dir")
        os.mkdir(foreign_dir)
        proc = subprocess.Popen([sys.executable, HELPER, "start", "--dir", foreign_dir],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        def stop_foreign():
            subprocess.run([sys.executable, HELPER, "stop", "--dir", foreign_dir],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(stop_foreign)
        proc.wait(timeout=5)
        self.assertTrue(helper_processes(foreign_root.name))
        self.assertEqual(helper_processes(own_root.name), [])

    def test_controls_fail_on_their_rows(self):
        for control in ("a", "a2", "b", "c"):
            with self.subTest(control=control):
                rows = backends.CONTROLS[control](backends.LocalBackend(HELPER)).expected_fails()
                rc, text, verdict = self.run_local("--control", control)
                self.assertEqual(rc, 1)
                fails = {r["id"] for r in verdict["reps"][0]["rows"] if r["status"] == "FAIL"}
                self.assertEqual(fails, rows)


    def test_control_c_expect_fail_accepts_declared_not_evaluated_rows(self):
        rc, text, verdict = self.run_local("--control", "c", "--expect-fail", "A1,A3,A4,A5")
        self.assertEqual(rc, 0)
        rows = {r["id"]: r for r in verdict["reps"][0]["rows"]}
        self.assertEqual(rows["A7"]["reason"], "heartbeat-off")
        self.assertEqual(rows["A8"]["reason"], "usability-hook-absent")

    def test_a8_judges_the_fixed_exec_durations(self):
        cases = [
            ({"pre": 1_000_000, "post": 3_000_000}, [], 1, "FAIL"),
            ({"pre": 1_000_000, "post": 3_000_000}, ["--a8-min-delta-ms", "5"], 0, "NOT EVALUATED"),
            ({"pre": 1_000_000, "post": 1_000_000}, [], 0, "NOT EVALUATED"),
        ]
        for exec_ns, floor, rc, status in cases:
            with self.subTest(exec_ns=exec_ns, floor=floor):
                self.exec_ns = exec_ns
                got_rc, text, verdict = self.run_local("--control", "c", "--expect-fail", "A1,A3,A4,A5", *floor)
                self.assertEqual(got_rc, rc, text)
                rows = {r["id"]: r for r in verdict["reps"][0]["rows"]}
                self.assertEqual(rows["A8"]["status"], status)
                if floor:
                    self.assertEqual(rows["A8"]["reason"], "usability-hook-absent")
                    self.assertIn("(floor ", rows["A8"]["detail"])
                elif status == "NOT EVALUATED":
                    self.assertEqual(rows["A8"]["reason"], "usability-hook-absent")
                    self.assertNotIn("floor", rows["A8"]["detail"])

    def test_plain_local_backend_has_no_checkpoint(self):
        rc, text, verdict = self.run_local()
        self.assertEqual(rc, 3)
        self.assertIn("NOT IMPLEMENTED: freeze", text)


    def test_hung_helper_exec_times_out(self):
        with tempfile.TemporaryDirectory() as d:
            wrapper = os.path.join(d, "wrapper.py")
            with open(wrapper, "w") as f:
                f.write("#!/usr/bin/env python3\nimport os, signal, sys\n"
                        "if len(sys.argv) > 1 and sys.argv[1] == 'mark':\n"
                        "    signal.pause()\n"
                        "os.execv(sys.executable, [sys.executable, " + repr(HELPER) + ", *sys.argv[1:]])\n")
            os.chmod(wrapper, 0o755)
            inner = backends.LocalBackend(wrapper)
            inner.EXEC_TIMEOUT_S = 2
            backend = backends.NoRestoreControl(inner)
            state = tempfile.TemporaryDirectory(dir="/dev/shm")
            self.addCleanup(state.cleanup)
            with unittest.mock.patch.object(tempfile, "tempdir", state.name):
                rc, text = quiet_samemoment_run(backend, d)
            with open(os.path.join(d, "verdict.json")) as f:
                verdict = json.load(f)
            self.assertEqual(rc, 4)
            self.assertIn("timeout: exec mark", verdict["reps"][0]["error"])
            self.assertEqual(helper_processes(state.name), [])

    def test_heartbeat_smoke(self):
        cpu = sorted(os.sched_getaffinity(0))[0]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "heartbeat.jsonl")
            hb = heartbeat.Heartbeat([cpu], path, 50)
            hb.start()
            hb.wait_ready(5)
            hb.stop()
            with open(path) as f:
                lines = [json.loads(line) for line in f]
            baseline = heartbeat.baseline_gaps(path, hb.ready_ns, [cpu])
        self.assertTrue(lines)
        self.assertEqual({line["cpu"] for line in lines}, {cpu})
        times = sorted(line["t_ns"] for line in lines)
        gaps = heartbeat.max_gaps(lines, times[0], times[-1], cpus=[cpu])
        self.assertIsInstance(gaps[cpu], int)
        self.assertIsInstance(baseline[cpu], int)


if __name__ == "__main__":
    unittest.main()
