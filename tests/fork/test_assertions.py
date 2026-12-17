# SPDX-License-Identifier: GPL-2.0-only
"""Fixed-input tests of the eight pure same-moment assertions."""

import copy
import hashlib
import importlib.util
import os
import sys
import unittest

TOOLS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools", "samemoment")
sys.path.insert(0, os.path.abspath(TOOLS))


def load(name, filename):
    path = os.path.join(os.path.abspath(TOOLS), filename)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


assertions = load("assertions", "assertions.py")
NE = "NOT EVALUATED"


def fixture():
    secret = bytes(range(32))
    pre = {
        "start": {"pid": 100, "start_us": 1234, "secret_sha256": hashlib.sha256(secret).hexdigest()},
        "query": {"seq_last": 10, "writer_pid": 101, "writer_start_us": 1235, "reader_pid": 102,
                   "reader_start_us": 1236, "boot_id": "boot", "boottime_us": 99, "cont_ns": 900},
        "files": {"files": {"pre.bin": "prehash", "dirty.bin": "dirtyhash"}, "tree_count": 200, "tree_sha256": "treehash"},
        "arm": {"id": 1, "due_mono_ns": 10_000},
        "mark": {"mono_ns": 5_000},
        "exec_ns": [10] * 20,
        "frozen_ns": 1_000_000_000,
    }
    post = {
        "reveal": {"secret": secret.hex(), "pid": 100, "start_us": 1234, "phase": "before"},
        "query": {"boot_id": "boot", "boottime_us": 99, "cont_ns": 1000},
        "files": copy.deepcopy(pre["files"]),
        "conv": {"seq_last": 300, "seq_sent": 300, "seq_gaps": 0, "seq_repeats": 0, "writer_pid": 101, "writer_start_us": 1235,
                  "reader_pid": 102, "reader_start_us": 1236},
        "timer": {"timers": [{"id": 1, "armed_mono_ns": 1_000, "due_mono_ns": 10_000, "fired": 1,
                              "fired_mono_ns": 11_000}], "tick_max_gap_ns": 10_000_000},
        "exec_ns": [10] * 100,
        "usability": {"ok": True, "detail": "ok"},
        "heartbeat": {"gaps": {0: 10_000_000}, "baseline": {0: 10_000_000}},
        "heartbeat_why": "",
    }
    t_req = 3_000 + 1_000_000_000
    records = [
        {"ev": "mark", "reply": {"mono_ns": 4_000, "real_ns": 40_000}, "host_ns_start": 0, "host_ns_end": 1_000},
        {"ev": "freeze", "host_ns_start": 2_000, "host_ns_end": 3_000},
        {"ev": "restore_end", "host_ns_start": t_req, "host_ns_end": t_req + 1_000},
        {"ev": "query", "reply": {"mono_ns": 6_000, "real_ns": 60_000}, "host_ns_start": t_req + 2_000,
         "host_ns_end": t_req + 3_000},
    ]
    return pre, post, records


def statuses(pre, post, records):
    return {r["id"]: r for r in assertions.evaluate(pre, post, records, assertions.LIMITS)}


class Assertions(unittest.TestCase):
    def rows(self):
        return fixture()

    def test_pass_fixture(self):
        pre, post, records = self.rows()
        rows = statuses(pre, post, records)
        self.assertEqual([r["status"] for r in rows.values()], ["PASS"] * 8)
        self.assertEqual([r["reason"] for r in rows.values()], [None] * 8)

    def test_percentile(self):
        self.assertIsNone(assertions.percentile([], 95))
        self.assertEqual(assertions.percentile([5], 95), 5)
        self.assertEqual(assertions.percentile(list(range(1, 21)), 95), 19)
        self.assertEqual(assertions.percentile(list(range(1, 101)), 50), 50)
        self.assertEqual(assertions.percentile(list(range(1, 101)), 95), 95)

    def changed(self, row_id, change_pre=None, change_post=None, change_records=None):
        pre, post, records = fixture()
        if change_pre:
            change_pre(pre)
        if change_post:
            change_post(post)
        if change_records:
            change_records(records)
        return statuses(pre, post, records)[row_id]

    def test_a1_failures(self):
        cases = [
            lambda p: p["reveal"].update(secret="00" * 32),
            lambda p: p["reveal"].update(pid=101),
            lambda p: p["reveal"].update(start_us=999),
            lambda p: p["reveal"].update(phase="after"),
        ]
        for change in cases:
            with self.subTest(change=change):
                self.assertEqual(self.changed("A1", change_post=change)["status"], "FAIL")

    def test_a2_failures(self):
        cases = [
            lambda p: p["conv"].update(seq_gaps=1),
            lambda p: p["conv"].update(seq_repeats=1),
            lambda p: p["conv"].update(seq_last=10),
            lambda p: p["conv"].update(writer_pid=999),
            lambda p: p["conv"].update(reader_start_us=999),
        ]
        for change in cases:
            with self.subTest(change=change):
                self.assertEqual(self.changed("A2", change_post=change)["status"], "FAIL")


    def test_a2_in_flight_limit(self):
        def over(p):
            p["conv"]["seq_sent"] = p["conv"]["seq_last"] + assertions.A2_IN_FLIGHT_MAX + 1
        def negative(p):
            p["conv"]["seq_sent"] = p["conv"]["seq_last"] - 1
        for change in (over, negative):
            with self.subTest(change=change.__name__):
                row = self.changed("A2", change_post=change)
                self.assertEqual(row["status"], "FAIL")
                self.assertIn("in flight", row["detail"])
        def missing(p):
            p["conv"].pop("seq_sent")
        row = self.changed("A2", change_post=missing)
        self.assertEqual(row["status"], NE)
        self.assertEqual(row["reason"], assertions.REASON_MISSING)

    def test_a3_failures(self):
        cases = [
            lambda p: p["files"]["files"].update(**{"pre.bin": "other"}),
            lambda p: p["files"]["files"].update(**{"dirty.bin": "other"}),
            lambda p: p["files"]["files"].update(**{"post.bin": "post"}),
            lambda p: p["files"].update(tree_sha256="other"),
            lambda p: p["files"].update(tree_count=199),
        ]
        for change in cases:
            with self.subTest(change=change):
                self.assertEqual(self.changed("A3", change_post=change)["status"], "FAIL")

    def test_a4_failures(self):
        def absent(p):
            p["timer"]["timers"] = []
        def zero(p):
            p["timer"]["timers"][0]["fired"] = 0
        def twice(p):
            p["timer"]["timers"][0]["fired"] = 2
        def late(p):
            p["timer"]["timers"][0]["fired_mono_ns"] = 10_000 + assertions.A4_LATE_NS + 1
        def early(p):
            p["timer"]["timers"][0]["fired_mono_ns"] = 9_999
        for change in (absent, zero, twice, late, early):
            with self.subTest(change=change.__name__):
                self.assertEqual(self.changed("A4", change_post=change)["status"], "FAIL")

    def test_a5_failures(self):
        def mono_back(records):
            records[-1]["reply"]["mono_ns"] = 1
        def real_back(records):
            records[-1]["reply"]["real_ns"] = 1
        def tick_gap(p):
            p["timer"]["tick_max_gap_ns"] = assertions.A5_TICK_GAP_NS + 1
        self.assertEqual(self.changed("A5", change_records=mono_back)["status"], "FAIL")
        self.assertEqual(self.changed("A5", change_records=real_back)["status"], "FAIL")
        self.assertEqual(self.changed("A5", change_post=tick_gap)["status"], "FAIL")

    def test_clock_that_ran_on_through_the_frozen_interval_fails_a4_and_a5(self):
        def ran_on(records):
            records[-1]["reply"]["mono_ns"] += 1_000_000_000
        for row_id in ("A4", "A5"):
            with self.subTest(row=row_id):
                row = self.changed(row_id, change_records=ran_on)
                self.assertEqual(row["status"], "FAIL")
        self.assertIn("clock ran on through the frozen interval", self.changed("A5", change_records=ran_on)["detail"])

    def test_frozen_interval_below_tolerance_is_not_evaluated(self):
        def short(p):
            p["frozen_ns"] = 30_000_000
        for row_id in ("A4", "A5"):
            with self.subTest(row=row_id):
                row = self.changed(row_id, change_pre=short)
                self.assertEqual(row["status"], NE)
                self.assertIn("frozen interval below tolerance", row["detail"])
                self.assertEqual(row["reason"], assertions.REASON_FROZEN_SHORT)

    def test_a6_failures(self):
        cases = [
            lambda p: p["query"].update(boot_id="other"),
            lambda p: p["query"].update(boottime_us=100),
            lambda p: p["query"].update(cont_ns=800),
        ]
        for change in cases:
            with self.subTest(change=change):
                self.assertEqual(self.changed("A6", change_post=change)["status"], "FAIL")

    def test_a7_failures_and_not_evaluated(self):
        def gap(p):
            p["heartbeat"]["gaps"][0] = assertions.A7_GAP_NS + 1
        def noisy(p):
            p["heartbeat"]["baseline"][0] = assertions.A7_GAP_NS + 1
        def off(p):
            p["heartbeat"] = None
            p["heartbeat_why"] = "heartbeat off"
        def no_samples(p):
            p["heartbeat"]["gaps"][0] = None
        self.assertEqual(self.changed("A7", change_post=gap)["status"], "FAIL")
        noisy_row = self.changed("A7", change_post=noisy)
        self.assertEqual(noisy_row["status"], NE)
        self.assertTrue(noisy_row["detail"].startswith("HOST NOISY"))
        self.assertEqual(noisy_row["reason"], assertions.REASON_HOST_NOISY)
        off_row = self.changed("A7", change_post=off)
        self.assertEqual(off_row["status"], NE)
        self.assertEqual(off_row["reason"], assertions.REASON_HEARTBEAT_OFF)
        no_samples_row = self.changed("A7", change_post=no_samples)
        self.assertEqual(no_samples_row["status"], NE)
        self.assertEqual(no_samples_row["reason"], assertions.REASON_MISSING)


    def test_a7_missing_baseline_samples_are_not_evaluated(self):
        def missing_baseline(p):
            p["heartbeat"]["baseline"][0] = None
        row = self.changed("A7", change_post=missing_baseline)
        self.assertEqual(row["status"], NE)
        self.assertIn("missing:", row["detail"])
        self.assertEqual(row["reason"], assertions.REASON_MISSING)

    def test_a8_failures_and_not_evaluated(self):
        def slow(p):
            p["exec_ns"] = [assertions.A8_P95_FACTOR * 10 + 1] * 100
        def unusable(p):
            p["usability"] = {"ok": False, "detail": "broken"}
        def no_hook(p):
            p["usability"] = None
        self.assertEqual(self.changed("A8", change_post=slow)["status"], "FAIL")
        self.assertEqual(self.changed("A8", change_post=unusable)["status"], "FAIL")
        no_hook_row = self.changed("A8", change_post=no_hook)
        self.assertEqual(no_hook_row["status"], NE)
        self.assertEqual(no_hook_row["reason"], assertions.REASON_NO_USABILITY_HOOK)
        def missing_ok(p):
            p["usability"] = {}
        missing_ok_row = self.changed("A8", change_post=missing_ok)
        self.assertEqual(missing_ok_row["status"], NE)
        self.assertEqual(missing_ok_row["reason"], assertions.REASON_MISSING)

    def test_a8_min_delta_floor(self):
        def a8_row(pre_ns, post_ns, limits):
            pre, post, records = fixture()
            pre["exec_ns"] = pre_ns
            post["exec_ns"] = post_ns
            rows = {r["id"]: r for r in assertions.evaluate(pre, post, records, limits)}
            return rows["A8"]

        floor_limits = {**assertions.LIMITS, "A8_MIN_DELTA_NS": 50_000_000}
        row = a8_row([400_000] * 100, [900_000] * 100, floor_limits)
        self.assertEqual(row["status"], "PASS")
        self.assertIn("floor 50", row["detail"])
        row = a8_row([10_000_000] * 100, [80_000_000] * 100, floor_limits)
        self.assertEqual(row["status"], "FAIL")
        row = a8_row([400_000] * 100, [900_000] * 100, assertions.LIMITS)
        self.assertEqual(row["status"], "FAIL")
        self.assertNotIn("floor", row["detail"])
        self.assertEqual(assertions.LIMITS["A8_MIN_DELTA_NS"], 0)

    def test_missing_fields_are_not_evaluated(self):
        removals = [
            ("A1", lambda pre, post: post["reveal"].pop("secret")),
            ("A2", lambda pre, post: post["conv"].pop("seq_gaps")),
            ("A3", lambda pre, post: post.pop("files")),
            ("A4", lambda pre, post: post["timer"].pop("timers")),
            ("A5", lambda pre, post: post["timer"].pop("tick_max_gap_ns")),
            ("A6", lambda pre, post: post["query"].pop("boot_id")),
            ("A7", lambda pre, post: post.pop("heartbeat")),
            ("A8", lambda pre, post: post.pop("exec_ns")),
        ]
        for row_id, remove in removals:
            with self.subTest(row=row_id):
                pre, post, records = fixture()
                remove(pre, post)
                row = statuses(pre, post, records)[row_id]
                self.assertEqual(row["status"], NE)
                self.assertIn("missing:", row["detail"])
                self.assertEqual(row["reason"], assertions.REASON_MISSING)

    def test_row_reason_is_checked(self):
        with self.assertRaises(ValueError):
            assertions.row("A1", "name", NE, "missing: x")
        with self.assertRaises(ValueError):
            assertions.row("A1", "name", "PASS", "ok", assertions.REASON_MISSING)


if __name__ == "__main__":
    unittest.main()
