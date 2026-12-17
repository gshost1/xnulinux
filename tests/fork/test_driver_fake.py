# SPDX-License-Identifier: GPL-2.0-only
"""Driver tests on the deterministic fake backend, plus fixed report and xnu client tests."""

import contextlib
import importlib.util
import io
import json
import os
import shlex
import sys
import tempfile
import unittest

TOOLS = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools", "samemoment"))
sys.path.insert(0, TOOLS)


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


def quiet(fn, *args, **kwargs):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = fn(*args, **kwargs)
    return rc, out.getvalue()


def fail_set(verdict):
    return {r["id"] for rep in verdict["reps"] for r in rep["rows"] if r["status"] == "FAIL"}


class DriverFake(unittest.TestCase):
    def run_fake(self, backend, expect_fail=None, heartbeat=True, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rc, text = quiet(samemoment.run, backend, tmp.name, reps=1, expect_fail=expect_fail, heartbeat=heartbeat,
                         **kwargs)
        with open(os.path.join(tmp.name, "verdict.json")) as f:
            verdict = json.load(f)
        return rc, text, verdict, tmp.name

    def test_perfect_restore_passes_and_writes_records(self):
        rc, text, verdict, out = self.run_fake(backends.FakeBackend())
        self.assertEqual(rc, 0)
        self.assertEqual(verdict["exit"], 0)
        self.assertEqual(verdict["backend"], "fake")
        self.assertEqual(verdict["control"], None)
        self.assertEqual(len(verdict["reps"]), 1)
        self.assertEqual([r["status"] for r in verdict["reps"][0]["rows"]], ["PASS"] * 8)
        self.assertIsInstance(verdict["reps"][0]["ready_ns"], int)
        with open(os.path.join(out, "records.jsonl")) as f:
            records = [json.loads(line) for line in f]
        self.assertTrue(records)
        self.assertTrue(all({"t", "rep", "ev"} <= set(r) for r in records))
        self.assertIn("wait", {r["ev"] for r in records})
        first_exec = next(r for r in records if r["ev"] == "start")
        self.assertTrue({"argv", "rc", "reply", "host_ns_start", "host_ns_end"} <= set(first_exec))

    def test_snapshot_lifecycle_resume_event_token_and_reps(self):
        backend = backends.FakeBackend()
        rc, text, verdict, out = self.run_fake(backend)
        self.assertEqual(rc, 0)
        self.assertEqual(backend.snaps_taken, 1)
        self.assertEqual(backend.snaps_freed, 1)
        with open(os.path.join(out, "records.jsonl")) as f:
            records = [json.loads(line) for line in f]
        events = [r["ev"] for r in records]
        self.assertLess(events.index("freeze"), events.index("resume_parent"))
        self.assertLess(events.index("resume_parent"), events.index("mutate"))
        restore_end = next(r for r in records if r["ev"] == "restore_end")
        self.assertEqual(restore_end["token"], "fake-token-1")

        backend = backends.FakeBackend()
        with tempfile.TemporaryDirectory() as d:
            rc, text = quiet(samemoment.run, backend, d, reps=3)
        self.assertEqual(rc, 0)
        self.assertEqual(backend.snaps_taken, 3)
        self.assertEqual(backend.snaps_freed, 3)

    def test_restore_hangs_frees_the_snapshot(self):
        backend = backends.FakeBackend(["restore_hangs"])
        rc, text, verdict, out = self.run_fake(backend)
        self.assertEqual(rc, 4)
        self.assertTrue(verdict["reps"][0]["error"].startswith("timeout: restore"))
        self.assertEqual(backend.snaps_taken, 1)
        self.assertEqual(backend.snaps_freed, 1)

    def test_freeze_hangs_has_no_snapshot_to_free(self):
        backend = backends.FakeBackend(["freeze_hangs"])
        rc, text, verdict, out = self.run_fake(backend)
        self.assertEqual(rc, 4)
        self.assertTrue(verdict["reps"][0]["error"].startswith("timeout: freeze"))
        self.assertEqual(backend.snaps_taken, 0)
        self.assertEqual(backend.snaps_freed, 0)

    def test_freeze_gone_is_run_broken_and_the_snapshot_is_freed(self):
        class Gone(backends.FakeBackend):
            freeze_leaves_parent = "gone"
        backend = Gone()
        rc, text, verdict, out = self.run_fake(backend)
        self.assertEqual(rc, 4)
        self.assertIn("freeze leaves no parent", verdict["reps"][0]["error"])
        self.assertEqual(backend.snaps_taken, 1)
        self.assertEqual(backend.snaps_freed, 1)

    def test_free_error_is_a_cleanup_error(self):
        class BrokenFree(backends.FakeBackend):
            def free(self, snap):
                super().free(snap)
                raise backends.RunBroken("free failed")
        rc, text, verdict, out = self.run_fake(BrokenFree())
        self.assertEqual(rc, 4)
        self.assertEqual(len(verdict["cleanup_errors"]), 1)
        self.assertTrue(verdict["cleanup_errors"][0].startswith("free:"))

    def test_fork_tokens_discard_pause_and_free(self):
        b = backends.FakeBackend()
        g = b.start_parent()
        start = backends.helper_call(b, g, None, "start")
        snap = b.freeze(g)
        kids = b.fork(snap, 3)
        self.assertEqual(len({kid.token for kid in kids}), 3)
        for kid in kids:
            reply = backends.helper_call(b, kid, None, "query")
            self.assertEqual(reply["secret_sha256"], start["secret_sha256"])
            self.assertEqual(kid.handle["token_seen"], kid.token)

        b.discard(kids[0])
        with self.assertRaises(backends.RunBroken):
            backends.helper_call(b, kids[0], None, "query")
        backends.helper_call(b, kids[1], None, "query")
        backends.helper_call(b, kids[2], None, "query")

        with self.assertRaises(backends.RunBroken):
            backends.helper_call(b, g, None, "query")
        b.resume_parent(g)
        backends.helper_call(b, g, None, "query")

        b.free(snap)
        with self.assertRaises(backends.RunBroken):
            b.free(snap)

    def test_each_defect_fails_exactly_its_row(self):
        cases = {
            "secret_lost": {"A1"}, "pid_changed": {"A1"}, "pipe_gap": {"A2"}, "post_kept": {"A3"},
            "dirty_stale": {"A3"}, "timer_twice": {"A4"}, "timer_lost": {"A4"}, "time_jump": {"A4", "A5"},
            "time_back": {"A5"}, "boot_id": {"A6"}, "heartbeat_gap": {"A7"}, "timer_refire": {"A4"},
        }
        for defect, row_ids in cases.items():
            with self.subTest(defect=defect):
                rc, text, verdict, out = self.run_fake(backends.FakeBackend([defect]))
                rows = verdict["reps"][0]["rows"]
                self.assertEqual(rc, 1)
                self.assertEqual(fail_set(verdict), row_ids)
                self.assertEqual([r["status"] for r in rows if r["id"] not in row_ids], ["PASS"] * (8 - len(row_ids)))


    def test_baseline_noise_makes_a7_not_evaluated_host_noisy(self):
        rc, text, verdict, out = self.run_fake(backends.FakeBackend(["baseline_noise"]))
        self.assertEqual(rc, 1)
        rows = {r["id"]: r for r in verdict["reps"][0]["rows"]}
        self.assertEqual(rows["A7"]["status"], "NOT EVALUATED")
        self.assertTrue(rows["A7"]["detail"].startswith("HOST NOISY"), rows["A7"]["detail"])
        self.assertEqual([r["status"] for r in rows.values() if r["id"] != "A7"], ["PASS"] * 7)

    def test_heartbeat_gap_in_frozen_window_fails_a7(self):
        rc, text, verdict, out = self.run_fake(backends.FakeBackend(["heartbeat_gap"]))
        rows = {r["id"]: r for r in verdict["reps"][0]["rows"]}
        self.assertEqual(rc, 1)
        self.assertEqual(rows["A7"]["status"], "FAIL")
        self.assertIn("gap", rows["A7"]["detail"])

    def test_clock_running_on_through_the_frozen_interval(self):
        # the fake's clock jumps by exactly the interval the driver held; nothing of its own catches it
        rc, text, verdict, out = self.run_fake(backends.FakeBackend(["time_jump"]), frozen_ms=1000)
        self.assertEqual(rc, 1)
        self.assertEqual(verdict["frozen_ms"], 1000)
        self.assertEqual(fail_set(verdict), {"A4", "A5"})
        with open(os.path.join(out, "records.jsonl")) as f:
            holds = [json.loads(line) for line in f if '"ev":"hold"' in line]
        self.assertEqual([h["host_ns_end"] - h["host_ns_start"] for h in holds], [1_000_000_000])

        rc, text, verdict, out = self.run_fake(backends.FakeBackend(["time_jump"]), frozen_ms=30)
        self.assertEqual(rc, 1)
        self.assertEqual(verdict["frozen_ms"], 30)
        self.assertIn("frozen interval below tolerance: A4, A5 NOT EVALUATED", text)
        rows = {r["id"]: r for r in verdict["reps"][0]["rows"]}
        for row_id in ("A4", "A5"):
            self.assertEqual(rows[row_id]["status"], "NOT EVALUATED")
            self.assertIn("frozen interval below tolerance", rows[row_id]["detail"])
        self.assertEqual(fail_set(verdict), set())

    def test_default_frozen_interval_is_recorded(self):
        rc, text, verdict, out = self.run_fake(backends.FakeBackend())
        self.assertEqual(verdict["frozen_ms"], 1000)

    def test_fake_xnu_is_not_implemented(self):
        with tempfile.TemporaryDirectory() as d:
            rc, text = quiet(samemoment.main, ["run", "--backend", "fake-xnu", "--out", d])
        self.assertEqual(rc, 3)
        self.assertIn("NOT IMPLEMENTED: freeze", text)

    def test_controls_fail_on_their_rows(self):
        for control in ("a", "a2", "b", "c"):
            with self.subTest(control=control):
                backend = backends.CONTROLS[control](backends.FakeBackend())
                rc, text, verdict, out = self.run_fake(backend)
                self.assertEqual(rc, 1)
                self.assertEqual(fail_set(verdict), backend.expected_fails())

    def test_control_expected_fails_follow_restart_reboots(self):
        class NonRebooting(backends.Backend):
            restart_reboots = False
        class Rebooting(backends.Backend):
            restart_reboots = True
        plain = {"A1", "A2", "A4", "A5"}
        for control in ("a", "a2"):
            self.assertEqual(backends.CONTROLS[control](NonRebooting()).expected_fails(), plain)
            self.assertEqual(backends.CONTROLS[control](Rebooting()).expected_fails(), plain | {"A6"})
        self.assertEqual(backends.RebootRollbackControl(NonRebooting()).expected_fails(), plain | {"A6"})
        self.assertEqual(backends.NoRestoreControl(Rebooting()).expected_fails(), {"A1", "A3", "A4", "A5"})

    def test_expect_fail_must_match_exactly(self):
        for expect, want in ((["A1", "A3", "A4", "A5"], 0), (["A1", "A3"], 1), (["A1", "A3", "A4", "A5", "A6"], 1)):
            with self.subTest(expect=expect):
                backend = backends.NoRestoreControl(backends.FakeBackend())
                rc, text, verdict, out = self.run_fake(backend, expect_fail=expect)
                self.assertEqual(rc, want)


    def test_expect_fail_rejects_not_evaluated_missing_data(self):
        class NoBootIdAfterMutation(backends.FakeBackend):
            def exec(self, g, argv, stdin=b""):
                r = super().exec(g, argv, stdin)
                if len(argv) > 1 and argv[1] == "query" and g.handle.get("daemon", {}).get("phase") == "after":
                    reply = json.loads(r.out)
                    reply.pop("boot_id", None)
                    r.out = (json.dumps(reply) + "\n").encode()
                return r
        backend = backends.NoRestoreControl(NoBootIdAfterMutation())
        rc, text, verdict, out = self.run_fake(backend, expect_fail=["A1", "A3", "A4", "A5"])
        self.assertEqual(rc, 1)
        self.assertIn("NOT EVALUATED without a declared reason: A6", text)

    def test_expect_fail_accepts_declared_heartbeat_off(self):
        backend = backends.NoRestoreControl(backends.FakeBackend())
        rc, text, verdict, out = self.run_fake(backend, expect_fail=["A1", "A3", "A4", "A5"], heartbeat=False)
        self.assertEqual(rc, 0)

    def test_bad_arguments_exit_4(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(quiet(samemoment.main, ["run", "--backend", "local", "--out", d])[0], 4)
            self.assertEqual(quiet(samemoment.main, ["run", "--backend", "fake", "--expect-fail", "A9", "--out", d])[0], 4)
            self.assertEqual(quiet(samemoment.main, ["run", "--backend", "fake", "--reps", "0", "--out", d])[0], 4)

    def test_max_gaps_fixed_log(self):
        log = [
            {"cpu": 0, "t_ns": 0}, {"cpu": 0, "t_ns": 10}, {"cpu": 0, "t_ns": 50},
            {"cpu": 0, "t_ns": 100}, {"cpu": 0, "t_ns": 110},
            {"cpu": 2, "t_ns": 100},
        ]
        self.assertEqual(heartbeat.max_gaps(log, 15, 95, cpus=[0, 1, 2]), {0: 50, 1: None, 2: None})
        self.assertIsNone(heartbeat.max_gaps(log, 0, 110, cpus=[2])[2])
        self.assertEqual(heartbeat.baseline_gaps(log, 95, cpus=[0, 1, 2]), {0: 50, 1: None, 2: None})

    def test_backend_without_resumed_says_not_recorded(self):
        class NoResumed(backends.FakeBackend):
            def restore(self, snap):
                g = super().restore(snap)
                g.resumed_ns = None
                return g

        no_rc, no_text, no_verdict, out = self.run_fake(NoResumed())
        plain_rc, plain_text, plain_verdict, plain_out = self.run_fake(backends.FakeBackend())
        self.assertIsNone(no_verdict["reps"][0]["resumed_ns"])
        self.assertIn("vm resumed ms  not recorded", no_text)
        self.assertEqual(no_rc, plain_rc)
        self.assertEqual(no_verdict["exit"], plain_verdict["exit"])
        self.assertEqual(no_verdict["reps"][0]["rows"], plain_verdict["reps"][0]["rows"])
        self.assertEqual(plain_verdict["reps"][0]["resumed_ns"], 0)
        report_rc, report_text = quiet(samemoment.main, ["report", out])
        self.assertEqual(report_rc, 0)
        self.assertIn("vm resumed ms  not recorded\n", report_text)

    def test_report_fixed_verdict_exact_text(self):
        names = samemoment.ROW_NAMES

        def row(row_id, status):
            return {"id": row_id, "name": names[row_id], "status": status, "detail": "detail"}

        rows_pass = [row(f"A{i}", "PASS") for i in range(1, 9)]
        rows_fail = [row(f"A{i}", "FAIL" if i in (1, 3) else "PASS") for i in range(1, 9)]
        verdict = {"backend": "fake", "control": None, "expect_fail": None, "heartbeat": True, "exit": 1,
                   "reps": [{"rep": 0, "exit": 0, "rows": rows_pass, "ready_ns": 501000000,
                              "resumed_ns": 12000000, "error": None},
                             {"rep": 1, "exit": 1, "rows": rows_fail, "ready_ns": None, "resumed_ns": None,
                              "error": None}]}
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "verdict.json"), "w") as f:
                json.dump(verdict, f)
            rc, text = quiet(samemoment.main, ["report", d])
        self.assertEqual(rc, 0)
        expected = """backend fake  control -  reps 2  exit 1
id  assertion                     PASS  FAIL    NE  failed reps
A1  same process, same secret        1     1     0  1
A2  conversation continues           2     0     0  -
A3  files as at the checkpoint       1     1     0  1
A4  timer fires exactly once         2     0     0  -
A5  guest time continuous            2     0     0  -
A6  same kernel session              2     0     0  -
A7  host never stalls                2     0     0  -
A8  still usable                     2     0     0  -
child ready ms  n=1  p50=501.000  p95=501.000  max=501.000  not reached: 1
vm resumed ms  n=1  p50=12.000  p95=12.000  max=12.000  not recorded: 1
rep 0  exit 0
rep 1  exit 1  FAIL A1,A3  ready not reached
"""
        self.assertEqual(text, expected)


class DriverBreaks(unittest.TestCase):
    def run_backend(self, backend, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rc, text = quiet(samemoment.run, backend, tmp.name, reps=1, **kwargs)
        path = os.path.join(tmp.name, "verdict.json")
        verdict = None
        if os.path.exists(path):
            with open(path) as f:
                verdict = json.load(f)
        return rc, text, verdict

    def test_missing_start_field_is_run_broken(self):
        class MissingField(backends.FakeBackend):
            def exec(self, g, argv, stdin=b""):
                r = super().exec(g, argv, stdin)
                if len(argv) > 1 and argv[1] == "start":
                    reply = json.loads(r.out)
                    reply.pop("secret_sha256", None)
                    r.out = (json.dumps(reply) + "\n").encode()
                return r
        rc, text, verdict = self.run_backend(MissingField())
        self.assertEqual(rc, 4)
        self.assertIsNotNone(verdict)
        self.assertIn("secret_sha256", verdict["reps"][0]["error"])

    def test_unexpected_exception_is_run_broken(self):
        class BrokenFreeze(backends.FakeBackend):
            def freeze(self, g):
                raise OSError("disk gone")
        rc, text, verdict = self.run_backend(BrokenFreeze())
        self.assertEqual(rc, 4)
        self.assertEqual(verdict["reps"][0]["error"], "OSError: disk gone")

    def test_close_error_is_cleanup_error_and_rows_survive(self):
        class BrokenClose(backends.FakeBackend):
            def close(self):
                raise backends.RunBroken("close failed")
        rc, text, verdict = self.run_backend(BrokenClose())
        self.assertEqual(rc, 4)
        self.assertEqual([r["status"] for r in verdict["reps"][0]["rows"]], ["PASS"] * 8)
        self.assertTrue(any("close failed" in e for e in verdict["cleanup_errors"]))

    def test_broken_repetition_is_listed_and_the_next_one_runs(self):
        class FirstFreezeBreaks(backends.FakeBackend):
            def freeze(self, g):
                if not getattr(self, "broke", False):
                    self.broke = True
                    raise backends.RunBroken("timeout: freeze")
                return super().freeze(g)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rc, text = quiet(samemoment.run, FirstFreezeBreaks(), tmp.name, reps=2)
        with open(os.path.join(tmp.name, "verdict.json")) as f:
            verdict = json.load(f)
        self.assertEqual(rc, 4)
        self.assertEqual([r["exit"] for r in verdict["reps"]], [4, 0])
        self.assertEqual(verdict["reps"][0]["error"], "timeout: freeze")

    def test_keyboard_interrupt_is_run_broken(self):
        class InterruptingBackend(backends.FakeBackend):
            def exec(self, g, argv, stdin=b""):
                if len(argv) > 1 and argv[1] == "mutate":
                    raise KeyboardInterrupt
                return super().exec(g, argv, stdin)
        rc, text, verdict = self.run_backend(InterruptingBackend())
        self.assertEqual(rc, 4)
        self.assertIn("interrupted", verdict["reps"][0]["error"])


class CtlStandin:
    instances = []

    def __init__(self, path):
        self.path = path
        self.calls = []
        self.releases = 0
        self.closed = False
        CtlStandin.instances.append(self)

    def acquire(self, profile="headless", **kwargs):
        self.calls.append(("acquire", profile))
        self.lease = "lease"

    def capture(self, script, stdin=None, **kwargs):
        self.calls.append(("capture", script, stdin, kwargs))
        if script.startswith("mkdir -p"):
            return 0, b"", b""
        parts = shlex.split(script)
        if len(parts) >= 2 and parts[1] == "query":
            return 0, json.dumps({"ok": True, "pid": 1}).encode() + b"\n", b""
        return 0, json.dumps({"ok": True}).encode() + b"\n", b""

    def release(self, *args, **kwargs):
        self.releases += 1
        return None

    def close(self):
        self.closed = True


class XnuBackend(unittest.TestCase):
    def test_ctl_use_quoting_helper_reply_and_close(self):
        CtlStandin.instances = []
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "helper.c")
            data = b"int main(void) { return 0; }\n"
            with open(src, "wb") as f:
                f.write(data)
            backend = backends.XnuRunnerdBackend(src, ctl_class=CtlStandin)
            g = backend.start_parent()
            ctl = CtlStandin.instances[0]
            self.assertIn(("acquire", "headless"), ctl.calls)
            install = next(c for c in ctl.calls if c[0] == "capture" and c[1].startswith("mkdir -p"))
            self.assertEqual(install[2], data)
            self.assertEqual(install[3].get("timeout"), 600)

            argv = ["prog", "cmd with space", "quo'te"]
            backend.exec(g, argv)
            script = ctl.calls[-1][1]
            self.assertEqual(shlex.split(script), argv)
            self.assertEqual(ctl.calls[-1][3].get("timeout"), backends.Backend.EXEC_TIMEOUT_S)

            reply = backends.helper_call(backend, g, None, "query")
            self.assertEqual(reply["pid"], 1)
            with self.assertRaisesRegex(NotImplementedError, "^NOT IMPLEMENTED: freeze$"):
                backend.freeze(g)
            backend.close()
            self.assertEqual(ctl.releases, 1)
            self.assertTrue(ctl.closed)


if __name__ == "__main__":
    unittest.main()
