#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Same-moment test driver: checkpoint, mutate, restore and judge eight continuity assertions."""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

import assertions
import backends
import heartbeat as heartbeat_mod
from backends import RunBroken, helper_call

TIMER_MS = 3000                    # the checkpoint must come before the timer fires; arm to freeze is a few round trips
PRE_EXEC_SAMPLES = 20              # enough for a stable pre-checkpoint p95 without dominating the run
POST_EXEC_SAMPLES = 100            # the usability sample count of the design
HEARTBEAT_BASELINE_MS = 2000       # a short baseline that still covers two hundred heartbeat periods
READY_TIMEOUT_S = 30               # the first verified exec may include a channel reopen and a slow restore
CONV_TIMEOUT_S = 10                # 200 one-millisecond messages with scheduling and exec overhead
TIMER_WAIT_S = TIMER_MS / 1000 + 10
HEARTBEAT_READY_TIMEOUT_S = 10     # the heartbeat prints ready once after its baseline; anything longer is broken
FROZEN_MS = 1000                   # held between freeze and restore; far above the 50 ms A4/A5 tolerances

ROW_IDS = [f"A{i}" for i in range(1, 9)]
ROW_NAMES = {
    "A1": "same process, same secret",
    "A2": "conversation continues",
    "A3": "files as at the checkpoint",
    "A4": "timer fires exactly once",
    "A5": "guest time continuous",
    "A6": "same kernel session",
    "A7": "host never stalls",
    "A8": "still usable",
}


class Recorder:
    """records.jsonl plus the in-memory events of each repetition for the pure assertions."""

    def __init__(self, path, backend):
        self.backend = backend
        self.file = open(path, "w")
        self.rep = 0
        self.by_rep = {}

    def event(self, ev, **fields):
        item = {"t": self.backend.host_ns(), "rep": self.rep, "ev": ev, **fields}
        self.file.write(json.dumps(item, separators=(",", ":")) + "\n")
        self.file.flush()
        self.by_rep.setdefault(self.rep, []).append(item)

    def close(self):
        self.file.close()


def _set_text(values):
    return ",".join(sorted(values)) if values else "-"


def _field(reply, cmd, name):
    if name not in reply:
        raise RunBroken(f"helper {cmd}: reply has no {name}")
    return reply[name]


def _poll(backend, g, rec, what, timeout_s, pred, cmd="query", args=(), ok_rcs=(0,), times=None):
    deadline = backend.host_ns() + int(timeout_s * 1_000_000_000)
    polls = 0
    first = last = None
    while True:
        reply = helper_call(backend, g, rec, cmd, *args, ok_rcs=ok_rcs, record=False, times=times)
        polls += 1
        if first is None:
            first = reply
        last = reply
        if pred(reply):
            rec.event("wait", what=what, polls=polls, first=first, last=last)
            return last
        if backend.host_ns() >= deadline:
            rec.event("wait", what=what, polls=polls, first=first, last=last)
            raise RunBroken(f"timeout: {what}")


def _exec_samples(backend, g, rec, phase, count):
    values = []
    for _ in range(count):
        times = []
        helper_call(backend, g, rec, "query", record=False, times=times)
        values.append(times[0][1] - times[0][0])
    rec.event("exec_ns", phase=phase, ns=values)
    return values


def run_rep(backend, out, rep, rec, heartbeat_on, expect_fail, frozen_ms, previous_g=None, *, snaps, limits):
    """One checkpoint/mutate/restore repetition. Returns (verdict entry, guest)."""
    g = None
    hb = None
    hb_started = False
    rows = []
    ready_ns = None
    resumed_ns = None
    try:
        g = backend.start_parent() if rep == 0 else backend.restart(previous_g)
        g.seed = os.urandom(32).hex()

        heartbeat_why = "heartbeat off"
        if heartbeat_on:
            try:
                hb = backend.make_heartbeat(out / f"heartbeat-{rep}.jsonl")
            except NotImplementedError as e:
                heartbeat_why = str(e)
            else:
                hb.start()
                hb_started = True
                try:
                    hb.wait_ready(HEARTBEAT_READY_TIMEOUT_S)
                except TimeoutError as e:
                    raise RunBroken(str(e)) from e

        start_args = ["--seed", g.seed] if backend.seed_helper else []
        start = helper_call(backend, g, rec, "start", *start_args)
        pre_query = helper_call(backend, g, rec, "query")
        for which in ("pre", "dirty", "tree"):
            helper_call(backend, g, rec, "files-write", "--root", g.root, "--which", which, "--seed", g.seed)
        pre_files = helper_call(backend, g, rec, "files-hash", "--root", g.root)
        pre_exec_ns = _exec_samples(backend, g, rec, "pre", PRE_EXEC_SAMPLES)
        arm = helper_call(backend, g, rec, "arm", "--ms", TIMER_MS)
        mark = helper_call(backend, g, rec, "mark")

        t_freeze0 = backend.host_ns()
        snap = backend.freeze(g)
        snaps.append(snap)
        t_freeze1 = backend.host_ns()
        rec.event("freeze", host_ns_start=t_freeze0, host_ns_end=t_freeze1)
        leaves = backend.freeze_leaves_parent
        if leaves == "paused":
            backend.resume_parent(g)
            rec.event("resume_parent", host_ns=backend.host_ns())
        elif leaves == "gone":
            raise RunBroken("freeze leaves no parent: the mutation between freeze and restore needs one")
        elif leaves != "running":
            raise RunBroken(f"backend declares freeze_leaves_parent {leaves!r}")

        helper_call(backend, g, rec, "mutate")
        helper_call(backend, g, rec, "files-mutate", "--root", g.root)
        t_hold0 = backend.host_ns()
        backend.hold(g, frozen_ms * 1_000_000)
        rec.event("hold", frozen_ms=frozen_ms, host_ns_start=t_hold0, host_ns_end=backend.host_ns())

        t_req = backend.host_ns()
        rec.event("restore_request", host_ns=t_req)
        g = backend.restore(snap)
        t_restore_end = backend.host_ns()
        if g.resumed_ns is not None:
            resumed_ns = g.resumed_ns - t_req
        rec.event("restore_end", host_ns_start=t_req, host_ns_end=t_restore_end, token=g.token)

        def ready_ok(reply):
            return bool(reply.get("ok"))

        ready_times = []
        reveal = _poll(backend, g, rec, "ready probe", READY_TIMEOUT_S, ready_ok,
                       cmd="reveal", ok_rcs=(0, 2), times=ready_times)
        try:
            verified = hashlib.sha256(bytes.fromhex(reveal.get("secret", ""))).hexdigest() == _field(start, "start", "secret_sha256")
        except ValueError:
            verified = False
        if verified:
            ready_ns = ready_times[-1][1] - t_req

        post_query = helper_call(backend, g, rec, "query")
        post_files = helper_call(backend, g, rec, "files-hash", "--root", g.root)

        target = _field(post_query, "query", "seq_last") + assertions.A2_MORE_MSGS
        conv = _poll(backend, g, rec, "conversation: 200 more messages", CONV_TIMEOUT_S,
                     lambda q: q.get("seq_last", -1) >= target)

        def timer_done(q):
            timer = next((t for t in q.get("timers", []) if t.get("id") == _field(arm, "arm", "id")), None)
            if timer is None:
                return True
            return q.get("mono_ns", 0) > _field(arm, "arm", "due_mono_ns") + assertions.A4_LATE_NS

        timer = _poll(backend, g, rec, "timer T1", TIMER_WAIT_S, timer_done)

        heartbeat_data = None
        if hb is not None:
            hb.stop()
            hb_started = False
            heartbeat_data = {
                "gaps": heartbeat_mod.max_gaps(out / f"heartbeat-{rep}.jsonl", t_freeze0, t_restore_end, cpus=hb.cpus),
                "baseline": heartbeat_mod.baseline_gaps(out / f"heartbeat-{rep}.jsonl", hb.ready_ns, cpus=hb.cpus),
            }

        post_exec_ns = _exec_samples(backend, g, rec, "post", POST_EXEC_SAMPLES)
        hook = getattr(backend, "usability", None)
        usability = hook(g) if callable(hook) else None

        pre = {"start": start, "query": pre_query, "files": pre_files, "arm": arm, "mark": mark,
               "exec_ns": pre_exec_ns, "frozen_ns": frozen_ms * 1_000_000}
        post = {"reveal": reveal, "query": post_query, "files": post_files, "conv": conv, "timer": timer,
                "exec_ns": post_exec_ns, "usability": usability, "heartbeat": heartbeat_data,
                "heartbeat_why": heartbeat_why}
        rows = assertions.evaluate(pre, post, rec.by_rep.get(rep, []), limits)
        fails = {r["id"] for r in rows if r["status"] == "FAIL"}
        if expect_fail is None:
            rep_exit = 0 if all(r["status"] == "PASS" for r in rows) else 1
        else:
            expected = set(expect_fail)
            undeclared = [r for r in rows if r["status"] == "NOT EVALUATED" and r["reason"] not in assertions.DECLARED_REASONS]
            rep_exit = 0 if fails == expected and not undeclared else 1
            if rep_exit:
                missing = expected - fails
                extra = fails - expected
                if missing or extra:
                    print(f"expected FAIL {_set_text(expected)}; got FAIL {_set_text(fails)} "
                          f"(missing: {_set_text(missing)}, extra: {_set_text(extra)})")
                for r in undeclared:
                    print(f"NOT EVALUATED without a declared reason: {r['id']} ({r['detail']})")
        return {"rep": rep, "exit": rep_exit, "rows": rows, "ready_ns": ready_ns, "resumed_ns": resumed_ns,
                "error": None}, g
    except (Exception, KeyboardInterrupt) as e:
        try:
            e._samemoment_guest = g
        except AttributeError:
            pass
        raise
    finally:
        if hb is not None and hb_started:
            hb.stop()



def print_rep(result):
    print(f"{'id':<2}  {'assertion':<30}  {'status':<13}  detail")
    for r in result["rows"]:
        print(f"{r['id']:<2}  {r['name']:<30}  {r['status']:<13}  {r['detail']}")
    if result["ready_ns"] is None:
        print("child ready  not reached")
    else:
        print(f"child ready ms  {result['ready_ns'] / 1_000_000:.3f}")
    if result["resumed_ns"] is None:
        print("vm resumed ms  not recorded")
    else:
        print(f"vm resumed ms  {result['resumed_ns'] / 1_000_000:.3f}")
    print(f"rep {result['rep']}  exit {result['exit']}")


def run(backend, out, reps=1, expect_fail=None, heartbeat=True, frozen_ms=FROZEN_MS,
        a8_min_delta_ns=assertions.A8_MIN_DELTA_NS):
    """Run repetitions on an already constructed backend; returns the process-style exit code."""
    if frozen_ms * 1_000_000 < assertions.FROZEN_MIN_NS:
        print("frozen interval below tolerance: A4, A5 NOT EVALUATED")
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    limits = {**assertions.LIMITS, "A8_MIN_DELTA_NS": a8_min_delta_ns}
    rec = Recorder(out / "records.jsonl", backend)
    results = []
    current_g = None
    cleanup_errors = []
    exit_code = 0
    interrupted = False
    try:
        for i in range(reps):
            rec.rep = i
            result = None
            snaps = []
            try:
                result, current_g = run_rep(backend, out, i, rec, heartbeat, expect_fail, frozen_ms, current_g,
                                            snaps=snaps, limits=limits)
            except NotImplementedError as e:
                message = str(e)
                print(message)
                result = {"rep": i, "exit": 3, "rows": [], "ready_ns": None, "resumed_ns": None, "error": message}
                current_g = getattr(e, "_samemoment_guest", current_g)
            except RunBroken as e:
                message = str(e)
                print(f"RUN BROKEN: {message}")
                result = {"rep": i, "exit": 4, "rows": [], "ready_ns": None, "resumed_ns": None, "error": message}
                current_g = getattr(e, "_samemoment_guest", current_g)
            except KeyboardInterrupt as e:
                message = "interrupted (KeyboardInterrupt)"
                print(f"RUN BROKEN: {message}")
                result = {"rep": i, "exit": 4, "rows": [], "ready_ns": None, "resumed_ns": None, "error": message}
                current_g = getattr(e, "_samemoment_guest", current_g)
                interrupted = True
            except Exception as e:
                message = f"{type(e).__name__}: {e}"
                print(f"RUN BROKEN: {message}")
                result = {"rep": i, "exit": 4, "rows": [], "ready_ns": None, "resumed_ns": None, "error": message}
                current_g = getattr(e, "_samemoment_guest", current_g)
            for s in snaps:
                try:
                    backend.free(s)
                except Exception as e:
                    cleanup_errors.append(f"free: {type(e).__name__}: {e}")
                    print(f"RUN BROKEN: cleanup: {cleanup_errors[-1]}")
            results.append(result)
            if result["rows"]:
                print_rep(result)
            if result["exit"] == 3 or interrupted:
                break
        if current_g is not None:
            try:
                helper_call(backend, current_g, rec, "stop", ok_rcs=(0, 2), record=False)
            except Exception as e:
                cleanup_errors.append(f"stop: {type(e).__name__}: {e}")
                print(f"RUN BROKEN: cleanup: {cleanup_errors[-1]}")
    finally:
        try:
            backend.close()
        except Exception as e:
            cleanup_errors.append(f"close: {type(e).__name__}: {e}")
            print(f"RUN BROKEN: cleanup: {cleanup_errors[-1]}")
        finally:
            rec.close()
    exits = [r["exit"] for r in results]
    if 3 in exits:
        exit_code = 3
    elif 4 in exits or cleanup_errors:
        exit_code = 4
    elif any(e != 0 for e in exits):
        exit_code = 1
    verdict = {
        "backend": backend.name,
        "control": getattr(backend, "letter", None),
        "expect_fail": sorted(expect_fail) if expect_fail is not None else None,
        "heartbeat": bool(heartbeat),
        "frozen_ms": frozen_ms,
        "exit": exit_code,
        "reps": results,
        "cleanup_errors": cleanup_errors,
    }
    with open(out / "verdict.json", "w") as f:
        json.dump(verdict, f, indent=2)
        f.write("\n")
    return exit_code


def report_dir(path):
    with open(Path(path) / "verdict.json") as f:
        verdict = json.load(f)
    reps = verdict["reps"]
    control = verdict.get("control") or "-"
    print(f"backend {verdict['backend']}  control {control}  reps {len(reps)}  exit {verdict['exit']}")
    print(f"{'id':<2}  {'assertion':<29} {'PASS':>4} {'FAIL':>5} {'NE':>5}  failed reps")
    for row_id in ROW_IDS:
        name = ROW_NAMES[row_id]
        statuses = []
        failed = []
        for rep in reps:
            row = next((r for r in rep.get("rows", []) if r.get("id") == row_id), None)
            if row is not None:
                name = row["name"]
            status = row["status"] if row is not None else "NOT EVALUATED"
            statuses.append(status)
            if status == "FAIL":
                failed.append(str(rep["rep"]))
        print(f"{row_id:<2}  {name:<29} {statuses.count('PASS'):>4} {statuses.count('FAIL'):>5} "
              f"{statuses.count('NOT EVALUATED'):>5}  {','.join(failed) if failed else '-'}")

    def ms_stats(values):
        if not values:
            return "p50=-  p95=-  max=-"
        p50 = assertions.percentile(values, 50) / 1_000_000
        p95 = assertions.percentile(values, 95) / 1_000_000
        high = max(values) / 1_000_000
        return f"p50={p50:.3f}  p95={p95:.3f}  max={high:.3f}"

    ready = [rep["ready_ns"] for rep in reps if rep.get("ready_ns") is not None]
    not_reached = [str(rep["rep"]) for rep in reps if rep.get("ready_ns") is None]
    print(f"child ready ms  n={len(ready)}  {ms_stats(ready)}  not reached: {','.join(not_reached) if not_reached else '-'}")
    resumed = [rep["resumed_ns"] for rep in reps if rep.get("resumed_ns") is not None]
    if resumed:
        missing = [str(rep["rep"]) for rep in reps if rep.get("resumed_ns") is None]
        print(f"vm resumed ms  n={len(resumed)}  {ms_stats(resumed)}  not recorded: {','.join(missing) if missing else '-'}")
    else:
        print("vm resumed ms  not recorded")
    for rep in reps:
        parts = [f"rep {rep['rep']}", f"exit {rep['exit']}"]
        if rep.get("error"):
            parts.append(("RUN BROKEN: " if rep["exit"] == 4 else "") + rep["error"])
        else:
            fails = [r["id"] for r in rep.get("rows", []) if r.get("status") == "FAIL"]
            if fails:
                parts.append("FAIL " + ",".join(fails))
            if rep.get("ready_ns") is None:
                parts.append("ready not reached")
        print("  ".join(parts))
    return 0


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _parser():
    p = Parser(prog="samemoment.py")
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run")
    r.add_argument("--backend", choices=("fake", "fake-xnu", "local", "xnu", "firecracker", "firecracker-xnu", "tart"),
                   required=True)
    r.add_argument("--control", choices=("a", "a2", "b", "c"))
    r.add_argument("--expect-fail")
    r.add_argument("--reps", type=int, default=1)
    r.add_argument("--heartbeat", choices=("on", "off"), default="on")
    r.add_argument("--guestd")
    r.add_argument("--frozen-ms", type=int, default=FROZEN_MS)
    r.add_argument("--a8-min-delta-ms", type=int, default=0)
    r.add_argument("--fc-bin")
    r.add_argument("--fc-kernel")
    r.add_argument("--fc-image")
    r.add_argument("--fc-mem-mib", type=int, default=1024)
    r.add_argument("--fc-vcpus", type=int, default=1)
    r.add_argument("--fc-cpu-template")
    r.add_argument("--fc-work")
    r.add_argument("--tart-bin", default="tart")
    r.add_argument("--tart-base")
    r.add_argument("--tart-exec", choices=("agent", "ssh"), default="agent")
    r.add_argument("--tart-ssh-key")
    r.add_argument("--tart-ssh-user")
    r.add_argument("--tart-guestd", default="/usr/local/bin/samemoment-guestd")
    r.add_argument("--tart-work")
    r.add_argument("--out", required=True)
    q = sub.add_parser("report")
    q.add_argument("dir")
    return p


def _expect(value):
    if value is None:
        return None
    rows = value.split(",") if value else []
    if not rows or any(x not in ROW_IDS for x in rows):
        raise ValueError("--expect-fail names must be A1..A8")
    return rows


def _backend(args):
    if args.backend == "fake":
        return backends.FakeBackend()
    if args.backend in ("firecracker", "firecracker-xnu"):
        missing = [name for name in ("fc_bin", "fc_kernel", "fc_image", "fc_work") if getattr(args, name) is None]
        if missing:
            raise ValueError("missing " + ", ".join("--" + name.replace("_", "-") for name in missing))
        kwargs = {"mem_mib": args.fc_mem_mib, "vcpus": args.fc_vcpus, "cpu_template": args.fc_cpu_template}
        if args.backend == "firecracker-xnu":
            from fc_xnu_backend import FirecrackerXnuBackend as backend_class
            kwargs["guestd_src"] = args.guestd
        else:
            from fc_backend import FirecrackerBackend as backend_class
        return backend_class(args.fc_bin, args.fc_kernel, args.fc_image, args.fc_work, **kwargs)
    if args.backend == "tart":
        missing = [name for name in ("tart_base", "tart_work") if getattr(args, name) is None]
        if missing:
            raise ValueError("missing " + ", ".join("--" + name.replace("_", "-") for name in missing))
        from tart_backend import TartBackend
        return TartBackend(args.tart_bin, args.tart_base, args.tart_work, exec_mode=args.tart_exec,
                           guestd=args.tart_guestd, ssh_key=args.tart_ssh_key, ssh_user=args.tart_ssh_user)
    if args.backend == "fake-xnu":
        return backends.FakeXnuBackend()
    if args.backend == "local":
        if not args.guestd:
            raise ValueError("--guestd is required for the local backend")
        return backends.LocalBackend(args.guestd)
    src = args.guestd or os.path.join(os.path.dirname(os.path.abspath(__file__)), "guest", "samemoment-guestd.c")
    return backends.XnuRunnerdBackend(src)


def main(argv):
    try:
        args = _parser().parse_args(argv)
        if args.command == "report":
            return report_dir(args.dir)
        expect = _expect(args.expect_fail)
        if args.reps < 1:
            raise ValueError("--reps must be at least 1")
        if args.frozen_ms < 0:
            raise ValueError("--frozen-ms must not be negative")
        if args.a8_min_delta_ms < 0:
            raise ValueError("--a8-min-delta-ms must not be negative")
        backend = _backend(args)
        if args.control:
            backend = backends.CONTROLS[args.control](backend)
        return run(backend, args.out, reps=args.reps, expect_fail=expect, heartbeat=args.heartbeat == "on",
                   frozen_ms=args.frozen_ms, a8_min_delta_ns=args.a8_min_delta_ms * 1_000_000)
    except ValueError as e:
        print(f"bad arguments: {e}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
