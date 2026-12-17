# SPDX-License-Identifier: GPL-2.0-only
"""The eight same-moment assertions as pure functions of the driver's records."""

import hashlib
import math

# design section 1.3: five 10 ms ticks; an exec round trip is about 10 ms p95 on runnerd, plus 1-CPU scheduling
A4_LATE_NS = 50_000_000
A5_TICK_GAP_NS = 50_000_000          # the same five-tick budget as A4
A7_GAP_NS = 20_000_000               # the heartbeat period is 10 ms, so 20 ms is one missed beat
A8_P95_FACTOR = 2
A8_MIN_DELTA_NS = 0
A2_MORE_MSGS = 200
# Linux default pipe size and macOS's large-pipe size, the larger of the two
PIPE_CAPACITY_BYTES = 65536
# one message is (seq, mono_ns), two 64-bit numbers
A2_MSG_BYTES = 16
# a full pipe, plus the record the writer has counted as sent and is blocked writing (seq_sent is published before the
# write), plus one the reader has taken out and not yet counted as seq_last
A2_IN_FLIGHT_MAX = PIPE_CAPACITY_BYTES // A2_MSG_BYTES + 2
# a guest clock that runs on through the frozen interval jumps by that interval; it must clear the A4/A5 tolerance
# with a margin larger than one exec round trip, or A4 and A5 cannot see it
FROZEN_MIN_NS = 2 * max(A4_LATE_NS, A5_TICK_GAP_NS)

LIMITS = {
    "A4_LATE_NS": A4_LATE_NS,
    "A5_TICK_GAP_NS": A5_TICK_GAP_NS,
    "A7_GAP_NS": A7_GAP_NS,
    "A8_P95_FACTOR": A8_P95_FACTOR,
    "A8_MIN_DELTA_NS": A8_MIN_DELTA_NS,
    "A2_MORE_MSGS": A2_MORE_MSGS,
    "PIPE_CAPACITY_BYTES": PIPE_CAPACITY_BYTES,
    "A2_MSG_BYTES": A2_MSG_BYTES,
    "A2_IN_FLIGHT_MAX": A2_IN_FLIGHT_MAX,
    "FROZEN_MIN_NS": FROZEN_MIN_NS,
}

NE = "NOT EVALUATED"
REASON_HEARTBEAT_OFF = "heartbeat-off"
REASON_HOST_NOISY = "host-noisy"
REASON_NO_USABILITY_HOOK = "usability-hook-absent"
REASON_FROZEN_SHORT = "frozen-interval-below-tolerance"
REASON_MISSING = "missing-data"
DECLARED_REASONS = frozenset({REASON_HEARTBEAT_OFF, REASON_HOST_NOISY, REASON_NO_USABILITY_HOOK, REASON_FROZEN_SHORT})
REASONS = DECLARED_REASONS | {REASON_MISSING}


def row(row_id, name, status, detail, reason=None):
    if status == NE and reason not in REASONS:
        raise ValueError(f"NOT EVALUATED row {row_id} has no enumerated reason")
    if status in ("PASS", "FAIL") and reason is not None:
        raise ValueError(f"{status} row {row_id} has a NOT EVALUATED reason")
    return {"id": row_id, "name": name, "status": status, "detail": detail, "reason": reason}


def percentile(values, q):
    """Nearest-rank percentile; None for an empty list."""
    if not values:
        return None
    return sorted(values)[math.ceil(q / 100 * len(values)) - 1]


def _get(obj, path):
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None, path
        cur = cur[part]
    return cur, None


def _need(pre, post, paths):
    for source, path in paths:
        value, missing = _get(pre if source == "pre" else post, path)
        if value is None or missing:
            return None, missing or f"{'pre' if source == 'pre' else 'post'}.{path}"
    return True, None


def _ms(ns):
    return f"{ns / 1_000_000:.3f} ms"


def _frozen_short(pre, limits):
    """The reason A4 and A5 are not evaluated when the frozen interval is too short to show a free-running clock."""
    frozen = pre.get("frozen_ns")
    if frozen is None:
        return "missing: pre.frozen_ns", REASON_MISSING
    if frozen < limits["FROZEN_MIN_NS"]:
        return (f"frozen interval below tolerance ({_ms(frozen)} < {_ms(limits['FROZEN_MIN_NS'])})",
                REASON_FROZEN_SHORT)
    return None, None


def _clock_jump(records):
    """How far the guest's monotonic clock advanced across the checkpoint beyond the host time it can have run:
    from the start of the last exec before the freeze to the end of the freeze, plus from the restore request to the
    end of the first exec after it. A guest frozen through the interval gives at most 0; one whose clock ran on
    through it gives about the frozen interval."""
    records = records or []
    i_f = next((i for i, r in enumerate(records) if r.get("ev") == "freeze"), None)
    i_r = next((i for i, r in enumerate(records) if r.get("ev") == "restore_end"), None)
    if i_f is None or i_r is None:
        return None, "missing: records.freeze or records.restore_end"

    def timed(r, key):
        return isinstance(r.get("reply"), dict) and "mono_ns" in r["reply"] and key in r

    before = [r for r in records[:i_f] if timed(r, "host_ns_start")]
    after = [r for r in records[i_r + 1:] if timed(r, "host_ns_end")]
    if not before or not after:
        return None, "missing: records with mono_ns around the checkpoint"
    b, a, freeze, restore = before[-1], after[0], records[i_f], records[i_r]
    guest = a["reply"]["mono_ns"] - b["reply"]["mono_ns"]
    ran = (freeze["host_ns_end"] - b["host_ns_start"]) + (a["host_ns_end"] - restore["host_ns_start"])
    return {"guest_ns": guest, "ran_ns": ran, "frozen_ns": restore["host_ns_start"] - freeze["host_ns_end"],
            "jump_ns": guest - ran}, None


def a1(pre, post, records, limits):
    need = [("pre", "start.secret_sha256"), ("pre", "start.pid"), ("pre", "start.start_us"),
            ("post", "reveal.secret"), ("post", "reveal.pid"), ("post", "reveal.start_us"),
            ("post", "reveal.phase")]
    ok, missing = _need(pre, post, need)
    if not ok:
        return row("A1", "same process, same secret", NE, f"missing: {missing}", REASON_MISSING)
    start, reveal = pre["start"], post["reveal"]
    failed = []
    try:
        digest = hashlib.sha256(bytes.fromhex(reveal["secret"])).hexdigest()
    except ValueError:
        digest = None
    if digest != start["secret_sha256"]:
        failed.append("secret")
    if reveal["pid"] != start["pid"]:
        failed.append("pid")
    if reveal["start_us"] != start["start_us"]:
        failed.append("start_us")
    if reveal["phase"] != "before":
        failed.append("phase")
    if failed:
        return row("A1", "same process, same secret", "FAIL", "different " + ", ".join(failed))
    return row("A1", "same process, same secret", "PASS", "same secret, pid, start time and phase")


def a2(pre, post, records, limits):
    paths = ["seq_last", "writer_pid", "writer_start_us", "reader_pid", "reader_start_us"]
    need = [("pre", f"query.{p}") for p in paths] + [("post", f"conv.{p}") for p in paths] + [
        ("post", "conv.seq_gaps"), ("post", "conv.seq_repeats"), ("post", "conv.seq_sent")]
    ok, missing = _need(pre, post, need)
    if not ok:
        return row("A2", "conversation continues", NE, f"missing: {missing}", REASON_MISSING)
    before, conv = pre["query"], post["conv"]
    failed = []
    if conv["seq_gaps"] != 0:
        failed.append(f"gaps {conv['seq_gaps']}")
    if conv["seq_repeats"] != 0:
        failed.append(f"repeats {conv['seq_repeats']}")
    in_flight = conv["seq_sent"] - conv["seq_last"]
    if in_flight > limits["A2_IN_FLIGHT_MAX"] or in_flight < 0:
        failed.append(f"in flight {in_flight} (limit {limits['A2_IN_FLIGHT_MAX']})")
    if conv["seq_last"] <= before["seq_last"]:
        failed.append("seq did not advance")
    for p in paths[1:]:
        if conv[p] != before[p]:
            failed.append(p)
    if failed:
        return row("A2", "conversation continues", "FAIL", ", ".join(failed))
    return row("A2", "conversation continues", "PASS", f"seq {before['seq_last']} -> {conv['seq_last']}, no gaps or repeats")


def a3(pre, post, records, limits):
    ok, missing = _need(pre, post, [("pre", "files.files"), ("pre", "files.tree_sha256"), ("pre", "files.tree_count"),
                                    ("post", "files.files"), ("post", "files.tree_sha256"), ("post", "files.tree_count")])
    if not ok:
        return row("A3", "files as at the checkpoint", NE, f"missing: {missing}", REASON_MISSING)
    pf, qf = pre["files"], post["files"]
    failed = []
    if qf["files"].get("pre.bin") != pf["files"].get("pre.bin"):
        failed.append("pre.bin")
    if qf["files"].get("dirty.bin") != pf["files"].get("dirty.bin"):
        failed.append("dirty.bin")
    if "post.bin" in qf["files"]:
        failed.append("post.bin present")
    if qf["tree_sha256"] != pf["tree_sha256"]:
        failed.append("tree sha256")
    if qf["tree_count"] != pf["tree_count"]:
        failed.append("tree count")
    if failed:
        return row("A3", "files as at the checkpoint", "FAIL", ", ".join(failed))
    return row("A3", "files as at the checkpoint", "PASS", "pre.bin, dirty.bin and tree unchanged; post.bin absent")


def a4(pre, post, records, limits):
    ok, missing = _need(pre, post, [("pre", "arm.id"), ("pre", "arm.due_mono_ns"), ("pre", "mark.mono_ns"),
                                    ("post", "timer.timers")])
    if not ok:
        return row("A4", "timer fires exactly once", NE, f"missing: {missing}", REASON_MISSING)
    short, short_reason = _frozen_short(pre, limits)
    if short:
        return row("A4", "timer fires exactly once", NE, short, short_reason)
    timer_id = pre["arm"]["id"]
    timers = post["timer"]["timers"]
    timer = next((t for t in timers if t.get("id") == timer_id), None)
    if timer is None:
        return row("A4", "timer fires exactly once", "FAIL", "timer absent (fired 0)")
    if timer.get("fired") is None:
        return row("A4", "timer fires exactly once", NE, f"missing: post.timer.timers.{timer_id}.fired", REASON_MISSING)
    if timer["fired"] != 1:
        return row("A4", "timer fires exactly once", "FAIL", f"fired {timer['fired']} times")
    if pre["arm"]["due_mono_ns"] > pre["mark"]["mono_ns"]:
        if timer.get("fired_mono_ns") is None:
            return row("A4", "timer fires exactly once", NE, f"missing: post.timer.timers.{timer_id}.fired_mono_ns", REASON_MISSING)
        jump, missing = _clock_jump(records)
        if jump is None:
            return row("A4", "timer fires exactly once", NE, missing, REASON_MISSING)
        # judged on continued time: a guest clock that ran on through the frozen interval fires the timer early
        delta = timer["fired_mono_ns"] - pre["arm"]["due_mono_ns"] - max(jump["jump_ns"], 0)
        if delta < 0:
            return row("A4", "timer fires exactly once", "FAIL", f"early by {_ms(-delta)}")
        if delta > limits["A4_LATE_NS"]:
            return row("A4", "timer fires exactly once", "FAIL", f"late by {_ms(delta)}")
    return row("A4", "timer fires exactly once", "PASS", "fired once")


def a5(pre, post, records, limits):
    short, short_reason = _frozen_short(pre, limits)
    if short:
        return row("A5", "guest time continuous", NE, short, short_reason)
    if post.get("timer", {}).get("tick_max_gap_ns") is None:
        return row("A5", "guest time continuous", NE, "missing: post.timer.tick_max_gap_ns", REASON_MISSING)
    restore_indexes = [i for i, r in enumerate(records or []) if r.get("ev") in ("restore", "restore_end")]
    if not restore_indexes:
        return row("A5", "guest time continuous", NE, "missing: records.restore_end", REASON_MISSING)
    after = [r for r in (records or [])[restore_indexes[-1] + 1:] if isinstance(r.get("reply"), dict) and "mono_ns" in r["reply"]]
    if not after:
        return row("A5", "guest time continuous", NE, "missing: records after restore.mono_ns", REASON_MISSING)
    failed = []
    for key in ("mono_ns", "real_ns"):
        last = None
        for r in records or []:
            reply = r.get("reply")
            if not isinstance(reply, dict) or key not in reply:
                continue
            value = reply[key]
            if last is not None and value < last:
                failed.append(f"{key} went backwards")
                break
            last = value
    gap = post["timer"]["tick_max_gap_ns"]
    if gap > limits["A5_TICK_GAP_NS"]:
        failed.append(f"tick gap {_ms(gap)}")
    jump, missing = _clock_jump(records)
    if jump is None:
        return row("A5", "guest time continuous", NE, missing, REASON_MISSING)
    across = (f"guest +{_ms(jump['guest_ns'])} across a {_ms(jump['frozen_ns'])} frozen interval "
              f"(host time it can have run {_ms(jump['ran_ns'])})")
    if jump["jump_ns"] > limits["A5_TICK_GAP_NS"]:
        failed.append("clock ran on through the frozen interval: " + across)
    if failed:
        return row("A5", "guest time continuous", "FAIL", ", ".join(failed))
    return row("A5", "guest time continuous", "PASS", f"monotonic and realtime monotone; tick gap {_ms(gap)}; {across}")


def a6(pre, post, records, limits):
    ok, missing = _need(pre, post, [("pre", "query.boot_id"), ("pre", "query.boottime_us"), ("pre", "query.cont_ns"),
                                    ("post", "query.boot_id"), ("post", "query.boottime_us"), ("post", "query.cont_ns")])
    if not ok:
        return row("A6", "same kernel session", NE, f"missing: {missing}", REASON_MISSING)
    before, after = pre["query"], post["query"]
    failed = []
    if after["boot_id"] != before["boot_id"]:
        failed.append("boot_id")
    if after["boottime_us"] != before["boottime_us"]:
        failed.append("boottime_us")
    if after["cont_ns"] < before["cont_ns"]:
        failed.append("cont_ns went backwards")
    if failed:
        return row("A6", "same kernel session", "FAIL", ", ".join(failed))
    return row("A6", "same kernel session", "PASS", "same boot id and boot time")


def a7(pre, post, records, limits):
    if "heartbeat" not in post:
        return row("A7", "host never stalls", NE, "missing: post.heartbeat", REASON_MISSING)
    heartbeat = post["heartbeat"]
    if heartbeat is None:
        why = post.get("heartbeat_why") or "heartbeat unavailable"
        reason = REASON_HEARTBEAT_OFF if why == "heartbeat off" else REASON_MISSING
        return row("A7", "host never stalls", NE, why, reason)
    if not isinstance(heartbeat.get("gaps"), dict) or not isinstance(heartbeat.get("baseline"), dict):
        return row("A7", "host never stalls", NE, "missing: post.heartbeat.gaps", REASON_MISSING)
    for cpu, gap in heartbeat["baseline"].items():
        if gap is None:
            return row("A7", "host never stalls", NE, f"missing: baseline samples on cpu {cpu}", REASON_MISSING)
        if gap > limits["A7_GAP_NS"]:
            return row("A7", "host never stalls", NE, f"HOST NOISY: cpu {cpu} baseline gap {_ms(gap)}", REASON_HOST_NOISY)
    missing = [cpu for cpu, gap in heartbeat["gaps"].items() if gap is None]
    if missing:
        return row("A7", "host never stalls", NE, "no samples around the window on cpu " + ",".join(map(str, missing)), REASON_MISSING)
    for cpu, gap in heartbeat["gaps"].items():
        if gap > limits["A7_GAP_NS"]:
            return row("A7", "host never stalls", "FAIL", f"cpu {cpu} gap {_ms(gap)}")
    return row("A7", "host never stalls", "PASS", "every heartbeat gap within 20 ms")


def a8(pre, post, records, limits):
    if not pre.get("exec_ns") or not post.get("exec_ns"):
        which = "pre.exec_ns" if not pre.get("exec_ns") else "post.exec_ns"
        return row("A8", "still usable", NE, f"missing: {which}", REASON_MISSING)
    if "usability" not in post:
        return row("A8", "still usable", NE, "missing: post.usability", REASON_MISSING)
    p95_pre = percentile(pre["exec_ns"], 95)
    p95_post = percentile(post["exec_ns"], 95)
    detail = f"exec p95 {_ms(p95_pre)} -> {_ms(p95_post)}"
    floor = limits["A8_MIN_DELTA_NS"]
    if floor:
        detail += f" (floor {_ms(floor)})"
    failed = False
    parts_ne = []
    if p95_post > limits["A8_P95_FACTOR"] * p95_pre and p95_post - p95_pre > floor:
        failed = True
        detail += f" (over {limits['A8_P95_FACTOR']}x)"
    usability = post["usability"]
    if usability is None:
        parts_ne.append(("usability hook absent", REASON_NO_USABILITY_HOOK))
    elif not isinstance(usability, dict) or "ok" not in usability:
        parts_ne.append(("missing: post.usability.ok", REASON_MISSING))
    elif not usability["ok"]:
        failed = True
        detail += "; usability: " + usability.get("detail", "not usable")
    else:
        detail += "; usability ok"
    if failed:
        return row("A8", "still usable", "FAIL", detail)
    if parts_ne:
        return row("A8", "still usable", NE, detail + "; " + "; ".join(part for part, _ in parts_ne), parts_ne[0][1])
    return row("A8", "still usable", "PASS", detail)


ROWS = [a1, a2, a3, a4, a5, a6, a7, a8]


def evaluate(pre, post, records, limits=None):
    """The eight assertion rows for one repetition."""
    limits = limits or LIMITS
    return [fn(pre, post, records, limits) for fn in ROWS]
