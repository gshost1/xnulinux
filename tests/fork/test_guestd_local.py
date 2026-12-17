#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Local tests for samemoment-guestd.

Builds the guest helper and checks its daemon, memory, clock, timer, random,
file and command-line behaviour on Linux. Run with:
python3 -m unittest discover -s tests/fork -v
"""

import hashlib
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest


START_KEYS = {
    "ok", "pid", "start_us", "writer_pid", "writer_start_us",
    "reader_pid", "reader_start_us", "secret_sha256", "nonce",
}
QUERY_KEYS = {
    "ok", "pid", "start_us", "writer_pid", "writer_start_us",
    "reader_pid", "reader_start_us", "phase", "secret_sha256", "nonce",
    "seq_sent", "seq_last", "seq_gaps", "seq_repeats", "tick_count",
    "tick_max_gap_ns", "mono_ns", "cont_ns", "real_ns", "boot_id",
    "boottime_us", "timers", "arena_sha256",
}
TIMER_KEYS = {"id", "armed_mono_ns", "due_mono_ns", "fired", "fired_mono_ns"}
SEED_A = "01" * 32
SEED_B = "23" * 32

SECRET_SCAN_SCRIPT = r"""
import ctypes
import json
import os
import subprocess
import sys

libc = ctypes.CDLL(None, use_errno=True)
if libc.prctl(36, 1, 0, 0, 0) != 0:
    print(json.dumps({"prctl_error": os.strerror(ctypes.get_errno())}))
    sys.exit(0)

binary, directory = sys.argv[1:3]
result = {"prctl_error": None, "mem_permission_error": None, "scan": {}}


def run(*args):
    cp = subprocess.run([binary, *args], capture_output=True, timeout=10)
    if cp.returncode != 0:
        raise RuntimeError(args, cp.returncode, cp.stdout, cp.stderr)
    return json.loads(cp.stdout)


try:
    started = run("start", "--dir", directory, "--arena-mib", "1")
    secret1 = bytes.fromhex(run("reveal", "--dir", directory)["secret"])
    run("mutate", "--dir", directory)
    secret2 = bytes.fromhex(run("reveal", "--dir", directory)["secret"])
    pids = (
        ("D", started["pid"]),
        ("W", started["writer_pid"]),
        ("R", started["reader_pid"]),
    )
    for role, pid in pids:
        entry = {"regions": 0, "skipped": 0, "secret1": False, "secret2": False}
        result["scan"][role] = entry
        try:
            mem = open(f"/proc/{pid}/mem", "rb", buffering=0)
        except PermissionError as exc:
            result["mem_permission_error"] = str(exc)
            break
        with open(f"/proc/{pid}/maps") as maps_file:
            maps = list(maps_file)
        with mem:
            for line in maps:
                parts = line.split()
                if len(parts) < 2 or "r" not in parts[1]:
                    continue
                entry["regions"] += 1
                start_s, end_s = parts[0].split("-", 1)
                start = int(start_s, 16)
                size = int(end_s, 16) - start
                try:
                    mem.seek(start)
                    data = mem.read(size)
                except OSError:
                    entry["skipped"] += 1
                    continue
                if secret1 in data:
                    entry["secret1"] = True
                if secret2 in data:
                    entry["secret2"] = True
finally:
    subprocess.run([binary, "stop", "--dir", directory], capture_output=True, timeout=10)

print(json.dumps(result))
"""


def content_rule(seed, name, size):
    seed = bytes.fromhex(seed) if isinstance(seed, str) else seed
    out = bytearray()
    i = 0
    while len(out) < size:
        out += hashlib.sha256(seed + name.encode() + b"\0" + i.to_bytes(4, "big")).digest()
        i += 1
    return bytes(out[:size])


def proc_parts(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            data = f.read()
    except (FileNotFoundError, ProcessLookupError):
        return None
    rest = data[data.rindex(")") + 1:].split()
    return {"state": rest[0], "ppid": int(rest[1]), "starttime": int(rest[19])}


def proc_start_us(pid):
    parts = proc_parts(pid)
    if parts is None:
        raise AssertionError(f"no /proc entry for {pid}")
    with open("/proc/stat") as f:
        btime = int(next(line.split()[1] for line in f if line.startswith("btime ")))
    hz = os.sysconf("SC_CLK_TCK")
    return btime * 1_000_000 + parts["starttime"] * 1_000_000 // hz


def kill_if_same(pid, start_us):
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return False
    try:
        try:
            current_start_us = proc_start_us(pid)
        except AssertionError:
            return False
        if current_start_us != start_us:
            return False
        signal.pidfd_send_signal(fd, signal.SIGKILL)
        return True
    finally:
        os.close(fd)


class GuestdLocal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.bin = os.path.join(cls.tmp.name, "samemoment-guestd")
        src = os.path.join(os.path.dirname(__file__), "..", "..", "tools", "samemoment", "guest", "samemoment-guestd.c")
        src = os.path.abspath(src)
        cc = shutil.which("cc")
        if not cc:
            raise unittest.SkipTest("cc not installed")
        build = subprocess.run(
            [cc, "-O2", "-Wall", "-Wextra", "-Werror", "-o", cls.bin, src],
            capture_output=True, text=True)
        if build.returncode != 0:
            raise AssertionError(build.stdout + build.stderr)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)

    def cli(self, *args, env=None, binary=None):
        cp = subprocess.run([binary or self.bin, *map(str, args)], capture_output=True, timeout=20, env=env)
        out = cp.stdout
        self.assertTrue(out.endswith(b"\n"), f"stdout does not end in a newline: {out!r}")
        self.assertEqual(out.count(b"\n"), 1, f"stdout is not exactly one line: {out!r}")
        obj = json.loads(out)
        self.assertIsInstance(obj, dict)
        self.assertIsInstance(obj.get("ok"), bool)
        self.assertEqual(cp.returncode == 0, obj["ok"], (cp.returncode, obj, cp.stderr))
        return cp.returncode, obj

    def wait_for(self, fn, what, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = fn()
            if value:
                return value
        self.fail(f"timeout {timeout}s waiting for {what}")

    def gone(self, pid):
        parts = proc_parts(pid)
        return parts is None or parts["state"] == "Z"

    def start_daemon(self, name="d", seed=None, arena_mib=1, env=None):
        d = os.path.join(self.td.name, name)
        args = ["start", "--dir", d]
        if arena_mib is not None:
            args += ["--arena-mib", str(arena_mib)]
        if seed is not None:
            args += ["--seed", seed]
        rc, obj = self.cli(*args, env=env)
        self.assertEqual(rc, 0, obj)
        self.addCleanup(self.stop_daemon_cleanup, d, obj)
        return d, obj

    def stop_daemon_cleanup(self, d, st, binary=None):
        rc, _ = self.cli("stop", "--dir", d, binary=binary)
        if rc == 1:
            kill_if_same(st["pid"], st["start_us"])
            kill_if_same(st["writer_pid"], st["writer_start_us"])
            kill_if_same(st["reader_pid"], st["reader_start_us"])

    def query(self, d):
        rc, obj = self.cli("query", "--dir", d)
        self.assertEqual(rc, 0, obj)
        return obj

    def test_kill_if_same_checks_the_process_start_time(self):
        p = subprocess.Popen(["sleep", "60"])

        def cleanup():
            if p.poll() is None:
                p.kill()
            p.wait(timeout=5)

        self.addCleanup(cleanup)
        start_us = proc_start_us(p.pid)
        self.assertFalse(kill_if_same(p.pid, start_us + 1))
        self.assertIsNone(p.poll())
        self.assertTrue(kill_if_same(p.pid, start_us))
        self.assertEqual(p.wait(timeout=5), -signal.SIGKILL)
        self.assertFalse(kill_if_same(p.pid, start_us))

    def test_start_and_query_keys(self):
        d, st = self.start_daemon()
        self.assertEqual(set(st), START_KEYS)
        for key in ("pid", "writer_pid", "reader_pid"):
            self.assertIsInstance(st[key], int)
        self.assertRegex(st["secret_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(st["nonce"], r"^[0-9a-f]{32}$")
        self.assertEqual(proc_parts(st["writer_pid"])["ppid"], st["pid"])
        self.assertEqual(proc_parts(st["reader_pid"])["ppid"], st["pid"])
        self.assertEqual(st["start_us"], proc_start_us(st["pid"]))
        rc, arm = self.cli("arm", "--dir", d, "--ms", 1000)
        self.assertEqual(rc, 0, arm)
        q = self.query(d)
        self.assertEqual(set(q), QUERY_KEYS)
        self.assertEqual(len(q["timers"]), 1)
        self.assertEqual(set(q["timers"][0]), TIMER_KEYS)

    def test_process_and_boot_start_times_are_fixed(self):
        d, _ = self.start_daemon()
        first = self.query(d)
        rc, mark = self.cli("mark", "--dir", d)
        self.assertEqual(rc, 0, mark)
        second = self.query(d)
        for key in ("start_us", "writer_start_us", "reader_start_us", "boottime_us"):
            self.assertEqual(second[key], first[key], key)

    def test_start_detaches_from_the_calling_session(self):
        d = os.path.join(self.td.name, "d")
        cmd = '"$0" start --dir "$1" --arena-mib 1; exec cat'
        p = subprocess.Popen(
            ["sh", "-c", cmd, self.bin, d], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            start_new_session=True)
        ready, _, _ = select.select([p.stdout], [], [], 10)
        if not ready:
            self.fail("timeout 10s waiting for start's reply line")
        line = p.stdout.readline()
        st = json.loads(line)
        self.assertTrue(st["ok"], st)
        self.addCleanup(self.stop_daemon_cleanup, d, st)
        os.killpg(p.pid, signal.SIGKILL)
        p.wait(timeout=5)
        p.stdin.close()
        p.stdout.close()
        q = self.query(d)
        self.assertEqual(q["pid"], st["pid"])
        self.assertNotEqual(os.getsid(st["pid"]), p.pid)
        self.assertNotEqual(os.getpgid(st["pid"]), p.pid)

    def test_daemon_closes_inherited_descriptors(self):
        d = os.path.join(self.td.name, "d")
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        try:
            cp = subprocess.run(
                [self.bin, "start", "--dir", d, "--arena-mib", "1"],
                pass_fds=(w,), capture_output=True, text=True, timeout=20)
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            lines = cp.stdout.splitlines()
            self.assertEqual(len(lines), 1, cp.stdout)
            st = json.loads(lines[0])
            self.assertTrue(st["ok"], st)
            self.addCleanup(self.stop_daemon_cleanup, d, st)
        finally:
            os.close(w)
        ready, _, _ = select.select([r], [], [], 5)
        if not ready:
            self.fail("the daemon kept an inherited descriptor")
        self.assertEqual(os.read(r, 1), b"", "the daemon kept an inherited descriptor")

    def test_second_start_is_refused(self):
        d, st = self.start_daemon()
        rc, second = self.cli("start", "--dir", d, "--arena-mib", 1)
        self.assertEqual(rc, 1)
        self.assertFalse(second["ok"])
        self.assertIn("sock", second["error"] + " already")
        self.assertIn("already", second["error"])
        self.assertEqual(self.query(d)["pid"], st["pid"])

    def test_stop_removes_processes_socket_and_daemon_replies(self):
        d, st = self.start_daemon()
        rc, obj = self.cli("stop", "--dir", d)
        self.assertEqual(rc, 0, obj)
        for name, pid in (("daemon", st["pid"]), ("writer", st["writer_pid"]), ("reader", st["reader_pid"])):
            self.wait_for(lambda pid=pid: self.gone(pid), f"{name} exit", 5)
        self.assertFalse(os.path.exists(os.path.join(d, "sock")))
        calls = [
            ("query",), ("reveal",), ("mutate",), ("arm", "--ms", 1), ("mark",),
            ("poke", "--page", 0, "--value", "aa"), ("peek", "--page", 0, "--len", 1),
            ("rand", "--bytes", 1), ("stop",),
        ]
        for args in calls:
            with self.subTest(args=args):
                rc, obj = self.cli(args[0], "--dir", d, *args[1:])
                self.assertEqual(rc, 2)
                self.assertEqual(obj, {"ok": False, "error": "no daemon"})

    def test_writer_logs_write_error_when_the_reader_dies(self):
        d, st = self.start_daemon()
        os.kill(st["reader_pid"], signal.SIGKILL)

        def logged():
            try:
                with open(os.path.join(d, "daemon.log")) as f:
                    data = f.read()
            except FileNotFoundError:
                return None
            return data if "writer: write" in data else None

        self.wait_for(logged, "writer: write in daemon.log", 5)
        rc, obj = self.cli("stop", "--dir", d)
        self.assertEqual(rc, 0, obj)

    def test_killed_daemon_takes_writer_and_reader_and_socket_is_stale(self):
        d, st = self.start_daemon()
        os.kill(st["pid"], signal.SIGKILL)
        self.wait_for(lambda: self.gone(st["writer_pid"]), "writer exit after daemon death", 5)
        self.wait_for(lambda: self.gone(st["reader_pid"]), "reader exit after daemon death", 5)
        rc, second = self.cli("start", "--dir", d, "--arena-mib", 1)
        self.assertEqual(rc, 0, second)
        self.assertNotEqual(second["pid"], st["pid"])

    def test_secret_exists_only_in_daemon(self):
        with open("/proc/sys/kernel/yama/ptrace_scope") as f:
            if int(f.read()) >= 2:
                self.skipTest("yama ptrace_scope is 2 or higher")
        d = os.path.join(self.td.name, "secret-scan")
        self.addCleanup(
            subprocess.run, [self.bin, "stop", "--dir", d],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        cp = subprocess.run(
            [sys.executable, "-c", SECRET_SCAN_SCRIPT, self.bin, d],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        lines = cp.stdout.splitlines()
        self.assertEqual(len(lines), 1, cp.stdout)
        result = json.loads(lines[0])
        if result.get("prctl_error"):
            self.skipTest(f"PR_SET_CHILD_SUBREAPER failed: {result['prctl_error']}")
        if result.get("mem_permission_error"):
            self.skipTest(f"cannot open process memory: {result['mem_permission_error']}")
        scan = result["scan"]
        self.assertTrue(scan["D"]["secret2"], f"secret2 not found in D: {result}")
        for role in ("W", "R"):
            self.assertFalse(scan[role]["secret1"], f"secret1 found in {role}: {result}")
            self.assertFalse(scan[role]["secret2"], f"secret2 found in {role}: {result}")

    def test_secret_reveal_seed_and_mutate(self):
        d, st = self.start_daemon()
        rc, rev = self.cli("reveal", "--dir", d)
        self.assertEqual(rc, 0, rev)
        secret = bytes.fromhex(rev["secret"])
        self.assertEqual(hashlib.sha256(secret).hexdigest(), st["secret_sha256"])
        for root, _, files in os.walk(d):
            for name in files:
                path = os.path.join(root, name)
                if os.path.isfile(path):
                    with open(path, "rb") as f:
                        data = f.read()
                    self.assertNotIn(secret, data)
                    self.assertNotIn(rev["secret"].encode(), data)

        seed = "ab" * 32
        d1, st1 = self.start_daemon("seeded1", seed=seed)
        d2, st2 = self.start_daemon("seeded2", seed=seed)
        _, rev1 = self.cli("reveal", "--dir", d1)
        _, rev2 = self.cli("reveal", "--dir", d2)
        self.assertEqual(rev1["secret"], rev2["secret"])
        self.assertEqual(st1["nonce"], st2["nonce"])
        seedbytes = bytes.fromhex(seed)
        self.assertEqual(st1["secret_sha256"], hashlib.sha256(hashlib.sha256(b"samemoment-secret" + seedbytes).digest()).hexdigest())
        self.assertEqual(st1["nonce"], hashlib.sha256(b"samemoment-nonce" + seedbytes).digest()[:16].hex())
        rc, smut1 = self.cli("mutate", "--dir", d1)
        self.assertEqual(rc, 0, smut1)
        rc, smut2 = self.cli("mutate", "--dir", d2)
        self.assertEqual(rc, 0, smut2)
        self.assertNotEqual(smut1["secret_sha256"], st1["secret_sha256"])
        self.assertNotEqual(smut1["secret_sha256"], smut2["secret_sha256"])

        u1, us1 = self.start_daemon("unseeded1")
        u2, us2 = self.start_daemon("unseeded2")
        self.assertNotEqual(us1["secret_sha256"], us2["secret_sha256"])
        self.assertNotEqual(us1["nonce"], us2["nonce"])

        before = self.query(u1)["secret_sha256"]
        rc, mut = self.cli("mutate", "--dir", u1)
        self.assertEqual(rc, 0, mut)
        self.assertEqual(mut["phase"], "after")
        self.assertNotEqual(mut["secret_sha256"], before)
        _, newrev = self.cli("reveal", "--dir", u1)
        self.assertEqual(hashlib.sha256(bytes.fromhex(newrev["secret"])).hexdigest(), mut["secret_sha256"])
        _, mut2 = self.cli("mutate", "--dir", u2)
        self.assertNotEqual(mut["secret_sha256"], mut2["secret_sha256"])

    def test_writer_reader_conversation(self):
        d, _ = self.start_daemon()

        def enough():
            return self.query(d)["seq_last"] >= 500

        self.wait_for(enough, "seq_last >= 500", 10)
        q = self.query(d)
        self.assertEqual(q["seq_gaps"], 0)
        self.assertEqual(q["seq_repeats"], 0)
        self.assertGreaterEqual(q["seq_sent"], q["seq_last"])

        def grown():
            r = self.query(d)
            return r if r["seq_last"] > q["seq_last"] else None

        later = self.wait_for(grown, "seq_last to grow past the first query", 5)
        self.assertGreater(later["seq_last"], q["seq_last"])

    def test_tick_gap_survives_in_tick_max_gap_until_mark(self):
        d, st = self.start_daemon()
        self.wait_for(lambda: self.query(d)["tick_count"] >= 3, "initial ticks", 5)
        os.kill(st["pid"], signal.SIGSTOP)
        before = time.monotonic_ns()
        time.sleep(0.3)
        elapsed = time.monotonic_ns() - before
        self.assertGreaterEqual(elapsed, 300_000_000)
        os.kill(st["pid"], signal.SIGCONT)
        def stopped_gap():
            qq = self.query(d)
            return qq if qq["tick_max_gap_ns"] >= 250_000_000 else None

        q = self.wait_for(stopped_gap, "SIGSTOP gap in tick_max_gap_ns", 5)
        self.assertGreaterEqual(q["tick_max_gap_ns"], 250_000_000)
        rc, mark = self.cli("mark", "--dir", d)
        self.assertEqual(rc, 0, mark)
        q = self.query(d)
        self.assertLess(q["tick_max_gap_ns"], 250_000_000)

    def test_one_shot_timers(self):
        d, _ = self.start_daemon()
        rc, arm = self.cli("arm", "--dir", d, "--ms", 200)
        self.assertEqual(rc, 0, arm)

        def fired():
            q = self.query(d)
            t = next(t for t in q["timers"] if t["id"] == arm["id"])
            return (q, t) if t["fired"] >= 1 else None

        q, t = self.wait_for(fired, "timer fired", 5)
        self.assertEqual(t["fired"], 1)
        self.assertGreaterEqual(t["fired_mono_ns"], t["due_mono_ns"])
        self.assertEqual(t["due_mono_ns"] - t["armed_mono_ns"], 200_000_000)
        ticks = q["tick_count"]

        def forty_more():
            qq = self.query(d)
            return qq if qq["tick_count"] >= ticks + 40 else None

        q = self.wait_for(forty_more, "tick_count to grow by 40", 5)
        t = next(t for t in q["timers"] if t["id"] == arm["id"])
        self.assertEqual(t["fired"], 1)
        _, arm2 = self.cli("arm", "--dir", d, "--ms", 1000)
        _, arm3 = self.cli("arm", "--dir", d, "--ms", 1000)
        self.assertNotEqual(arm2["id"], arm3["id"])
        ids = {t["id"] for t in self.query(d)["timers"]}
        self.assertIn(arm2["id"], ids)
        self.assertIn(arm3["id"], ids)

    def test_poke_carries_4096_bytes_end_to_end(self):
        d, _ = self.start_daemon()
        value = (bytes(range(256)) * 16).hex()
        before = self.query(d)["arena_sha256"]
        rc, poke = self.cli("poke", "--dir", d, "--page", 5, "--value", value)
        self.assertEqual(rc, 0, poke)
        rc, peek = self.cli("peek", "--dir", d, "--page", 5, "--len", 4096)
        self.assertEqual(rc, 0, peek)
        self.assertEqual(peek["value"], value)
        after = self.query(d)["arena_sha256"]
        self.assertNotEqual(poke["arena_sha256"], before)
        self.assertEqual(poke["arena_sha256"], after)

        rc, bad = self.cli("poke", "--dir", d, "--page", 5, "--value", "aa" * 4097)
        self.assertEqual(rc, 1)
        self.assertFalse(bad["ok"])
        self.assertIn("4096", bad["error"])

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(os.path.join(d, "sock"))
            sock.sendall(b"poke 0 " + b"aa" * 4200 + b"\n")
            data = b""
            while not data.endswith(b"\n"):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        raw = json.loads(data)
        self.assertFalse(raw["ok"])
        self.assertEqual(raw["error"], "request too long")
        self.query(d)

    def test_arena_mib_is_capped(self):
        d = os.path.join(self.td.name, "too-large")
        rc, obj = self.cli("start", "--dir", d, "--arena-mib", 129)
        self.assertEqual(rc, 1)
        self.assertFalse(obj["ok"])
        self.assertEqual(obj["error"], "bad --arena-mib")

        d, _ = self.start_daemon(arena_mib=128)
        self.query(d)

    def test_arena_poke_peek_hash_and_rand(self):
        d, _ = self.start_daemon()
        before = self.query(d)["arena_sha256"]
        rc, poke = self.cli("poke", "--dir", d, "--page", 3, "--value", "deadbeef")
        self.assertEqual(rc, 0, poke)
        rc, peek = self.cli("peek", "--dir", d, "--page", 3, "--len", 4)
        self.assertEqual(rc, 0, peek)
        self.assertEqual(peek["value"], "deadbeef")
        after = self.query(d)["arena_sha256"]
        self.assertNotEqual(after, before)
        self.assertEqual(after, poke["arena_sha256"])
        rc, bad = self.cli("poke", "--dir", d, "--page", 256, "--value", "aa")
        self.assertEqual(rc, 1)
        self.assertFalse(bad["ok"])
        _, r1 = self.cli("rand", "--dir", d, "--bytes", 32)
        _, r2 = self.cli("rand", "--dir", d, "--bytes", 32)
        self.assertRegex(r1["value"], r"^[0-9a-f]{64}$")
        self.assertRegex(r2["value"], r"^[0-9a-f]{64}$")
        self.assertNotEqual(r1["value"], r2["value"])

        default_dir, _ = self.start_daemon("default-arena", arena_mib=None)
        q = self.query(default_dir)
        self.assertRegex(q["arena_sha256"], r"^[0-9a-f]{64}$")

    def file_args(self, command, root, *extra):
        return self.cli(command, "--dir", os.path.join(self.td.name, "state"), "--root", root, *extra)

    def test_files_write_hash_and_mutate(self):
        roots = [os.path.join(self.td.name, name) for name in ("a1", "a2", "b", "mut", "empty")]
        for root in roots:
            os.mkdir(root)
        expected = {"pre": (1, 1048576), "dirty": (1, 65536), "post": (1, 65536), "tree": (200, 204800)}
        replies = {}
        for root in roots[:2]:
            for which in ("pre", "dirty", "post", "tree"):
                rc, obj = self.file_args("files-write", root, "--which", which, "--seed", SEED_A)
                self.assertEqual(rc, 0, obj)
                self.assertEqual((obj["written"], obj["bytes"]), expected[which])
                replies[which] = obj
        rc, h1 = self.file_args("files-hash", roots[0])
        rc, h2 = self.file_args("files-hash", roots[1])
        self.assertEqual(h1, h2)
        for which in ("pre", "dirty", "post", "tree"):
            rc, obj = self.file_args("files-write", roots[2], "--which", which, "--seed", SEED_B)
            self.assertEqual(rc, 0, obj)
        _, hb = self.file_args("files-hash", roots[2])
        for name in ("pre.bin", "dirty.bin", "post.bin"):
            self.assertNotEqual(hb["files"][name], h1["files"][name])
        self.assertNotEqual(hb["tree_sha256"], h1["tree_sha256"])
        self.assertEqual(h1["files"]["pre.bin"], hashlib.sha256(content_rule(SEED_A, "pre.bin", 1048576)).hexdigest())

        for which in ("pre", "dirty", "tree"):
            rc, obj = self.file_args("files-write", roots[3], "--which", which, "--seed", SEED_A)
            self.assertEqual(rc, 0, obj)
        with open(os.path.join(roots[3], "pre.bin"), "rb") as f:
            original = f.read()
        _, before_mut = self.file_args("files-hash", roots[3])
        rc, mut = self.file_args("files-mutate", roots[3])
        self.assertEqual(rc, 0, mut)
        self.assertEqual(mut["changed"], ["pre.bin", "tree/f007", "post.bin"])
        with open(os.path.join(roots[3], "pre.bin"), "rb") as f:
            changed = f.read()
        self.assertEqual(changed, b"\xff" * 4096 + original[4096:])
        _, after_mut = self.file_args("files-hash", roots[3])
        self.assertEqual(after_mut["files"]["dirty.bin"], before_mut["files"]["dirty.bin"])
        self.assertEqual(after_mut["tree_count"], 199)
        self.assertNotEqual(after_mut["tree_sha256"], before_mut["tree_sha256"])
        self.assertEqual(after_mut["files"]["post.bin"], hashlib.sha256(content_rule(b"\0" * 32, "post.bin", 65536)).hexdigest())

        rc, empty = self.file_args("files-hash", roots[4])
        self.assertEqual(rc, 0, empty)
        self.assertEqual(empty["files"], {})
        self.assertEqual(empty["tree_count"], 0)

    def test_boot_id_override_and_process_start_times(self):
        bootfile = os.path.join(self.td.name, "boot-id")
        with open(bootfile, "w") as f:
            f.write("boot-a\n")
        env = os.environ.copy()
        env["SAMEMOMENT_BOOT_ID_FILE"] = bootfile
        d, st = self.start_daemon(env=env)
        self.assertEqual(self.query(d)["boot_id"], "boot-a")
        with open(bootfile, "w") as f:
            f.write("boot-b")
        self.assertEqual(self.query(d)["boot_id"], "boot-b")

        d2, st2 = self.start_daemon("system-boot")
        with open("/proc/sys/kernel/random/boot_id") as f:
            self.assertEqual(self.query(d2)["boot_id"], f.read().strip())
        q1 = self.query(d2)
        q2 = self.query(d2)
        self.assertEqual(q1["start_us"], q2["start_us"])

        da, sta = self.start_daemon("time-a")
        self.wait_for(lambda: self.query(da)["tick_count"] >= 3, "three ticks of first daemon", 5)
        db, stb = self.start_daemon("time-b")
        self.assertNotEqual(sta["start_us"], stb["start_us"])

    def test_cli_errors(self):
        x = os.path.join(self.td.name, "x")
        rc, obj = self.cli("frobnicate", "--dir", x)
        self.assertEqual(rc, 1)
        self.assertFalse(obj["ok"])
        rc, obj = self.cli("query")
        self.assertEqual(rc, 1)
        self.assertFalse(obj["ok"])
        rc, obj = self.cli()
        self.assertEqual(rc, 1)
        self.assertFalse(obj["ok"])

    def test_sha256_vectors_and_tree_composite(self):
        root = os.path.join(self.td.name, "vectors")
        os.mkdir(root)
        with open(os.path.join(root, "pre.bin"), "wb") as f:
            f.write(b"abc")
        with open(os.path.join(root, "dirty.bin"), "wb") as f:
            pass
        vector = b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"
        with open(os.path.join(root, "post.bin"), "wb") as f:
            f.write(vector)
        _, h = self.file_args("files-hash", root)
        self.assertEqual(h["files"]["pre.bin"], "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        self.assertEqual(h["files"]["dirty.bin"], "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855")
        self.assertEqual(h["files"]["post.bin"], "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1")
        with open(os.path.join(root, "pre.bin"), "wb") as f:
            f.write(b"a" * 1_000_000)
        _, h = self.file_args("files-hash", root)
        self.assertEqual(h["files"]["pre.bin"], "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0")

        tree = os.path.join(root, "tree")
        os.mkdir(tree)
        lines = hashlib.sha256()
        entries = {}
        for n in range(131):
            name = f"f{n:03d}"
            data = (bytes(range(256)) * 2)[:n]
            with open(os.path.join(tree, name), "wb") as f:
                f.write(data)
            entries[name] = hashlib.sha256(data).hexdigest()
        for name in sorted(entries):
            lines.update(name.encode() + b"\0" + entries[name].encode() + b"\n")
        _, h = self.file_args("files-hash", root)
        self.assertEqual(h["tree_count"], 131)
        self.assertEqual(h["tree_sha256"], lines.hexdigest())

    def test_clang_build_when_installed(self):
        clang = shutil.which("clang")
        if not clang:
            self.skipTest("clang not installed")
        binary = os.path.join(self.td.name, "samemoment-guestd-clang")
        src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "tools", "samemoment", "guest", "samemoment-guestd.c"))
        build = subprocess.run(
            [clang, "-O2", "-Wall", "-Wextra", "-Werror", "-o", binary, src],
            capture_output=True, text=True)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        d = os.path.join(self.td.name, "clang-d")
        rc, st = self.cli("start", "--dir", d, "--arena-mib", 1, binary=binary)
        self.assertEqual(rc, 0, st)
        self.addCleanup(self.stop_daemon_cleanup, d, st, binary=binary)
        rc, q = self.cli("query", "--dir", d, binary=binary)
        self.assertEqual(rc, 0, q)
        self.assertEqual(q["pid"], st["pid"])
        rc, obj = self.cli("stop", "--dir", d, binary=binary)
        self.assertEqual(rc, 0, obj)


if __name__ == "__main__":
    unittest.main()
