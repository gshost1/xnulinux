# SPDX-License-Identifier: GPL-2.0-only
"""Backend interface for the same-moment driver, with fake, local, xnu-runnerd and control backends."""

from __future__ import annotations

import copy
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass

@dataclass
class ExecResult:
    rc: int
    out: bytes
    err: bytes
    host_ns_start: int
    host_ns_end: int


@dataclass
class Guest:
    guestd: str
    dir: str
    root: str
    seed: str | None = None
    handle: object = None
    token: str | None = None
    resumed_ns: int | None = None


@dataclass
class Snap:
    guest: Guest
    host_ns: int
    state: object = None


class RunBroken(Exception):
    pass


def _ni(op):
    raise NotImplementedError(f"NOT IMPLEMENTED: {op}")


class Backend:
    restart_reboots: bool
    # "paused": freeze leaves the parent paused with the snapshot complete; the driver resumes it before mutating.
    # "running": the parent keeps running; "gone": there is no parent after freeze.
    freeze_leaves_parent: str

    # The slowest command is files-write of 1 MiB with fsync; 60 s without a reply means the helper hangs.
    EXEC_TIMEOUT_S = 60
    # A full snapshot writes all guest memory; 4 GiB took 36 s on a busy laptop SSD.
    FREEZE_TIMEOUT_S = 300
    # Measured restore-to-ready is under 0.2 s; a minute means hung.
    RESTORE_TIMEOUT_S = 60
    # n restores run at once.
    FORK_TIMEOUT_S = 120
    # Kill to reaped measured under 40 ms.
    DISCARD_TIMEOUT_S = 30
    name = "?"
    seed_helper = False
    usability = None

    def start_parent(self) -> Guest:
        _ni("start_parent")

    def exec(self, g, argv, stdin=b"") -> ExecResult:
        _ni("exec")

    def restart(self, g) -> Guest:
        _ni("restart")

    def new_boot(self, g) -> None:
        _ni("new_boot")

    def freeze(self, g) -> Snap:
        """Return a complete snapshot and leave the parent as freeze_leaves_parent says; RunBroken after FREEZE_TIMEOUT_S."""
        _ni("freeze")

    def resume_parent(self, g) -> None:
        _ni("resume_parent")

    def restore(self, snap) -> Guest:
        """Return when exec reaches the restored guest; its first exec hands in its unique token; RunBroken after RESTORE_TIMEOUT_S."""
        _ni("restore")

    def fork(self, snap, n):
        """Return when exec reaches each restored guest; each first exec hands in its unique token; RunBroken after FORK_TIMEOUT_S."""
        _ni("fork")

    def discard(self, g) -> None:
        """Return when the guest's memory is given back; RunBroken after DISCARD_TIMEOUT_S."""
        _ni("discard")

    def free(self, snap) -> None:
        """Release the snapshot's files and memory; the driver frees every snapshot it takes, even after a break."""
        _ni("free")

    def mem_report(self, g=None):
        _ni("mem_report")

    def host_cpus(self) -> list[int]:
        _ni("host_cpus")

    def host_ns(self) -> int:
        return time.monotonic_ns()

    def hold(self, g, ns) -> None:
        """The driver's frozen interval: ns of host monotonic time pass before the restore."""
        deadline = self.host_ns() + ns
        while (left := deadline - self.host_ns()) > 0:
            time.sleep(left / 1_000_000_000)

    def make_heartbeat(self, path):
        import heartbeat
        from samemoment import HEARTBEAT_BASELINE_MS
        return heartbeat.Heartbeat(self.host_cpus(), path, HEARTBEAT_BASELINE_MS)

    def close(self) -> None:
        pass


def _record(recorder, ev, **fields):
    if recorder is not None:
        recorder.event(ev, **fields)


def helper_call(backend, g, rec, cmd, *args, ok_rcs=(0,), record=True, times=None):
    """One contract command through the backend, checked as exactly one JSON reply line."""
    argv = [g.guestd, cmd, "--dir", g.dir, *map(str, args)]
    r = backend.exec(g, argv)
    if times is not None:
        times.append((r.host_ns_start, r.host_ns_end))
    raw = r.out
    lines = raw.splitlines()
    if len(lines) != 1 or not raw.endswith(b"\n"):
        raise RunBroken(f"helper {cmd}: stdout is not exactly one JSON line: {raw[:200]!r}")
    try:
        reply = json.loads(lines[0])
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise RunBroken(f"helper {cmd}: invalid JSON: {raw[:200]!r}") from e
    if not isinstance(reply, dict):
        raise RunBroken(f"helper {cmd}: reply is not an object: {raw[:200]!r}")
    if bool(reply.get("ok")) != (r.rc == 0):
        raise RunBroken(f"helper {cmd}: ok does not match rc {r.rc}: {raw[:200]!r}")
    if r.rc not in ok_rcs:
        raise RunBroken(f"helper {cmd}: {reply.get('error', 'error')} (rc {r.rc})")
    if record:
        _record(rec, cmd, argv=argv[1:], rc=r.rc, reply=reply,
                host_ns_start=r.host_ns_start, host_ns_end=r.host_ns_end)
    return reply


class ScriptedHeartbeat:
    """The fake backend's heartbeat: a deterministic 10 ms grid on the scripted host clock."""

    def __init__(self, backend, path, cpus):
        self.backend = backend
        self.path = str(path)
        self.cpus = list(cpus)
        self.started_ns = None
        self.ready_ns = None

    def start(self):
        self.started_ns = self.backend.host_ns()
        return self

    def wait_ready(self, timeout_s=None):
        from samemoment import HEARTBEAT_BASELINE_MS
        self.backend._host += HEARTBEAT_BASELINE_MS * 1_000_000
        self.ready_ns = self.backend.host_ns()
        return self.ready_ns

    def stop(self):
        end = self.backend.host_ns() + 20_000_000
        gap = self.backend._heartbeat_gap
        lines = []
        noise = None
        if "baseline_noise" in self.backend.defects:
            noise = (self.started_ns + 500_000_000, self.started_ns + 600_000_000)
        for cpu in self.cpus:
            t = (self.started_ns // 10_000_000) * 10_000_000 + 10_000_000
            while t <= end:
                inside = (gap is not None and gap[0] < t < gap[1]) or (noise is not None and noise[0] < t < noise[1])
                if not inside:
                    lines.append(json.dumps({"cpu": cpu, "t_ns": t, "deadline_ns": t, "late_ns": 0},
                                            separators=(",", ":")) + "\n")
                t += 10_000_000
        with open(self.path, "w") as f:
            f.writelines(lines)


class FakeBackend(Backend):
    """A deterministic in-Python guest model; every exec is one scripted millisecond."""

    name = "fake"
    restart_reboots = False  # restart keeps the scripted clocks and boot id
    freeze_leaves_parent = "paused"

    def __init__(self, defects=()):
        known = {"secret_lost", "pid_changed", "pipe_gap", "timer_twice", "timer_lost", "time_jump", "time_back",
                 "boot_id", "post_kept", "dirty_stale", "heartbeat_gap", "baseline_noise", "timer_refire",
                 "freeze_hangs", "restore_hangs"}
        unknown = set(defects) - known
        if unknown:
            raise ValueError("unknown defect: " + ",".join(sorted(unknown)))
        self.defects = set(defects)
        self._host = 1_000_000_000_000
        self._draws = 0
        self._heartbeat_gap = None
        self._held = 0
        self._paused = set()
        self._discarded = set()
        self.snaps_taken = 0
        self.snaps_freed = 0
        self._tokens = 0

    def host_ns(self):
        return self._host

    def host_cpus(self):
        return [0]

    def hold(self, g, ns):
        self._host += ns
        self._held += ns
        self._advance(g.handle, ns)

    def usability(self, g):
        return {"ok": True, "detail": "fake"}

    def make_heartbeat(self, path):
        return ScriptedHeartbeat(self, path, self.host_cpus())

    def _new_state(self, keep=None):
        state = {
            "mono_ns": 100_000_000_000,
            "cont_ns": 100_000_000_000,
            "real_ns": 1_700_000_000_000_000_000,
            "boot_id": "fake-boot-0",
            "boottime_us": 1_700_000_000_000_000,
            "next_pid": 100,
            "daemon": None,
            "files": {},
        }
        if keep:
            for key in ("mono_ns", "cont_ns", "real_ns", "boot_id", "boottime_us", "next_pid"):
                state[key] = keep[key]
        return state

    def start_parent(self):
        state = self._new_state()
        return Guest("samemoment-guestd", "/tmp/samemoment/dir", "/tmp/samemoment/root", handle=state)

    def restart(self, g):
        state = self._new_state(g.handle)
        return Guest(g.guestd, g.dir, g.root, handle=state)

    def new_boot(self, g):
        g.handle["boottime_us"] += 1_000_000
        g.handle["boot_id"] = f"fake-boot-{g.handle['boottime_us']}"

    def _draw(self, what):
        self._draws += 1
        return hashlib.sha256(what + self._draws.to_bytes(8, "big")).digest()

    def _token(self):
        self._tokens += 1
        return f"fake-token-{self._tokens}"

    def _advance(self, state, delta):
        state["mono_ns"] += delta
        state["cont_ns"] += delta
        state["real_ns"] += delta
        d = state.get("daemon")
        if not d:
            return
        d["seq_elapsed_ns"] += delta
        seq = d["seq_elapsed_ns"] // d["msg_ns"]
        d["seq_sent"] = seq
        d["seq_last"] = seq
        tick = 10_000_000
        while d["last_tick_mono"] + tick <= state["mono_ns"]:
            new_tick = d["last_tick_mono"] + tick
            gap = new_tick - d["last_tick_mono"]
            d["tick_count"] += 1
            d["tick_max_gap_ns"] = max(d["tick_max_gap_ns"], gap)
            d["last_tick_mono"] = new_tick
        for timer in d["timers"]:
            if timer["fired"] == 0 and state["mono_ns"] >= timer["due_mono_ns"]:
                timer["fired"] = 2 if timer.pop("double", False) else 1
                timer["fired_mono_ns"] = state["mono_ns"]
                if timer.pop("refire", False):
                    timer["refire_due_mono_ns"] = state["mono_ns"] + 20_000_000
            elif timer["fired"] == 1 and state["mono_ns"] >= timer.get("refire_due_mono_ns", 2**63):
                timer["fired"] = 2
                timer["second_fired_mono_ns"] = state["mono_ns"]

    def _opts(self, argv):
        out = {}
        i = 4
        while i < len(argv):
            if not argv[i].startswith("--"):
                raise ValueError(f"unexpected argument {argv[i]}")
            key = argv[i][2:]
            if i + 1 >= len(argv):
                raise ValueError(f"missing value for {argv[i]}")
            out[key] = argv[i + 1]
            i += 2
        return out

    def _reply(self, ok, rc, **fields):
        return rc, (json.dumps({"ok": ok, **fields}, separators=(",", ":")) + "\n").encode()

    def _no_daemon(self):
        return self._reply(False, 2, error="no daemon")

    def _file_hash(self, seed, name):
        return hashlib.sha256(bytes.fromhex(seed) + name.encode()).hexdigest()

    def _tree_hash(self, files):
        lines = []
        for name in sorted(n for n in files if n.startswith("tree/")):
            lines.append(name[5:].encode() + b"\0" + files[name].encode() + b"\n")
        return hashlib.sha256(b"".join(lines)).hexdigest()

    def _files_write(self, state, opts):
        seed = opts.get("seed", "00" * 32)
        which = opts.get("which")
        files = state["files"]
        if which == "pre":
            files["pre.bin"] = self._file_hash(seed, "pre.bin")
            written, size = 1, 1 << 20
        elif which == "dirty":
            files["dirty.bin"] = self._file_hash(seed, "dirty.bin")
            written, size = 1, 64 << 10
        elif which == "post":
            files["post.bin"] = self._file_hash(seed, "post.bin")
            written, size = 1, 64 << 10
        elif which == "tree":
            for i in range(200):
                name = f"tree/f{i:03d}"
                files[name] = self._file_hash(seed, name)
            written, size = 200, 200 * 1024
        else:
            return self._reply(False, 1, error=f"unknown files-write kind {which}")
        return self._reply(True, 0, written=written, bytes=size)

    def _files_hash(self, state):
        files = state["files"]
        visible = {name: files[name] for name in ("pre.bin", "dirty.bin", "post.bin") if name in files}
        tree_count = sum(1 for name in files if name.startswith("tree/"))
        return self._reply(True, 0, files=visible, tree_count=tree_count, tree_sha256=self._tree_hash(files))

    def _command(self, state, argv):
        if len(argv) < 4 or argv[2] != "--dir":
            return self._reply(False, 1, error="bad command line")
        cmd = argv[1]
        try:
            opts = self._opts(argv)
        except ValueError as e:
            return self._reply(False, 1, error=str(e))
        if cmd == "files-write":
            return self._files_write(state, opts)
        if cmd == "files-hash":
            return self._files_hash(state)
        if cmd == "files-mutate":
            files = state["files"]
            changed = []
            if "pre.bin" in files:
                files["pre.bin"] = hashlib.sha256(b"mutated" + files["pre.bin"].encode()).hexdigest()
                changed.append("pre.bin")
            if "tree/f007" in files:
                del files["tree/f007"]
                changed.append("tree/f007")
            if "post.bin" not in files:
                files["post.bin"] = self._file_hash("00" * 32, "post.bin")
                changed.append("post.bin")
            return self._reply(True, 0, changed=changed)

        d = state["daemon"]
        if cmd == "start":
            if d is not None:
                return self._reply(False, 1, error="daemon already running")
            seed = opts.get("seed")
            if seed is None:
                secret = self._draw(b"fake-secret")
                nonce = self._draw(b"fake-nonce")[:16]
            else:
                secret = hashlib.sha256(b"secret" + bytes.fromhex(seed)).digest()
                nonce = hashlib.sha256(b"nonce" + bytes.fromhex(seed)).digest()[:16]
            pid = state["next_pid"]
            state["next_pid"] += 3
            base_us = state["mono_ns"] // 1000
            d = {
                "pid": pid,
                "start_us": base_us + pid,
                "writer_pid": pid + 1,
                "writer_start_us": base_us + pid + 1,
                "reader_pid": pid + 2,
                "reader_start_us": base_us + pid + 2,
                "secret": secret,
                "nonce": nonce.hex(),
                "phase": "before",
                "seq_sent": 0,
                "seq_last": 0,
                "seq_elapsed_ns": 0,
                "msg_ns": int(opts.get("msg-us", 1000)) * 1000,
                "seq_gaps": 0,
                "seq_repeats": 0,
                "tick_count": 0,
                "last_tick_mono": state["mono_ns"],
                "tick_max_gap_ns": 0,
                "timers": [],
                "next_timer_id": 1,
                "arena_sha256": hashlib.sha256(b"fake-arena").hexdigest(),
                "start_mono_ns": state["mono_ns"],
            }
            state["daemon"] = d
            return self._reply(True, 0, pid=d["pid"], start_us=d["start_us"], writer_pid=d["writer_pid"],
                               writer_start_us=d["writer_start_us"], reader_pid=d["reader_pid"],
                               reader_start_us=d["reader_start_us"],
                               secret_sha256=hashlib.sha256(secret).hexdigest(), nonce=d["nonce"])
        if d is None:
            return self._no_daemon()

        if cmd == "query":
            timers = copy.deepcopy(d["timers"])
            return self._reply(True, 0, pid=d["pid"], start_us=d["start_us"], writer_pid=d["writer_pid"],
                               writer_start_us=d["writer_start_us"], reader_pid=d["reader_pid"],
                               reader_start_us=d["reader_start_us"], phase=d["phase"],
                               secret_sha256=hashlib.sha256(d["secret"]).hexdigest(), nonce=d["nonce"],
                               seq_sent=d["seq_sent"], seq_last=d["seq_last"], seq_gaps=d["seq_gaps"],
                               seq_repeats=d["seq_repeats"], tick_count=d["tick_count"],
                               tick_max_gap_ns=d["tick_max_gap_ns"], mono_ns=state["mono_ns"],
                               cont_ns=state["cont_ns"], real_ns=state["real_ns"], boot_id=state["boot_id"],
                               boottime_us=state["boottime_us"], timers=timers, arena_sha256=d["arena_sha256"])
        if cmd == "reveal":
            return self._reply(True, 0, secret=d["secret"].hex(), pid=d["pid"], start_us=d["start_us"],
                               phase=d["phase"])
        if cmd == "mutate":
            d["phase"] = "after"
            d["secret"] = self._draw(b"fake-mutated-secret")
            return self._reply(True, 0, phase=d["phase"], secret_sha256=hashlib.sha256(d["secret"]).hexdigest())
        if cmd == "arm":
            ms = int(opts.get("ms", "0"))
            timer = {"id": d["next_timer_id"], "armed_mono_ns": state["mono_ns"],
                     "due_mono_ns": state["mono_ns"] + ms * 1_000_000, "fired": 0, "fired_mono_ns": 0}
            d["next_timer_id"] += 1
            d["timers"].append(timer)
            return self._reply(True, 0, id=timer["id"], armed_mono_ns=timer["armed_mono_ns"],
                               due_mono_ns=timer["due_mono_ns"])
        if cmd == "mark":
            d["tick_max_gap_ns"] = 0
            return self._reply(True, 0, mono_ns=state["mono_ns"])
        if cmd == "poke":
            d["arena_sha256"] = hashlib.sha256((d["arena_sha256"] + opts.get("value", "")).encode()).hexdigest()
            return self._reply(True, 0, arena_sha256=d["arena_sha256"])
        if cmd == "peek":
            return self._reply(True, 0, value=(b"\0" * int(opts.get("len", "1"))).hex())
        if cmd == "rand":
            return self._reply(True, 0, value=self._draw(b"fake-rand")[:int(opts.get("bytes", "1"))].hex())
        if cmd == "stop":
            state["daemon"] = None
            return self._reply(True, 0)
        return self._reply(False, 1, error=f"unknown command {cmd}")

    def exec(self, g, argv, stdin=b""):
        if id(g) in self._paused:
            raise RunBroken("fake: exec on a paused guest")
        if id(g) in self._discarded:
            raise RunBroken("fake: exec on a discarded guest")
        if g.token is not None and "token_seen" not in g.handle:
            g.handle["token_seen"] = g.token
        start = self._host
        self._host += 1_000_000
        self._advance(g.handle, 1_000_000)
        try:
            rc, out = self._command(g.handle, argv)
        except (ValueError, KeyError) as e:
            rc, out = self._reply(False, 1, error=str(e))
        return ExecResult(rc, out, b"", start, self._host)

    def freeze(self, g):
        if "freeze_hangs" in self.defects:
            self._host += int(self.FREEZE_TIMEOUT_S * 1e9)
            raise RunBroken(f"timeout: freeze did not finish within {self.FREEZE_TIMEOUT_S} s")
        first = self._host
        self._held = 0
        if "heartbeat_gap" in self.defects:
            self._host += 100_000_000
            self._heartbeat_gap = (first, self._host)
        self._paused.add(id(g))
        self.snaps_taken += 1
        return Snap(guest=g, host_ns=self._host, state=copy.deepcopy(g.handle))

    def resume_parent(self, g):
        self._paused.discard(id(g))

    def restore(self, snap):
        if "restore_hangs" in self.defects:
            self._host += int(self.RESTORE_TIMEOUT_S * 1e9)
            raise RunBroken(f"timeout: restore did not finish within {self.RESTORE_TIMEOUT_S} s")
        live = copy.deepcopy(snap.guest.handle)
        elapsed = self._held
        state = copy.deepcopy(snap.state)
        state.pop("token_seen", None)
        snap.guest.handle = state
        self._paused.discard(id(snap.guest))
        snap.guest.token = self._token()
        d = state.get("daemon")
        if "secret_lost" in self.defects and d:
            d["secret"] = self._draw(b"fake-secret")
        if "pid_changed" in self.defects and d:
            d["pid"] = state["next_pid"]
            d["start_us"] += state["next_pid"]
            state["next_pid"] += 1
        if "pipe_gap" in self.defects and d:
            d["seq_gaps"] += 1
        if "timer_twice" in self.defects and d:
            for timer in d["timers"]:
                if timer["fired"] == 0:
                    timer["double"] = True
        if "timer_refire" in self.defects and d:
            for timer in d["timers"]:
                if timer["fired"] == 0:
                    timer["refire"] = True
        if "timer_lost" in self.defects and d:
            d["timers"] = []
        if "time_jump" in self.defects:
            state["mono_ns"] += elapsed
            if d:
                d["tick_max_gap_ns"] = max(d["tick_max_gap_ns"], elapsed)
        if "time_back" in self.defects:
            state["mono_ns"] -= 1_000_000_000
        if "boot_id" in self.defects:
            state["boot_id"] = "fake-boot-other"
            state["boottime_us"] += 1_000_000
        if "post_kept" in self.defects and "post.bin" in live["files"]:
            state["files"]["post.bin"] = live["files"]["post.bin"]
        if "dirty_stale" in self.defects:
            state["files"]["dirty.bin"] = hashlib.sha256(b"stale").hexdigest()
        snap.guest.resumed_ns = self._host
        return snap.guest

    def fork(self, snap, n):
        kids = []
        for _ in range(n):
            handle = copy.deepcopy(snap.state)
            handle.pop("token_seen", None)
            kids.append(Guest(snap.guest.guestd, snap.guest.dir, snap.guest.root, seed=snap.guest.seed,
                              handle=handle, token=self._token(), resumed_ns=self._host))
        return kids

    def discard(self, g):
        self._discarded.add(id(g))

    def free(self, snap):
        if snap.state is None:
            raise RunBroken("fake: snapshot freed twice")
        snap.state = None
        self.snaps_freed += 1


class FakeXnuBackend(FakeBackend):
    name = "fake-xnu"

    def freeze(self, g):
        _ni("freeze")

    def restore(self, snap):
        _ni("restore")


class LocalBackend(Backend):
    """The helper run as ordinary Linux processes on this machine; there is no checkpoint."""

    name = "local"
    restart_reboots = False  # the helper restarts, the host stays booted

    def __init__(self, guestd):
        self.guestd = os.path.abspath(guestd)
        self.tmp = None
        self.guest = None

    def start_parent(self):
        self.tmp = tempfile.mkdtemp(prefix="samemoment-")
        os.mkdir(os.path.join(self.tmp, "dir"))
        os.mkdir(os.path.join(self.tmp, "root"))
        boot = os.path.join(self.tmp, "boot_id")
        with open(boot, "w") as f:
            f.write(str(uuid.uuid4()))
        self.guest = Guest(self.guestd, os.path.join(self.tmp, "dir"), os.path.join(self.tmp, "root"),
                           handle={"tmp": self.tmp, "boot": boot})
        return self.guest

    def exec(self, g, argv, stdin=b""):
        env = dict(os.environ)
        env["SAMEMOMENT_BOOT_ID_FILE"] = g.handle["boot"]
        start = time.monotonic_ns()
        try:
            p = subprocess.run(argv, input=stdin, capture_output=True, env=env, timeout=self.EXEC_TIMEOUT_S)
        except subprocess.TimeoutExpired as e:
            raise RunBroken(f"timeout: exec {argv[1] if len(argv) > 1 else argv[0]}") from e
        return ExecResult(p.returncode, p.stdout, p.stderr, start, time.monotonic_ns())

    def restart(self, g):
        r = self.exec(g, [g.guestd, "stop", "--dir", g.dir])
        if r.rc not in (0, 2):
            raise RunBroken(f"helper stop: {r.err.decode(errors='replace')[:200]} (rc {r.rc})")
        shutil.rmtree(g.dir)
        shutil.rmtree(g.root)
        os.mkdir(g.dir)
        os.mkdir(g.root)
        self.guest = Guest(g.guestd, g.dir, g.root, handle=g.handle)
        return self.guest

    def new_boot(self, g):
        with open(g.handle["boot"], "w") as f:
            f.write(str(uuid.uuid4()))

    def host_cpus(self):
        return sorted(os.sched_getaffinity(0))

    def close(self):
        try:
            if self.guest is not None:
                r = self.exec(self.guest, [self.guest.guestd, "stop", "--dir", self.guest.dir])
                if r.rc not in (0, 2):
                    raise RunBroken(f"helper stop: {r.err.decode(errors='replace')[:200]} (rc {r.rc})")
        finally:
            if self.tmp is not None:
                shutil.rmtree(self.tmp, ignore_errors=True)
                self.tmp = None
                self.guest = None


class XnuRunnerdBackend(Backend):
    """The xnu-runnerd lease backend. Checkpoint operations do not exist yet."""

    name = "xnu"
    restart_reboots = True  # release + acquire boots the slot again
    GUESTD = "/tmp/samemoment/bin/samemoment-guestd"
    DIR = "/tmp/samemoment/dir"
    ROOT = "/tmp/samemoment/root"

    def __init__(self, guestd_src, ctl_class=None):
        self.guestd_src = guestd_src
        if ctl_class is None:
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts", "xnu-ci")
            loader = importlib.machinery.SourceFileLoader("xnu_ci", os.path.abspath(path))
            spec = importlib.util.spec_from_loader("xnu_ci", loader)
            module = importlib.util.module_from_spec(spec)
            loader.exec_module(module)
            ctl_class = module.Ctl
            socket_path = os.environ.get("XNU_CI_SOCKET") or module.DEFAULT_SOCKET
        else:
            socket_path = os.environ.get("XNU_CI_SOCKET") or "/run/xnu-runnerd/ctl.sock"
        self.ctl_class = ctl_class
        self.socket_path = socket_path
        self.ctl = None

    def _install(self):
        if not os.path.exists(self.guestd_src):
            raise RunBroken(f"helper source not found: {self.guestd_src}")
        with open(self.guestd_src, "rb") as f:
            source = f.read()
        qbin = shlex.quote(self.GUESTD)
        script = (f"mkdir -p {shlex.quote(os.path.dirname(self.GUESTD))} {shlex.quote(self.DIR)} "
                  f"{shlex.quote(self.ROOT)} && cat > {qbin}.c && clang -O2 -o {qbin} {qbin}.c")
        try:
            rc, out, err = self.ctl.capture(script, stdin=source, timeout=600)
        except Exception as e:
            raise RunBroken(f"installing the helper: {e}") from e
        if rc != 0:
            raise RunBroken(f"installing the helper: rc {rc}: {err.decode(errors='replace')[:200]}")

    def start_parent(self):
        self.ctl = self.ctl_class(self.socket_path)
        try:
            self.ctl.acquire(profile="headless")
            self._install()
        except Exception:
            if self.ctl is not None:
                self.ctl.close()
                self.ctl = None
            raise
        return Guest(self.GUESTD, self.DIR, self.ROOT)

    def exec(self, g, argv, stdin=b""):
        start = time.monotonic_ns()
        try:
            rc, out, err = self.ctl.capture(shlex.join(argv), stdin=stdin or None, timeout=self.EXEC_TIMEOUT_S)
        except Exception as e:
            raise RunBroken(f"xnu exec {argv[1] if len(argv) > 1 else argv[0]}: {e}") from e
        return ExecResult(rc, out, err, start, time.monotonic_ns())

    def restart(self, g):
        try:
            self.ctl.release()
            self.ctl.acquire(profile="headless")
        except Exception as e:
            raise RunBroken(f"restart: {e}") from e
        self._install()
        return Guest(self.GUESTD, self.DIR, self.ROOT)

    def new_boot(self, g):
        # release + acquire booted the slot again
        pass

    def close(self):
        if self.ctl is not None:
            try:
                self.ctl.release()
            finally:
                self.ctl.close()
                self.ctl = None


class Control(Backend):
    """Base for controls: freeze only records; the restore decides what a bad backend would do."""

    letter = "?"
    freeze_leaves_parent = "running"

    def __init__(self, inner):
        self.inner = inner
        self.name = f"{inner.name}+control-{self.letter}"
        self.usability = inner.usability
        self.seed_helper = False

    @property
    def restart_reboots(self):
        return self.inner.restart_reboots

    def start_parent(self):
        return self.inner.start_parent()

    def exec(self, g, argv, stdin=b""):
        return self.inner.exec(g, argv, stdin)

    def restart(self, g):
        return self.inner.restart(g)

    def new_boot(self, g):
        return self.inner.new_boot(g)

    def host_cpus(self):
        return self.inner.host_cpus()

    def host_ns(self):
        return self.inner.host_ns()

    def hold(self, g, ns):
        return self.inner.hold(g, ns)

    def make_heartbeat(self, path):
        return self.inner.make_heartbeat(path)

    def close(self):
        return self.inner.close()

    def freeze(self, g):
        return Snap(guest=g, host_ns=self.host_ns())

    def free(self, snap):
        pass


class NoRestoreControl(Control):
    letter = "c"

    def expected_fails(self):
        # no restore: the mutation stays visible, and the clock runs on through the hold
        return {"A1", "A3", "A4", "A5"}

    def restore(self, snap):
        return snap.guest


class ReplayControl(Control):
    letter = "a"

    def expected_fails(self):
        # replay starts a fresh process and conversation; a rebooting restart also breaks the kernel session
        rows = {"A1", "A2", "A4", "A5"}
        if self.restart_reboots:
            rows.add("A6")
        return rows

    def restore(self, snap):
        g = snap.guest
        g2 = self.inner.restart(g)
        g2.seed = g.seed
        self._restart_contents(g2, seeded=False)
        return g2

    def _restart_contents(self, g, seeded):
        args = ["--seed", g.seed] if seeded else []
        helper_call(self.inner, g, None, "start", *args)
        for which in ("pre", "dirty", "tree"):
            helper_call(self.inner, g, None, "files-write", "--root", g.root, "--which", which, "--seed", g.seed)


class SeededReplayControl(ReplayControl):
    letter = "a2"

    def expected_fails(self):
        # seeded replay keeps the secret but still starts a fresh process and conversation
        rows = {"A1", "A2", "A4", "A5"}
        if self.restart_reboots:
            rows.add("A6")
        return rows

    def __init__(self, inner):
        super().__init__(inner)
        self.seed_helper = True

    def restore(self, snap):
        g = snap.guest
        g2 = self.inner.restart(g)
        g2.seed = g.seed
        self._restart_contents(g2, seeded=True)
        return g2


class RebootRollbackControl(SeededReplayControl):
    letter = "b"

    def expected_fails(self):
        # the control always acts out a new boot, whether or not restart itself reboots
        return {"A1", "A2", "A4", "A5", "A6"}

    def restore(self, snap):
        g = snap.guest
        g2 = self.inner.restart(g)
        g2.seed = g.seed
        self.inner.new_boot(g2)
        self._restart_contents(g2, seeded=True)
        return g2


CONTROLS = {"a": ReplayControl, "a2": SeededReplayControl, "b": RebootRollbackControl, "c": NoRestoreControl}
