#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Pinned host heartbeat processes and the gap measurement over their JSON-lines logs."""

import json
import os
import select
import signal
import subprocess
import sys
import time

PERIOD_NS = 10_000_000


def _beat(argv):
    cpu = int(argv[argv.index("--cpu") + 1])
    out = argv[argv.index("--out") + 1]
    ready_after_ms = int(argv[argv.index("--ready-after-ms") + 1])
    os.sched_setaffinity(0, {cpu})

    def term(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, term)
    start = time.monotonic_ns()
    deadline = (start // PERIOD_NS) * PERIOD_NS
    ready = False
    with open(out, "a", buffering=1) as log:
        while True:
            deadline += PERIOD_NS
            remaining = (deadline - time.monotonic_ns()) / 1_000_000_000
            if remaining > 0:
                time.sleep(remaining)
            t = time.monotonic_ns()
            log.write(json.dumps({"cpu": cpu, "t_ns": t, "deadline_ns": deadline, "late_ns": t - deadline},
                                 separators=(",", ":")) + "\n")
            log.flush()
            if not ready and t >= start + ready_after_ms * 1_000_000:
                print("ready", flush=True)
                ready = True


class Heartbeat:
    """One pinned heartbeat process per CPU, merged into one JSON-lines log at stop."""

    def __init__(self, cpus, path, baseline_ms):
        self.cpus = list(cpus)
        self.path = str(path)
        self.baseline_ms = baseline_ms
        self.procs = []
        self.started_ns = None
        self.ready_ns = None

    def start(self):
        self.started_ns = time.monotonic_ns()
        try:
            for cpu in self.cpus:
                out = f"{self.path}.{cpu}"
                with open(out, "w"):
                    pass
                self.procs.append(subprocess.Popen(
                    [sys.executable, os.path.abspath(__file__), "--cpu", str(cpu), "--out", out,
                     "--ready-after-ms", str(self.baseline_ms)],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
        except Exception:
            self.stop()
            raise
        return self

    def wait_ready(self, timeout_s):
        deadline = time.monotonic() + timeout_s
        waiting = {p.stdout.fileno(): p for p in self.procs}
        while waiting:
            left = deadline - time.monotonic()
            if left <= 0:
                p = next(iter(waiting.values()))
                cpu = p.args[p.args.index("--cpu") + 1]
                raise TimeoutError(f"timeout: heartbeat ready on cpu {cpu}")
            ready, _, _ = select.select(list(waiting), [], [], left)
            if not ready:
                p = next(iter(waiting.values()))
                cpu = p.args[p.args.index("--cpu") + 1]
                raise TimeoutError(f"timeout: heartbeat ready on cpu {cpu}")
            for fd in ready:
                p = waiting[fd]
                line = p.stdout.readline()
                if line.strip() == b"ready":
                    del waiting[fd]
                elif not line:
                    cpu = p.args[p.args.index("--cpu") + 1]
                    raise TimeoutError(f"timeout: heartbeat ready on cpu {cpu}")
        self.ready_ns = time.monotonic_ns()
        return self.ready_ns

    def stop(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    p.terminate()
                except ProcessLookupError:
                    pass
        for p in self.procs:
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
            if p.stdout is not None:
                p.stdout.close()
        lines = []
        for cpu in self.cpus:
            per = f"{self.path}.{cpu}"
            try:
                with open(per) as f:
                    lines.extend(f.readlines())
                os.unlink(per)
            except FileNotFoundError:
                pass
        if lines or self.procs:
            with open(self.path, "w") as f:
                f.writelines(lines)
        self.procs = []

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()


def max_gaps(lines_or_path, t0, t1, cpus=None):
    """Per CPU, the largest sample-to-sample gap across [t0, t1], including the straddling samples."""
    if isinstance(lines_or_path, (str, os.PathLike)):
        with open(lines_or_path) as f:
            items = [json.loads(line) for line in f if line.strip()]
    else:
        items = [json.loads(line) if isinstance(line, str) else line for line in lines_or_path]
    by_cpu = {}
    for item in items:
        by_cpu.setdefault(item["cpu"], []).append(item)
    wanted = list(cpus) if cpus is not None else sorted(by_cpu)
    out = {}
    for cpu in wanted:
        samples = sorted((s["t_ns"] for s in by_cpu.get(cpu, [])), key=int)
        before = [t for t in samples if t <= t0]
        after = [t for t in samples if t >= t1]
        if not before or not after:
            out[cpu] = None
            continue
        considered = [before[-1]] + [t for t in samples if t0 < t < t1] + [after[0]]
        if len(considered) < 2:
            out[cpu] = None
        else:
            out[cpu] = max(b - a for a, b in zip(considered, considered[1:]))
    return out


def baseline_gaps(lines_or_path, t1, cpus):
    """Per CPU, the largest gap from that CPU's first sample to t1."""
    if isinstance(lines_or_path, (str, os.PathLike)):
        with open(lines_or_path) as f:
            items = [json.loads(line) for line in f if line.strip()]
    else:
        items = [json.loads(line) if isinstance(line, str) else line for line in lines_or_path]
    out = {}
    for cpu in cpus:
        samples = [item["t_ns"] for item in items if item["cpu"] == cpu]
        first = min(samples) if samples else None
        if first is None or first > t1:
            out[cpu] = None
        else:
            measured = items
            if not any(item["cpu"] == cpu and item["t_ns"] >= t1 for item in items):
                measured = items + [{"cpu": cpu, "t_ns": t1}]
            out[cpu] = max_gaps(measured, first, t1, cpus=[cpu])[cpu]
    return out


def main(argv):
    _beat(argv)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
