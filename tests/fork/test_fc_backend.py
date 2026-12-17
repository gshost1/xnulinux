# SPDX-License-Identifier: GPL-2.0-only
"""Firecracker backend tests against the deterministic fake Firecracker stand-in."""

import contextlib
import dataclasses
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
import fake_firecracker

FAKE = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_firecracker.py"))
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


class FirecrackerFake(unittest.TestCase):
    def setUp(self):
        fix_exec_durations(self)

    def make_home(self, **extra):
        tmp = tempfile.mkdtemp(prefix="smfc", dir="/tmp")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        image = os.path.join(tmp, "image")
        fake_firecracker.make_image(image, **extra)
        return tmp, image

    def fake_config(self, guest):
        with open(os.path.join(guest.handle.dir, "fake-config.json")) as f:
            return json.load(f)

    def make_backend(self):
        tmp, image = self.make_home()
        backend = fc_backend.FirecrackerBackend(FAKE, "/dev/null", image, os.path.join(tmp, "w"))
        self.addCleanup(backend.close)
        return backend, tmp

    def run_backend(self, backend, out, **kwargs):
        return quiet(samemoment.run, backend, out, heartbeat=False, reps=1, **kwargs)

    def verdict(self, out):
        with open(os.path.join(out, "verdict.json")) as f:
            return json.load(f)

    def assert_clean(self, backend):
        self.assertFalse(os.path.exists(backend.work))
        self.assertEqual([p.poll() for p in backend.started if p.poll() is None], [])

    def test_full_driver_run(self):
        backend, tmp = self.make_backend()
        out = os.path.join(tmp, "out")
        rc, text = self.run_backend(backend, out)
        verdict = self.verdict(out)
        rows = {r["id"]: r for r in verdict["reps"][0]["rows"]}
        self.assertEqual(rc, 1)
        self.assertEqual([rows[f"A{i}"]["status"] for i in (1, 2, 3, 4, 5, 6, 8)], ["PASS"] * 7)
        self.assertEqual(rows["A7"]["status"], "NOT EVALUATED")
        self.assertEqual(rows["A7"]["reason"], "heartbeat-off")
        self.assertIsInstance(verdict["reps"][0]["ready_ns"], int)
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

    def test_resumed_recorded(self):
        backend, tmp = self.make_backend()
        out = os.path.join(tmp, "out")
        rc, text = self.run_backend(backend, out)
        verdict = self.verdict(out)
        rep = verdict["reps"][0]
        self.assertIsInstance(rep["resumed_ns"], int)
        self.assertGreaterEqual(rep["resumed_ns"], 0)
        self.assertLessEqual(rep["resumed_ns"], rep["ready_ns"])
        self.assertIn(f"vm resumed ms  {rep['resumed_ns'] / 1_000_000:.3f}", text)
        self.assert_clean(backend)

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
                control = backends.CONTROLS[letter](backend)
                out = os.path.join(tmp, "out")
                rc, text = self.run_backend(control, out, expect_fail=sorted(control.expected_fails()))
                verdict = self.verdict(out)
                self.assertEqual(rc, 0, text)
                self.assertEqual(fail_set(verdict), expected[letter])
                self.assert_clean(backend)

    def test_clock_ran_on_fails_a4_a5(self):
        backend, tmp = self.make_backend()
        out = os.path.join(tmp, "out")
        with mock.patch.dict(os.environ, {"FAKE_FIRECRACKER_DEFECT": "clock_ran_on"}):
            rc, text = self.run_backend(backend, out)
        self.assertEqual(fail_set(self.verdict(out)), {"A4", "A5"})
        self.assert_clean(backend)

    def test_mute_after_load_is_restore_timeout_and_cleans_up(self):
        backend, tmp = self.make_backend()
        backend.RESTORE_TIMEOUT_S = 2
        out = os.path.join(tmp, "out")
        with mock.patch.dict(os.environ, {"FAKE_FIRECRACKER_DEFECT": "mute_after_load"}):
            rc, text = self.run_backend(backend, out)
        verdict = self.verdict(out)
        self.assertEqual(rc, 4)
        self.assertTrue(verdict["reps"][0]["error"].startswith("timeout: restore"), verdict["reps"][0]["error"])
        self.assert_clean(backend)

    def test_fork_tokens_memory_discard_free_and_close(self):
        backend, tmp = self.make_backend()
        g = backend.start_parent()
        start = backends.helper_call(backend, g, None, "start")
        snap = backend.freeze(g)
        kids = backend.fork(snap, 3)
        self.assertEqual(len({kid.token for kid in kids}), 3)
        for kid in kids:
            self.assertIsInstance(kid.resumed_ns, int)
            reply = backends.helper_call(backend, kid, None, "query")
            self.assertEqual(reply["secret_sha256"], start["secret_sha256"])
            with open(os.path.join(kid.handle.dir, "token")) as f:
                self.assertEqual(f.read(), kid.token)
            report = backend.mem_report(kid)
            self.assertEqual(set(report), {"rss_kb", "private_dirty_kb", "pss_kb"})
            self.assertTrue(all(isinstance(v, int) and v > 0 for v in report.values()))

        victim = kids[0]
        backend.discard(victim)
        self.assertIsNotNone(victim.handle.proc.poll())
        self.assertFalse(os.path.exists(victim.handle.dir))
        backends.helper_call(backend, kids[1], None, "query")
        backends.helper_call(backend, kids[2], None, "query")
        snap_dir = snap.state["dir"]
        backend.free(snap)
        self.assertFalse(os.path.exists(snap_dir))
        backend.close()
        self.assert_clean(backend)

    def test_refusals(self):
        tmp, image = self.make_home()
        with self.assertRaises(ValueError):
            fc_backend.FirecrackerBackend(FAKE, "/dev/null", image, os.path.join(tmp, "x" * 100))
        missing = os.path.join(tmp, "missing-image")
        os.mkdir(missing)
        with self.assertRaises(ValueError):
            fc_backend.FirecrackerBackend(FAKE, "/dev/null", missing, os.path.join(tmp, "w1"))
        work = os.path.join(tmp, "occupied")
        os.mkdir(work)
        with open(os.path.join(work, "foreign"), "w") as f:
            f.write("keep")
        with self.assertRaises(ValueError):
            fc_backend.FirecrackerBackend(FAKE, "/dev/null", image, work)
        self.assertTrue(os.path.exists(os.path.join(work, "foreign")))

    def test_image_boot_args_and_drives(self):
        tmp = tempfile.mkdtemp(prefix="smfc", dir="/tmp")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        image = os.path.join(tmp, "image")
        extra = os.path.join(tmp, "extra.img")
        with open(extra, "wb") as f:
            f.write(b"extra")
        fake_firecracker.make_image(image, boot_args="console=ttyS0 custom=1",
                                    drives=[{"id": "sys", "path": extra}])
        backend = fc_backend.FirecrackerBackend(FAKE, "/dev/null", image, os.path.join(tmp, "w"))
        self.addCleanup(backend.close)
        parent = backend.start_parent()
        parent_dir = parent.handle.dir
        config = self.fake_config(parent)
        self.assertEqual(config["boot_source"]["boot_args"], "console=ttyS0 custom=1")
        self.assertEqual(config["drives"]["sys"], {"drive_id": "sys", "path_on_host": extra,
                                                   "is_root_device": False, "is_read_only": True})
        snap = backend.freeze(parent)
        child = backend.restore(snap)
        self.assertNotEqual(child.handle.dir, parent_dir)
        config = self.fake_config(child)
        self.assertEqual(config["boot_source"]["boot_args"], "console=ttyS0 custom=1")
        self.assertEqual(config["drives"]["sys"], {"drive_id": "sys", "path_on_host": extra,
                                                   "is_root_device": False, "is_read_only": True})

    def test_default_boot_args(self):
        backend, tmp = self.make_backend()
        parent = backend.start_parent()
        config = self.fake_config(parent)
        self.assertEqual(config["boot_source"]["boot_args"],
                         "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda ro rootfstype=ext4 init=/sbin/init quiet")
        self.assertEqual(set(config["drives"]), {"rootfs", "scratch"})

    def test_image_option_refusals(self):
        cases = [
            ({"guest": {"kind": "x"}}, "guest"),
            ({"drives": [{"id": "a", "path": "relative.img"}]}, r"drives\[0\] path"),
            ({"drives": [{"id": "a", "path": FAKE}, {"id": "a", "path": FAKE}]}, r"drives\[1\].*duplicate"),
            ({"drives": [{"id": "rootfs", "path": FAKE}]}, r"drives\[0\].*reserved"),
            ({"drives": [{"id": "a/b", "path": FAKE}]}, r"drives\[0\] id"),
            ({"drives": [{"id": "", "path": FAKE}]}, r"drives\[0\] id"),
            ({"drives": [{"id": "a b", "path": FAKE}]}, r"drives\[0\] id"),
            ({"drives": [{"id": "x" * 65, "path": FAKE}]}, r"drives\[0\] id"),
            ({"drives": [{"id": "a", "path": "/nonexistent/samemoment-missing.img"}]},
             r"drives\[0\] path does not exist"),
            ({"drives": [{"id": "a", "path": FAKE, "ro": True}]}, r"drives\[0\] must be an object"),
            ({"drives": {"id": "a"}}, "drives is not a list"),
            ({"boot_args": 5}, "boot_args"),
        ]
        for extra, pattern in cases:
            with self.subTest(pattern=pattern):
                tmp, image = self.make_home(**extra)
                work = os.path.join(tmp, "w")
                with self.assertRaisesRegex(ValueError, pattern):
                    fc_backend.FirecrackerBackend(FAKE, "/dev/null", image, work)
                self.assertFalse(os.path.exists(work))

    def test_ready_seam_called_for_parent_and_each_child(self):
        class ReadyBackend(fc_backend.FirecrackerBackend):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.ready_calls = []

            def _ready(self, vm, deadline, op):
                self.ready_calls.append((vm.name, op))
                super()._ready(vm, deadline, op)

        tmp, image = self.make_home()
        backend = ReadyBackend(FAKE, "/dev/null", image, os.path.join(tmp, "w"))
        self.addCleanup(backend.close)
        parent = backend.start_parent()
        snap = backend.freeze(parent)
        backend.fork(snap, 2)
        self.assertEqual(backend.ready_calls, [("g1", "boot"), ("g2", "fork"), ("g3", "fork")])

    def test_agent_exec_one_element_argv_dead_socket_is_run_broken(self):
        backend, tmp = self.make_backend()
        vm = fc_backend._Vm("dead", tmp, None, None, os.path.join(tmp, "v.sock"))
        with self.assertRaises(backends.RunBroken) as caught:
            backend._agent_exec(vm, ["/fake/guest-start"], b"", 1)
        self.assertTrue(str(caught.exception).startswith("exec /fake/guest-start: "), str(caught.exception))

    def test_cli_requires_firecracker_arguments(self):
        tmp, image = self.make_home()
        out = os.path.join(tmp, "out")
        argv = ["run", "--backend", "firecracker", "--fc-bin", FAKE, "--fc-kernel", "/dev/null",
                "--fc-image", image, "--heartbeat", "off", "--out", out]
        rc, text = quiet(samemoment.main, argv)
        self.assertEqual(rc, 4)


def live_skip_reason():
    missing = [k for k in ("SAMEMOMENT_FC_BIN", "SAMEMOMENT_FC_KERNEL", "SAMEMOMENT_FC_IMAGE") if not os.environ.get(k)]
    if missing:
        return "live Firecracker run needs " + ", ".join(missing)
    try:
        os.close(os.open("/dev/kvm", os.O_RDWR))
    except OSError as e:
        return f"live Firecracker run needs /dev/kvm: {e}"
    return None


@unittest.skipIf(live_skip_reason(), live_skip_reason())
class FirecrackerLive(unittest.TestCase):
    def test_live_driver_run(self):
        tmp = tempfile.mkdtemp(prefix="smfl", dir="/tmp")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        backend = fc_backend.FirecrackerBackend(os.environ["SAMEMOMENT_FC_BIN"], os.environ["SAMEMOMENT_FC_KERNEL"],
                                                os.environ["SAMEMOMENT_FC_IMAGE"], os.path.join(tmp, "w"))
        self.addCleanup(backend.close)
        out = os.path.join(tmp, "out")
        rc, text = quiet(samemoment.run, backend, out, heartbeat=False, reps=1)
        with open(os.path.join(out, "verdict.json")) as f:
            verdict = json.load(f)
        rep = verdict["reps"][0]
        for row in rep.get("rows", []):
            print(f"{row['id']} {row['status']} {row['reason'] or ''} {row['detail']}", file=sys.stderr)
        self.assertIsNone(rep["error"], rep["error"])
        self.assertEqual(fail_set(verdict), set(), text)


if __name__ == "__main__":
    unittest.main()
