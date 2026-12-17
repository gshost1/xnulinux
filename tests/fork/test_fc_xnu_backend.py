# SPDX-License-Identifier: GPL-2.0-only
"""Firecracker XNU backend tests against the deterministic fake Firecracker stand-in."""

import contextlib
import dataclasses
import hashlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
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
fc_backend = load("fc_backend", "fc_backend.py")
fc_xnu_backend = load("fc_xnu_backend", "fc_xnu_backend.py")
import fake_firecracker

FAKE = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_firecracker.py"))
with open(os.path.join(TOOLS, "guest", "samemoment-guestd.c"), "rb") as f:
    SRC_SHA = hashlib.sha256(f.read()).hexdigest()

DEFAULT_GUEST = {"start": ["/fake/guest-start"], "exec": ["/fake/guest-exec"]}
MISSING = object()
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


KEYS = ["op", "child", "guest", "discard_ns", "prepare_ns", "spawn_ns", "load_ns", "resume_ns", "ready_ns", "total_ns"]
STEPS = ["discard_ns", "prepare_ns", "spawn_ns", "load_ns", "resume_ns", "ready_ns"]


def assert_split_record(case, record):
    case.assertEqual(list(record), KEYS)
    for key in STEPS + ["total_ns", "child"]:
        value = record[key]
        case.assertIsInstance(value, int)
        case.assertNotIsInstance(value, bool)
        case.assertGreaterEqual(value, 0)
    case.assertIsInstance(record["guest"], str)
    case.assertLessEqual(sum(record[key] for key in STEPS), record["total_ns"])


def quiet(fn, *args, **kwargs):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = fn(*args, **kwargs)
    return rc, out.getvalue()


def fail_set(verdict):
    return {r["id"] for rep in verdict["reps"] for r in rep["rows"] if r["status"] == "FAIL"}


def cli(argv):
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = samemoment.main(argv)
    return rc, out.getvalue(), err.getvalue()


class FirecrackerXnuFake(unittest.TestCase):
    def setUp(self):
        fix_exec_durations(self)

    def make_home(self, guest=DEFAULT_GUEST, **extra):
        tmp = tempfile.mkdtemp(prefix="smfx", dir="/tmp")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        image = os.path.join(tmp, "image")
        if guest is not MISSING:
            extra["guest"] = guest
        fake_firecracker.make_image(image, **extra)
        return tmp, image

    def make_backend(self, guest=DEFAULT_GUEST, **kwargs):
        tmp, image = self.make_home(guest=guest)
        backend = fc_xnu_backend.FirecrackerXnuBackend(FAKE, "/dev/null", image, os.path.join(tmp, "w"), **kwargs)
        self.addCleanup(backend.close)
        backend.BOOT_TIMEOUT_S = 5
        return backend, tmp

    def run_backend(self, backend, out, **kwargs):
        return quiet(samemoment.run, backend, out, heartbeat=False, reps=1, **kwargs)

    def verdict(self, out):
        with open(os.path.join(out, "verdict.json")) as f:
            return json.load(f)

    def assert_clean(self, backend):
        self.assertFalse(os.path.exists(backend.work))
        self.assertEqual([p.poll() for p in backend.started if p.poll() is None], [])

    def inner(self, g):
        with open(os.path.join(g.handle.dir, "fake-config.json")) as f:
            return json.load(f)["inner_guest"]

    def token_file(self, g):
        with open(os.path.join(g.handle.dir, "token")) as f:
            return f.read()

    def test_boot_installs_inner_helper_and_exec_reaches_it(self):
        backend, tmp = self.make_backend()
        g = backend.start_parent()
        self.assertEqual(self.inner(g), {"up": True, "helper_sha256": SRC_SHA, "starts": 1})
        start = backends.helper_call(backend, g, None, "start")
        self.assertTrue(start["ok"])
        query = backends.helper_call(backend, g, None, "query")
        self.assertTrue(query["ok"])
        r = backend.exec(g, [g.guestd, "query", "--dir", g.dir])
        self.assertEqual(r.rc, 0)
        reply = json.loads(r.out)
        self.assertTrue(reply["ok"])

    def test_restore_and_fork_keep_inner_state_and_tokens(self):
        backend, tmp = self.make_backend()
        g = backend.start_parent()
        start = backends.helper_call(backend, g, None, "start")
        snap = backend.freeze(g)
        child = backend.restore(snap)
        reply = backends.helper_call(backend, child, None, "query")
        self.assertEqual(reply["secret_sha256"], start["secret_sha256"])
        self.assertEqual(self.inner(child)["starts"], 1)
        self.assertEqual(self.token_file(child), child.token)

        kids = backend.fork(snap, 2)
        self.assertEqual(len({kid.token for kid in kids}), 2)
        for kid in kids:
            reply = backends.helper_call(backend, kid, None, "query")
            self.assertEqual(reply["secret_sha256"], start["secret_sha256"])
            self.assertEqual(self.token_file(kid), kid.token)

    def test_guest_down_after_load_is_restore_timeout_and_leaves_only_snapshot(self):
        backend, tmp = self.make_backend()
        g = backend.start_parent()
        backends.helper_call(backend, g, None, "start")
        snap = backend.freeze(g)
        backend.RESTORE_TIMEOUT_S = 1
        with mock.patch.dict(os.environ, {"FAKE_FIRECRACKER_DEFECT": "guest_down_after_load"}):
            with self.assertRaises(backends.RunBroken) as caught:
                backend.restore(snap)
        self.assertTrue(str(caught.exception).startswith("timeout: restore"), str(caught.exception))
        self.assertEqual(sorted(os.listdir(backend.work)), [os.path.basename(snap.state["dir"])])

    def test_guest_start_failure_is_run_broken(self):
        backend, tmp = self.make_backend()
        with mock.patch.dict(os.environ, {"FAKE_FIRECRACKER_DEFECT": "guest_start_fails"}):
            with self.assertRaises(backends.RunBroken) as caught:
                backend.start_parent()
        self.assertIn("guest-start: the guest did not come up", str(caught.exception))

    def test_exec_with_guest_down_reports_hop_failure(self):
        backend, tmp = self.make_backend()
        g = backend.start_parent()
        rc, out, err = backend._agent_exec(g.handle, ["/fake/guest-stop"], b"", 5)
        self.assertEqual(rc, 0)
        with self.assertRaises(backends.RunBroken) as caught:
            backend.exec(g, [g.guestd, "query", "--dir", g.dir])
        self.assertIn("guest hop failed", str(caught.exception))
        self.assertIn("Connection refused", str(caught.exception))

    def test_exec_hop_timeout_is_run_broken(self):
        backend, tmp = self.make_backend()
        with mock.patch.dict(os.environ, {"FAKE_FIRECRACKER_DEFECT": "guest_exec_times_out"}):
            g = backend.start_parent()
            with self.assertRaises(backends.RunBroken) as caught:
                backend.exec(g, [g.guestd, "query", "--dir", g.dir])
        self.assertTrue(str(caught.exception).startswith("timeout: exec "), str(caught.exception))
        self.assertIn("guest hop", str(caught.exception))

    def test_hop_running_in_carrier_after_load_is_restore_timeout(self):
        backend, tmp = self.make_backend()
        g = backend.start_parent()
        backends.helper_call(backend, g, None, "start")
        snap = backend.freeze(g)
        backend.RESTORE_TIMEOUT_S = 1
        with mock.patch.dict(os.environ, {"FAKE_FIRECRACKER_DEFECT": "hop_local_after_load"}):
            with self.assertRaises(backends.RunBroken) as caught:
                backend.restore(snap)
        self.assertTrue(str(caught.exception).startswith("timeout: restore"), str(caught.exception))
        self.assertIn("/bin/test -x", str(caught.exception))

    def test_helper_elsewhere_fails_at_install(self):
        class Elsewhere(fc_xnu_backend.FirecrackerXnuBackend):
            HELPER = "/private/var/tmp/samemoment/elsewhere/samemoment-guestd"

        tmp, image = self.make_home()
        backend = Elsewhere(FAKE, "/dev/null", image, os.path.join(tmp, "w"))
        self.addCleanup(backend.close)
        backend.BOOT_TIMEOUT_S = 5
        with self.assertRaises(backends.RunBroken) as caught:
            backend.start_parent()
        self.assertTrue(str(caught.exception).startswith("installing the helper: rc 1"), str(caught.exception))

    def test_guest_start_lies_is_boot_timeout(self):
        backend, tmp = self.make_backend()
        self.assertLessEqual(backend.BOOT_TIMEOUT_S, 5)
        with mock.patch.dict(os.environ, {"FAKE_FIRECRACKER_DEFECT": "guest_start_lies"}):
            with self.assertRaises(backends.RunBroken) as caught:
                backend.start_parent()
        self.assertTrue(str(caught.exception).startswith("timeout: boot"), str(caught.exception))

    def test_restart_boots_and_installs_again(self):
        backend, tmp = self.make_backend()
        g = backend.start_parent()
        first_dir = g.handle.dir
        g2 = backend.restart(g)
        self.assertNotEqual(g2.handle.dir, first_dir)
        self.assertEqual(self.inner(g2), {"up": True, "helper_sha256": SRC_SHA, "starts": 1})
        start = backends.helper_call(backend, g2, None, "start")
        self.assertTrue(start["ok"])

    def test_image_refusals_create_no_work_directory(self):
        valid = {"start": ["/fake/guest-start"], "exec": ["/fake/guest-exec"]}
        cases = [
            (MISSING, {}, "guest"),
            ({**valid, "kind": "x"}, {}, "kind"),
            ({**valid, "start": []}, {}, r"guest\.start"),
            ({"start": valid["start"], "exec": ["/x", 5]}, {}, r"guest\.exec"),
            ({**valid, "timeout_scale": 0.5}, {}, "timeout_scale"),
            ({**valid, "timeout_scale": True}, {}, "timeout_scale"),
        ]
        for guest, kwargs, pattern in cases:
            with self.subTest(pattern=pattern):
                tmp, image = self.make_home(guest=guest)
                work = os.path.join(tmp, "w")
                with self.assertRaisesRegex(ValueError, pattern):
                    fc_xnu_backend.FirecrackerXnuBackend(FAKE, "/dev/null", image, work, **kwargs)
                self.assertFalse(os.path.exists(work))

        tmp, image = self.make_home()
        work = os.path.join(tmp, "w")
        with self.assertRaisesRegex(ValueError, "helper source"):
            fc_xnu_backend.FirecrackerXnuBackend(FAKE, "/dev/null", image, work,
                                                 guestd_src=os.path.join(tmp, "nope.c"))
        self.assertFalse(os.path.exists(work))

        tmp, image = self.make_home()
        work = os.path.join(tmp, "w")
        with self.assertRaisesRegex(ValueError, "guest"):
            fc_backend.FirecrackerBackend(FAKE, "/dev/null", image, work)
        self.assertFalse(os.path.exists(work))

    def test_full_driver_run(self):
        backend, tmp = self.make_backend()
        out = os.path.join(tmp, "out")
        rc, text = self.run_backend(backend, out)
        verdict = self.verdict(out)
        rep = verdict["reps"][0]
        rows = {r["id"]: r for r in rep["rows"]}
        self.assertEqual(rc, 1)
        self.assertEqual([rows[f"A{i}"]["status"] for i in (1, 2, 3, 4, 5, 6, 8)], ["PASS"] * 7)
        self.assertEqual(rows["A7"]["status"], "NOT EVALUATED")
        self.assertEqual(rows["A7"]["reason"], "heartbeat-off")
        self.assertIsInstance(rep["ready_ns"], int)
        self.assertIsInstance(rep["resumed_ns"], int)
        self.assertGreaterEqual(rep["resumed_ns"], 0)
        self.assertLessEqual(rep["resumed_ns"], rep["ready_ns"])
        self.assertIn(f"vm resumed ms  {rep['resumed_ns'] / 1_000_000:.3f}", text)
        self.assertEqual(verdict["backend"], "firecracker-xnu")
        self.assert_clean(backend)

    def test_restore_split_recorded(self):
        backend, tmp = self.make_backend()
        out = os.path.join(tmp, "out")
        rc, text = quiet(samemoment.run, backend, out, heartbeat=False, reps=2)
        verdict = self.verdict(out)
        self.assertEqual(rc, 1)
        self.assertEqual(len(verdict["reps"]), 2)
        ready_ns = [rep["ready_ns"] for rep in verdict["reps"]]
        for value in ready_ns:
            self.assertIsInstance(value, int)
            self.assertNotIsInstance(value, bool)
        restore = [r for r in backend.timings if r["op"] == "restore"]
        self.assertEqual(len(restore), 2)
        for i, record in enumerate(restore):
            assert_split_record(self, record)
            self.assertEqual(record["child"], 0)
            self.assertLessEqual(record["total_ns"], ready_ns[i])
        self.assert_clean(backend)

    def test_fork_split_recorded(self):
        backend, tmp = self.make_backend()
        g = backend.start_parent()
        snap = backend.freeze(g)
        kids = backend.fork(snap, 3)
        path = os.path.join(backend.work, "timings.jsonl")
        self.assertTrue(os.path.exists(path))
        with open(path) as f:
            lines = [json.loads(line) for line in f]
        self.assertEqual(lines, backend.timings)
        fork = [r for r in backend.timings if r["op"] == "fork"]
        self.assertEqual([r["op"] for r in fork], ["fork"] * 3)
        self.assertEqual([r["child"] for r in fork], [0, 1, 2])
        self.assertEqual([r["guest"] for r in fork], [kid.handle.name for kid in kids])
        for record in fork:
            assert_split_record(self, record)
            self.assertEqual(record["discard_ns"], 0)

    def test_controls_fail_exactly_as_expected(self):
        expected = {
            "a": {"A1", "A2", "A4", "A5", "A6"},
            "a2": {"A1", "A2", "A4", "A5", "A6"},
            "b": {"A1", "A2", "A4", "A5", "A6"},
            "c": {"A1", "A3", "A4", "A5"},
        }
        for letter in ("c", "a", "a2", "b"):
            with self.subTest(control=letter):
                backend, tmp = self.make_backend()
                installs = []
                original_install = backend._install

                def install(vm, deadline):
                    result = original_install(vm, deadline)
                    with open(os.path.join(vm.dir, "fake-config.json")) as f:
                        installs.append((vm.name, json.load(f)["inner_guest"]["helper_sha256"]))
                    return result

                backend._install = install
                control = backends.CONTROLS[letter](backend)
                self.assertTrue(control.restart_reboots)
                out = os.path.join(tmp, "out")
                rc, text = self.run_backend(control, out, expect_fail=sorted(control.expected_fails()))
                verdict = self.verdict(out)
                self.assertEqual(rc, 0, text)
                self.assertEqual(fail_set(verdict), expected[letter])
                if letter == "c":
                    self.assertEqual(len(installs), 1)
                else:
                    self.assertEqual(len(installs), 2)
                    self.assertEqual(len({name for name, _ in installs}), 2)
                    self.assertEqual([sha for _, sha in installs], [SRC_SHA, SRC_SHA])
                self.assert_clean(backend)

    def test_clock_ran_on_fails_a4_a5(self):
        backend, tmp = self.make_backend()
        out = os.path.join(tmp, "out")
        with mock.patch.dict(os.environ, {"FAKE_FIRECRACKER_DEFECT": "clock_ran_on"}):
            rc, text = self.run_backend(backend, out)
        self.assertEqual(fail_set(self.verdict(out)), {"A4", "A5"})
        self.assert_clean(backend)

    def test_guest_down_after_load_through_driver_is_run_broken(self):
        backend, tmp = self.make_backend()
        backend.RESTORE_TIMEOUT_S = 2
        out = os.path.join(tmp, "out")
        with mock.patch.dict(os.environ, {"FAKE_FIRECRACKER_DEFECT": "guest_down_after_load"}):
            rc, text = self.run_backend(backend, out)
        rep = self.verdict(out)["reps"][0]
        self.assertEqual(rc, 4)
        self.assertTrue(rep["error"].startswith("timeout: restore"), rep["error"])
        self.assertEqual(rep["rows"], [])
        self.assertNotIn("PASS", text)
        self.assert_clean(backend)

    def test_ready_probe_limit_scales_with_timeout_scale(self):
        scaled_guest = {**DEFAULT_GUEST, "timeout_scale": 3}
        backend, tmp = self.make_backend(guest=scaled_guest)
        backend.BOOT_TIMEOUT_S = 60
        probes = []
        original_exec = backend._guest_exec

        def guest_exec(vm, argv, stdin, timeout_s):
            if argv in (["/usr/bin/true"], ["/bin/test", "-x", backend.HELPER]):
                probes.append((tuple(argv), timeout_s))
            return original_exec(vm, argv, stdin, timeout_s)

        backend._guest_exec = guest_exec
        parent = backend.start_parent()
        boot_probes = list(probes)
        self.assertTrue(boot_probes)
        self.assertTrue(all(argv == ("/usr/bin/true",) for argv, _ in boot_probes))
        self.assertEqual([limit for _, limit in boot_probes], [15] * len(boot_probes))
        snap = backend.freeze(parent)
        backend.RESTORE_TIMEOUT_S = 4
        child = backend.restore(snap)
        restore_probes = probes[len(boot_probes):]
        self.assertTrue(restore_probes)
        self.assertTrue(all(argv == ("/bin/test", "-x", backend.HELPER) for argv, _ in restore_probes))
        self.assertTrue(all(limit <= 4 for _, limit in restore_probes))
        self.assertTrue(backend.usability(child)["ok"])
        backend.close()

    def test_usability_needs_the_guest(self):
        backend, tmp = self.make_backend()
        child = backend.start_parent()
        self.assertTrue(backend.usability(child)["ok"])
        rc, out, err = backend._agent_exec(child.handle, ["/fake/guest-stop"], b"", 5)
        self.assertEqual(rc, 0)
        self.assertFalse(backend.usability(child)["ok"])
        self.assertTrue(fc_backend.FirecrackerBackend.usability(backend, child)["ok"])
        backend.close()

    def test_cli(self):
        tmp, image = self.make_home()
        work = os.path.join(tmp, "work")
        out = os.path.join(tmp, "out")
        argv = ["run", "--backend", "firecracker-xnu", "--heartbeat", "off", "--out", os.path.join(tmp, "missing-out")]
        rc, text, err = cli(argv)
        self.assertEqual(rc, 4)
        self.assertIn("missing --fc-bin, --fc-kernel, --fc-image, --fc-work", err)

        missing_tmp, missing_image = self.make_home(guest=MISSING)
        argv = ["run", "--backend", "firecracker-xnu", "--fc-bin", FAKE, "--fc-kernel", "/dev/null",
                "--fc-image", missing_image, "--fc-work", os.path.join(missing_tmp, "work"),
                "--heartbeat", "off", "--out", os.path.join(missing_tmp, "out")]
        rc, text, err = cli(argv)
        self.assertEqual(rc, 4)
        self.assertIn("image.json has no 'guest' key", err)

        argv = ["run", "--backend", "firecracker-xnu", "--fc-bin", FAKE, "--fc-kernel", "/dev/null",
                "--fc-image", image, "--fc-work", work, "--guestd", "/nonexistent.c",
                "--heartbeat", "off", "--out", out]
        rc, text, err = cli(argv)
        self.assertEqual(rc, 4)
        self.assertIn("helper source not found", err)

        argv = ["run", "--backend", "firecracker", "--fc-bin", FAKE, "--fc-kernel", "/dev/null",
                "--fc-image", image, "--fc-work", os.path.join(tmp, "plain-work"),
                "--heartbeat", "off", "--out", os.path.join(tmp, "plain-out")]
        rc, text, err = cli(argv)
        self.assertEqual(rc, 4)
        self.assertIn("image.json has a 'guest' key", err)

        argv = ["run", "--backend", "firecracker-xnu", "--fc-bin", FAKE, "--fc-kernel", "/dev/null",
                "--fc-image", image, "--fc-work", work,
                "--heartbeat", "off", "--out", out]
        rc, text, err = cli(argv)
        self.assertEqual(rc, 1, text + err)
        self.assertEqual(self.verdict(out)["backend"], "firecracker-xnu")

    def test_timeout_scale_scales_instance_timeouts_only(self):
        scaled_guest = {**DEFAULT_GUEST, "timeout_scale": 3}
        tmp, image = self.make_home(guest=scaled_guest)
        backend = fc_xnu_backend.FirecrackerXnuBackend(FAKE, "/dev/null", image, os.path.join(tmp, "w"))
        self.addCleanup(backend.close)
        names = ("BOOT_TIMEOUT_S", "EXEC_TIMEOUT_S", "FREEZE_TIMEOUT_S", "RESTORE_TIMEOUT_S",
                 "FORK_TIMEOUT_S", "DISCARD_TIMEOUT_S")
        for name in names:
            self.assertEqual(getattr(backend, name), 3 * getattr(fc_xnu_backend.FirecrackerXnuBackend, name))
        self.assertEqual(fc_xnu_backend.FirecrackerXnuBackend.BOOT_TIMEOUT_S, 600)

        tmp, image = self.make_home()
        plain = fc_xnu_backend.FirecrackerXnuBackend(FAKE, "/dev/null", image, os.path.join(tmp, "w"))
        self.addCleanup(plain.close)
        for name in names:
            self.assertEqual(getattr(plain, name), getattr(fc_xnu_backend.FirecrackerXnuBackend, name))


if __name__ == "__main__":
    unittest.main()
