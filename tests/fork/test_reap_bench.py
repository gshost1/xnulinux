# SPDX-License-Identifier: GPL-2.0-only
"""Compile and validate the paired process-reap benchmark."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(HERE, "reap_bench.c")
READY_LIMIT_NS = 1_000_000_000
DISCARD_LIMIT_NS = 250_000_000


class ReapBench(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory(prefix="reap-bench-")
        cls.addClassCleanup(cls.build.cleanup)
        cls.binary = os.path.join(cls.build.name, "reap_bench")
        cmd = [
            "cc",
            "-std=c11",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            SOURCE,
            "-o",
            cls.binary,
        ]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)
        if result.returncode != 0:
            raise AssertionError(
                "reap_bench compile failed\n"
                f"command: {' '.join(cmd)}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

    def run_bench(self, *args, timeout=30):
        return subprocess.run(
            [self.binary, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )

    def assert_exact_status(self, measurement):
        raw = measurement["status_raw"]
        self.assertIsInstance(raw, int)
        self.assertNotIsInstance(raw, bool)
        if measurement["mode"] == "pidfd":
            self.assertEqual(measurement["status_kind"], "signaled")
            self.assertTrue(os.WIFSIGNALED(raw), measurement)
            self.assertEqual(os.WTERMSIG(raw), signal.SIGKILL)
            self.assertEqual(measurement["signal"], signal.SIGKILL)
            self.assertIsNone(measurement["exit_code"])
        else:
            self.assertEqual(measurement["status_kind"], "exited")
            self.assertTrue(os.WIFEXITED(raw), measurement)
            self.assertEqual(os.WEXITSTATUS(raw), 0)
            self.assertEqual(measurement["exit_code"], 0)
            self.assertIsNone(measurement["signal"])

    def assert_measurement(self, measurement):
        for field in ("pid", "wait_pid"):
            self.assertIsInstance(measurement[field], int)
            self.assertNotIsInstance(measurement[field], bool)
            self.assertGreater(measurement[field], 0)
        self.assertEqual(measurement["wait_pid"], measurement["pid"])
        self.assert_exact_status(measurement)

        times = [
            measurement["spawn_mono_ns"],
            measurement["ready_mono_ns"],
            measurement["request_mono_ns"],
            measurement["wait_mono_ns"],
            measurement["closed_mono_ns"],
        ]
        self.assertTrue(all(isinstance(value, int) and not isinstance(value, bool) for value in times))
        self.assertEqual(times, sorted(times), measurement)
        self.assertEqual(measurement["ready_ns"], times[1] - times[0])
        self.assertEqual(measurement["waitpid_ns"], times[3] - times[2])
        self.assertEqual(measurement["closure_ns"], times[4] - times[3])
        self.assertEqual(measurement["discard_ns"], times[4] - times[2])
        self.assertEqual(
            measurement["discard_ns"],
            measurement["waitpid_ns"] + measurement["closure_ns"],
        )

        self.assertEqual(measurement["memory_mib"], 64)
        self.assertGreaterEqual(measurement["child_rss_kb"], 64 * 1024, measurement)
        self.assertGreater(measurement["parent_rss_kb"], 0)
        self.assertEqual(
            measurement["combined_rss_kb"],
            measurement["child_rss_kb"] + measurement["parent_rss_kb"],
        )
        self.assertLess(measurement["combined_rss_kb"], 128 * 1024, measurement)

        self.assertLess(measurement["ready_ns"], READY_LIMIT_NS, measurement)
        self.assertLess(measurement["discard_ns"], DISCARD_LIMIT_NS, measurement)

    def test_four_paired_reps_prove_exit_memory_and_latency(self):
        result = self.run_bench("--pairs", "4")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stderr, "")
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            self.fail(f"benchmark did not produce valid JSON: {exc}\n{result.stdout}")

        self.assertEqual(report["schema"], 1)
        self.assertEqual(report["pairs"], 4)
        self.assertEqual(report["memory_mib"], 64)
        measurements = report["measurements"]
        self.assertEqual(len(measurements), 8)
        self.assertEqual([measurement["sequence"] for measurement in measurements], list(range(8)))

        expected_modes = []
        for pair in range(4):
            first = "pidfd" if pair % 2 == 0 else "cooperative"
            second = "cooperative" if first == "pidfd" else "pidfd"
            expected_modes.extend((first, second))
        self.assertEqual([measurement["mode"] for measurement in measurements], expected_modes)
        self.assertEqual(
            [measurement["mode"] for measurement in measurements[:4]],
            ["pidfd", "cooperative", "cooperative", "pidfd"],
        )

        for pair in range(4):
            entries = [measurement for measurement in measurements if measurement["pair"] == pair]
            self.assertEqual(len(entries), 2)
            self.assertEqual({measurement["mode"] for measurement in entries}, {"pidfd", "cooperative"})

        for index, measurement in enumerate(measurements):
            with self.subTest(sequence=index, mode=measurement["mode"]):
                self.assert_measurement(measurement)
        for previous, current in zip(measurements, measurements[1:]):
            self.assertGreaterEqual(current["spawn_mono_ns"], previous["closed_mono_ns"])

        summary = report["summary"]
        for mode in ("pidfd", "cooperative"):
            subset = [measurement for measurement in measurements if measurement["mode"] == mode]
            mode_summary = summary[mode]
            self.assertEqual(mode_summary["count"], 4)
            self.assertEqual(mode_summary["max_ready_ns"], max(measurement["ready_ns"] for measurement in subset))
            self.assertEqual(
                mode_summary["max_discard_ns"],
                max(measurement["discard_ns"] for measurement in subset),
            )
            self.assertEqual(
                mode_summary["mean_ready_ns"],
                sum(measurement["ready_ns"] for measurement in subset) // 4,
            )
            self.assertEqual(
                mode_summary["mean_discard_ns"],
                sum(measurement["discard_ns"] for measurement in subset) // 4,
            )
        self.assertEqual(
            summary["max_combined_rss_kb"],
            max(measurement["combined_rss_kb"] for measurement in measurements),
        )
        self.assertLess(summary["max_combined_rss_kb"], 128 * 1024)

        print(
            "reap-bench paired maxima: "
            f"pidfd ready {summary['pidfd']['max_ready_ns'] / 1e6:.3f} ms, "
            f"discard {summary['pidfd']['max_discard_ns'] / 1e6:.3f} ms; "
            f"cooperative ready {summary['cooperative']['max_ready_ns'] / 1e6:.3f} ms, "
            f"discard {summary['cooperative']['max_discard_ns'] / 1e6:.3f} ms; "
            f"max combined RSS {summary['max_combined_rss_kb']} KiB"
        )

    def test_invalid_arguments_are_rejected(self):
        cases = [
            (),
            ("--pairs",),
            ("--pairs", ""),
            ("--pairs", "0"),
            ("--pairs", "-1"),
            ("--pairs", "x"),
            ("--pairs", "33"),
            ("--pairs", "4", "extra"),
            ("--mode", "pidfd"),
        ]
        for args in cases:
            with self.subTest(args=args):
                result = self.run_bench(*args, timeout=5)
                self.assertEqual(result.returncode, 2, result)
                self.assertEqual(result.stdout, "")
                self.assertIn("usage: reap_bench --pairs N", result.stderr)


if __name__ == "__main__":
    unittest.main()
