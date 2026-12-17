#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Local tests of the CI v4 fleet: no root, no VM, no network (python3 alone, bash for the shell parts).

    python3 scripts/xnu-runnerd-v4-test.py [-v] [-k PATTERN]

Covered: xnu-exec-v1 client against the protocol-checking MockBroker; broker vs SSH transports (a stand-in ssh);
the multi-guest slot scheduler and the copy-on-write backend choice (/dev/shm, reflink, disk); repository allowlist
and the guest-side fork gate; the idle watchdog; forensics (DiagnosticReports, framebuffer PNG, stream URL); the
warm pool end to end through its control socket (acquire / release / recycle, slot isolation, boot-failure recovery,
broker->SSH fallback, golden secret probe, GitHub JIT runners, idle poweroff); xnu-ci shard (deterministic LPT /
round-robin, failure exit status, merged JUnit, forensics per failed shard); ci-v4-cache-setup.sh's idempotency and environment;
and the SPDX/name check of .github/workflows/modules.yml over every file here.
"""

import base64
import collections
import contextlib
import hashlib
import hmac
import http.server
import importlib.machinery
import importlib.util
import io
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import unittest
import urllib.request

HERE = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(HERE)
RUNNERD = os.path.join(HERE, "xnu-runnerd")
XNUCI = os.path.join(HERE, "xnu-ci")
CACHE = os.path.join(HERE, "ci-v4-cache-setup.sh")
sys.dont_write_bytecode = True   # no __pycache__ next to the scripts
sys.path.insert(0, HERE)
import xnu_exec_client as xe  # noqa: E402


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


rd = load("xnu_runnerd", RUNNERD)
ci = load("xnu_ci", XNUCI)

BASE_ENV = {k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT")}
BASE_ENV["PYTHONDONTWRITEBYTECODE"] = "1"


def readtext(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


def readjson(path):
    with open(path) as f:
        return json.load(f)


def tmpdir(tc, name="t"):
    d = tempfile.mkdtemp(prefix=f"xnu-v4-{name}-")
    tc.addCleanup(shutil.rmtree, d, True)
    return d


def golden(d, home=None):
    g = os.path.join(d, "golden")
    os.makedirs(g, exist_ok=True)
    img = os.path.join(g, "mac.img")
    with open(img, "wb") as f:
        f.truncate(64 << 20)
    os.chmod(img, 0o444)
    with open(os.path.join(g, "keystore.bin"), "wb") as f:
        f.write(os.urandom(64))
    if home:
        for rel, (content, mode) in home.items():
            p = os.path.join(g, "dry-home", rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(content)
            os.chmod(p, mode)
    return g


class PoolProc:
    """xnu-runnerd --mode pool --dry-run in a sandbox, and clients of its control socket."""

    def __init__(self, tc, *args, env=None, home=None, wait_warm=None, name="pool"):
        self.tc = tc
        self.d = tmpdir(tc, name)
        self.golden = golden(self.d, home)
        self.logs = os.path.join(self.d, "logs")
        self.tele = os.path.join(self.d, "t.jsonl")
        self.out = open(os.path.join(self.d, "out.log"), "wb")
        e = dict(BASE_ENV, XNU_RUNNERD_DRY_BOOT_S="0.02", PYTHONUNBUFFERED="1")
        if env:
            e.update(env)
        self.cmd = [sys.executable, RUNNERD, "--mode", "pool", "--dry-run", "--golden", self.golden, "--shm-dir",
                    os.path.join(self.d, "shm"), "--log-dir", self.logs, "--telemetry-log", self.tele,
                    "--cow-fallback-dir", os.path.join(self.d, "cowfb"), "--host-ncpu", "16", "--boot-timeout", "60",
                    "--idle-poweroff-min", "0", *args]
        self.p = subprocess.Popen(self.cmd, stdout=self.out, stderr=subprocess.STDOUT, env=e)
        tc.addCleanup(self.stop)
        self.sock = os.path.join(self.logs, "run", "ctl.sock")
        deadline = time.monotonic() + 60
        while not os.path.exists(self.sock):
            if self.p.poll() is not None:
                raise AssertionError(f"pool exited rc={self.p.returncode}: {self.log()[-2000:]}")
            if time.monotonic() > deadline:
                raise AssertionError("no control socket: " + self.log()[-2000:])
            time.sleep(0.05)
        if wait_warm:
            self.wait_warm(wait_warm)

    def log(self):
        if not self.out.closed:
            self.out.flush()
        with open(os.path.join(self.d, "out.log"), "rb") as f:
            return f.read().decode(errors="replace")

    def ctl(self):
        c = ci.Ctl(self.sock)
        self.tc.addCleanup(c.close)
        return c

    def status(self):
        c = ci.Ctl(self.sock)
        try:
            return c.call({"op": "status"})["status"]
        finally:
            c.close()

    def wait_warm(self, n, profile=None, timeout=90):
        deadline = time.monotonic() + timeout
        while True:
            st = self.status()
            warm = [s for s in st["slots"] if s["state"] == "warm" and (profile is None or s["profile"] == profile)]
            if len(warm) >= n:
                return st
            if time.monotonic() > deadline:
                raise AssertionError(f"{n} warm {profile or ''} slot(s) not reached: {json.dumps(st['slots'])}")
            time.sleep(0.05)

    def wait_for(self, pred, timeout=90, what="condition"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.status()
            if pred(st):
                return st
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting for {what}: {json.dumps(self.status()['slots'])}")

    def telemetry(self):
        if not os.path.exists(self.tele):
            return []
        with open(self.tele) as f:
            return [json.loads(l) for l in f if l.strip()]

    def stop(self):
        if self.p.poll() is None:
            self.p.send_signal(signal.SIGTERM)
            try:
                self.p.wait(60)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()
        self.out.close()
        return self.p.returncode


def run_ci(sock, *args, timeout=180, cwd=None):
    r = subprocess.run([sys.executable, XNUCI, "--socket", sock, *args], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout, cwd=cwd, env=BASE_ENV)
    return r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")


# --------------------------------------------------------------------------- SPDX (modules.yml)

SPDX_GLOBS = ("*.c", "*.h", "*.cpp", "*.mm", "*.m", "*.rs", "*.S", "*.s", "*.sh", "*.py", "*.metal", "*.comp",
              "*Makefile")


def fleet_files():
    """The repository's files (tracked, or new and not ignored: not build output), or every file outside a checkout."""
    r = subprocess.run(["git", "-C", ROOT, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if r.returncode == 0:
        return sorted(os.path.join(ROOT, f) for f in r.stdout.decode().split("\0")
                      if f and os.path.isfile(os.path.join(ROOT, f)))
    out = []
    for dp, dns, fns in os.walk(ROOT):
        dns[:] = [d for d in dns if not d.startswith(".") and d != "__pycache__"]
        for fn in fns:
            if not fn.startswith("."):
                out.append(os.path.join(dp, fn))
    return sorted(out)


class TestSpdx(unittest.TestCase):
    def test_every_source_file_has_spdx_in_first_3_lines(self):
        import fnmatch
        missing = []
        checked = 0
        for p in fleet_files():
            name = os.path.basename(p)
            # what modules.yml checks, and the extension-less scripts and the unit too (stricter than CI)
            if any(fnmatch.fnmatch(name, g) for g in SPDX_GLOBS) or os.access(p, os.X_OK) or name.endswith(".service"):
                checked += 1
                with open(p, "rb") as f:
                    head = b"".join(f.readline() for _ in range(3))
                if b"SPDX-License-Identifier:" not in head:
                    missing.append(os.path.relpath(p, ROOT))
        self.assertGreaterEqual(checked, 10)
        self.assertEqual(missing, [], "no SPDX-License-Identifier in the first 3 lines")

    def test_no_external_hypervisor_name(self):
        name = ("l4" + "h").encode()
        hits = []
        for p in fleet_files():
            with open(p, "rb") as f:
                data = f.read()
            if b"\0" in data[:4096]:
                continue
            if name in data.lower() or name.decode() in os.path.relpath(p, ROOT).lower():
                hits.append(os.path.relpath(p, ROOT))
        self.assertEqual(hits, [])

    def test_syntax(self):
        for p in fleet_files():
            if p.endswith(".sh"):
                r = subprocess.run(["bash", "-n", p], stderr=subprocess.PIPE)
                self.assertEqual(r.returncode, 0, f"bash -n {p}: {r.stderr.decode()}")
            elif p.endswith(".py") or readtext(p, "rb")[:64].startswith(b"#!/usr/bin/env python3"):
                compile(readtext(p, "rb"), p, "exec")


# --------------------------------------------------------------------------- protocol and transports

class TestProtocol(unittest.TestCase):
    def setUp(self):
        self.d = tmpdir(self, "proto")
        self.b = xe.MockBroker(os.path.join(self.d, "a.sock")).start()
        self.addCleanup(self.b.stop)

    def test_start_encoding_matches_xe_start_ok(self):
        p = xe.encode_start(["/bin/echo", "x"], {"A": "1"}, "/tmp", xe.START_WORKSPACE, 1500)
        self.assertTrue(xe.start_ok(p))
        self.assertEqual(struct.unpack_from("<IIHHHHII", p)[6:], (2, 1))
        d = xe.decode_start(p)
        self.assertEqual((d["argv"], d["env"], d["cwd"], d["timeout_ms"]), (["/bin/echo", "x"], {"A": "1"}, "/tmp", 1500))
        bad = bytearray(p)
        bad[0] = 0xff   # unknown flags
        self.assertFalse(xe.start_ok(bytes(bad)))
        self.assertFalse(xe.start_ok(p[:-1]))   # no final 0 byte
        with self.assertRaises(ValueError):
            xe.encode_start([""], {})

    def test_exit_kinds_and_streams(self):
        env = dict(BASE_ENV)
        got = []
        r = xe.BrokerClient(self.b.path).run(["/bin/sh", "-c", "echo out; echo err >&2; exit 7"], env,
                                             on_out=lambda s, b: got.append((s, b)))
        self.assertEqual((r.kind, r.value, r.rc), (xe.EXITED, 7, 7))
        self.assertIn((xe.STDOUT, b"out\n"), got)
        self.assertIn((xe.STDERR, b"err\n"), got)
        self.assertEqual(xe.BrokerClient(self.b.path).run(["/bin/sh", "-c", "kill -9 $$"], env).rc, 137)
        self.assertEqual(xe.BrokerClient(self.b.path).run(["/no/such"], env).kind, xe.SPAWN_ERRNO)
        r = xe.BrokerClient(self.b.path).run(["/bin/sleep", "10"], env, timeout_ms=200)
        self.assertEqual((r.kind, r.rc), (xe.TIMED_OUT, 124))
        self.assertEqual(self.b.errors, [])

    def test_credit_window_both_ways(self):
        data = os.urandom(300000)   # > 4 windows each way
        got = bytearray()
        r = xe.BrokerClient(self.b.path).run(["/bin/cat"], dict(BASE_ENV), stdin=data,
                                             on_out=lambda s, b: got.extend(b) if s == xe.STDOUT else None)
        self.assertEqual(r.rc, 0)
        self.assertEqual(bytes(got), data)
        self.assertEqual(self.b.errors, [])

    def test_cancel_kills_the_command(self):
        ev = threading.Event()
        threading.Timer(0.3, ev.set).start()
        mark = os.path.join(self.d, "late")
        t0 = time.monotonic()
        r = xe.BrokerClient(self.b.path).run(["/bin/sh", "-c", f"sleep 2; touch {mark}"], dict(BASE_ENV), cancel=ev)
        self.assertEqual(r.kind, xe.TIMED_OUT)
        self.assertLess(time.monotonic() - t0, 2)
        time.sleep(2.2)
        self.assertFalse(os.path.exists(mark), "the command outlived its client")

    def test_broker_rejects_client_hello_and_nonzero_sid(self):
        for bad in (xe.frame(xe.HELLO, 0, 0, xe.hello_payload(1)), xe.frame(xe.START, 0, 5, b"x" * 30)):
            s = socket.socket(socket.AF_UNIX)
            s.connect(self.b.path)
            s.settimeout(5)
            s.recv(xe.XE_HDR + xe.XE_HELLO_LEN)
            s.sendall(bad)
            self.assertEqual(s.recv(100), b"")   # closed by the broker
            s.close()
        time.sleep(0.1)
        self.assertEqual(len(self.b.errors), 2)

    def test_no_agent_means_not_ready_and_instance_lost(self):
        nb = xe.MockBroker(os.path.join(self.d, "n.sock"), ready=False).start()
        self.addCleanup(nb.stop)
        self.assertFalse(xe.broker_ready(nb.path, 0.3))
        self.assertTrue(xe.broker_ready(self.b.path, 2))
        lb = xe.MockBroker(os.path.join(self.d, "l.sock"), lose=True).start()
        self.addCleanup(lb.stop)
        self.assertEqual(xe.BrokerClient(lb.path).run(["/bin/true"], {}).kind, xe.INSTANCE_LOST)


class TestTransports(unittest.TestCase):
    def test_broker_vs_ssh_same_script_same_result(self):
        d = tmpdir(self, "tr")
        b = xe.MockBroker(os.path.join(d, "a.sock")).start()
        self.addCleanup(b.stop)
        # a stand-in ssh: runs the remote command line (its last argument) locally, as sshd's shell would
        fake = os.path.join(d, "ssh")
        with open(fake, "w") as f:
            f.write('#!/bin/bash\nfor a; do last=$a; done\nprintf "%s\\n" "$*" >> "$(dirname "$0")/ssh.log"\n'
                    'exec /bin/bash -c "$last"\n')
        os.chmod(fake, 0o755)
        script = 'printf "%s|%s|%s\\n" "$1" "$2" "$GREETING"; read -r line; echo "in:$line"; exit 5'
        out_b, out_s = [], []
        rb = xe.BrokerTransport(b.path, base_env=dict(BASE_ENV)).run(
            script, env={"GREETING": "hi there"}, args=("a b", "c"), stdin_data=b"stdin-line\n",
            on_out=lambda s, x: out_b.append(x))
        rs = xe.SshTransport("192.0.2.1", "xnu", os.path.join(d, "key"), host_env=dict(BASE_ENV), ssh_bin=fake).run(
            script, env={"GREETING": "hi there"}, args=("a b", "c"), stdin_data=b"stdin-line\n",
            on_out=lambda s, x: out_s.append(x))
        self.assertEqual(rb, (5, None))
        self.assertEqual(rs, (5, None))
        self.assertEqual(b"".join(out_b), b"a b|c|hi there\nin:stdin-line\n")
        self.assertEqual(b"".join(out_s), b"".join(out_b))
        log = readtext(os.path.join(d, "ssh.log"))
        self.assertIn("StrictHostKeyChecking=no", log)
        self.assertIn("xnu@192.0.2.1", log)

    def test_ssh_timeout_and_lost(self):
        d = tmpdir(self, "tr2")
        fake = os.path.join(d, "ssh")
        with open(fake, "w") as f:
            f.write('#!/bin/bash\nfor a; do last=$a; done\nexec /bin/bash -c "$last"\n')
        os.chmod(fake, 0o755)
        t = xe.SshTransport("192.0.2.1", ssh_bin=fake, host_env=dict(BASE_ENV))
        self.assertEqual(t.run("sleep 5", timeout=0.3), (124, "timeout"))
        self.assertEqual(t.run("exit 255"), (255, "lost"))


# --------------------------------------------------------------------------- scheduler, CoW

class TestScheduler(unittest.TestCase):
    def test_c4a_highmem_16_layouts(self):
        slots, host, _ = rd.plan_slots(16, "4x3c")
        self.assertEqual([s.cpuset for s in slots], ["1-3", "4-6", "7-9", "10-12"])
        self.assertEqual(host, [0, 13, 14, 15])
        slots, host, _ = rd.plan_slots(16, "2x7c")
        self.assertEqual([s.cpuset for s in slots], ["1-7", "8-14"])
        self.assertEqual(host, [0, 15])
        slots, host, _ = rd.plan_slots(16, "2x6c")
        self.assertEqual([s.cpuset for s in slots], ["1-6", "7-12"])
        with self.assertRaises(rd.PlanError) as cm:
            rd.plan_slots(16, "4x4c")
        self.assertIn("4x4c", str(cm.exception))
        slots, host, _ = rd.plan_slots(32, "4x4c", min_host_cpus=2)
        self.assertEqual([s.cpuset for s in slots], ["1-4", "5-8", "9-12", "13-16"])

    def test_disjoint_cpus_nics_sockets_for_every_layout(self):
        for ncpu in (4, 8, 16, 32, 48):
            for n in range(1, 9):
                for c in range(1, 9):
                    try:
                        slots, host, _ = rd.plan_slots(ncpu, f"{n}x{c}c")
                    except rd.PlanError:
                        self.assertLess(ncpu - n * c, 2)   # plan_slots keeps >= 2 host CPUs by default
                        continue
                    seen = set(host)
                    for s in slots:
                        self.assertEqual(len(s.cpus), c)
                        self.assertFalse(seen & set(s.cpus))
                        seen |= set(s.cpus)
                    for attr in ("nic", "mac", "host_ip", "broker_sock", "chan", "subnet"):
                        vals = [getattr(s, attr) for s in slots]
                        self.assertEqual(len(set(vals)), len(vals), attr)
                    self.assertIn(0, host)

    def test_carve_budget_and_host_cpus(self):
        _, _, need = rd.plan_slots(16, "4x3c", ram_mb=7900, block_mb=32)
        self.assertEqual(need, 4 * 8064)
        with self.assertRaises(rd.PlanError):
            rd.plan_slots(16, "4x3c", ram_mb=7900, carve_mb=20000)
        slots, host, _ = rd.plan_slots(16, "2x7c", host_cpus="0,15", min_host_cpus=2)
        self.assertEqual(host, [0, 15])
        with self.assertRaises(rd.PlanError):
            rd.plan_slots(16, "2x7c", host_cpus="0", min_host_cpus=2)
        with self.assertRaises(rd.PlanError):
            rd.parse_layout("9x1c")
        self.assertEqual(rd.cpulist([0, 1, 2, 5, 7, 8]), "0-2,5,7-8")
        self.assertEqual(rd.parse_cpulist("0,13-15"), [0, 13, 14, 15])

    def test_slot_addresses(self):
        slots, _, _ = rd.plan_slots(16, "4x3c", run_dir="/run/x")
        s = slots[2]
        self.assertEqual((s.nic, s.host_ip, s.mac, s.broker_sock, s.chan),
                         ("xnu2", "192.168.79.1", "02:58:4e:55:00:03", "/run/x/agent-g2.sock", "/dev/xnu-g2-chan1"))
        self.assertEqual((s.leases, s.module, s.ko), ("/run/dnsmasq-xnu2.leases", "xnu2", "build/xnu-slot2/xnu-ko/xnu2.ko"))
        self.assertEqual((slots[0].module, slots[0].ko), ("xnu", "xnu-ko/xnu.ko"))


class TestCow(unittest.TestCase):
    class St:
        def __init__(self, free):
            self.f_bavail, self.f_frsize = free // 4096, 4096

    def test_choice(self):
        G = 1 << 30
        f = rd.choose_cow_backend
        self.assertEqual(f("auto", "/dev/shm", "/var/x", 4, 3 * G, G, statvfs=lambda p: self.St(20 * G),
                           reflink_probe=lambda d: True)["backend"], "shm")
        d = f("auto", "/dev/shm", "/var/x", 4, 3 * G, G, statvfs=lambda p: self.St(11 * G), reflink_probe=lambda d: True)
        self.assertEqual((d["backend"], d["dir"]), ("reflink", "/var/x"))
        self.assertEqual(f("auto", "/dev/shm", "/var/x", 4, 3 * G, G, statvfs=lambda p: self.St(11 * G),
                           reflink_probe=lambda d: False)["backend"], "disk")

        def boom(p):
            raise OSError(2, "no")
        self.assertEqual(f("auto", "/nope", "/var/x", 1, G, G, statvfs=boom, reflink_probe=lambda d: False)["backend"],
                         "disk")
        self.assertEqual(f("shm", "/dev/shm", "/var/x", 4, 3 * G, G, statvfs=lambda p: self.St(0))["backend"], "shm")

    def test_reflink_probe_is_safe(self):
        d = tmpdir(self, "rl")
        self.assertIn(rd.reflink_supported(d), (True, False))
        self.assertEqual(os.listdir(d), [])


# --------------------------------------------------------------------------- policy, watchdog, forensics

class TestPolicy(unittest.TestCase):
    def setUp(self):
        self.p = rd.RepoPolicy(["octo/*"])

    def test_allowlist(self):
        self.assertTrue(self.p.repo_allowed("octo/demo"))
        self.assertTrue(self.p.repo_allowed("OCTO/Widget"))
        for bad in ("evil/fork", "octox/agent-desktop", "octo", "octo/a/b", "", None, "octo/a b"):
            self.assertFalse(self.p.repo_allowed(bad), bad)
        with self.assertRaises(ValueError):
            rd.RepoPolicy(["octo/*; rm -rf /"])

    def run_obj(self, event, head, base="octo/demo", fork=None):
        return {"event": event, "repository": {"full_name": base},
                "head_repository": {"full_name": head, **({"fork": fork} if fork is not None else {})}}

    def test_runs(self):
        p = self.p
        self.assertTrue(p.run_allowed(self.run_obj("push", "octo/demo"))[0])
        self.assertTrue(p.run_allowed(self.run_obj("pull_request", "octo/demo"))[0])
        self.assertFalse(p.run_allowed(self.run_obj("pull_request", "evil/agent-desktop", fork=True))[0])
        self.assertFalse(p.run_allowed(self.run_obj("pull_request_target", "evil/agent-desktop"))[0])
        self.assertFalse(p.run_allowed(self.run_obj("push", "evil/fork", base="evil/fork"))[0])
        self.assertTrue(rd.RepoPolicy(["octo/*"], allow_forks=True).run_allowed(
            self.run_obj("pull_request", "evil/agent-desktop", fork=True))[0])

    def gate(self, repo, event="push", head=None, policy=None):
        d = tmpdir(self, "gate")
        g = os.path.join(d, "gate.sh")
        with open(g, "w") as f:
            f.write((policy or self.p).gate_script())
        env = dict(BASE_ENV, GITHUB_REPOSITORY=repo, GITHUB_EVENT_NAME=event)
        if head is not None:
            ev = os.path.join(d, "event.json")
            with open(ev, "w") as f:
                json.dump({"pull_request": {"head": {"repo": {"full_name": head}}}}, f)
            env["GITHUB_EVENT_PATH"] = ev
        return subprocess.run(["bash", g], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode

    def test_guest_gate_script(self):
        self.assertEqual(self.gate("octo/demo"), 0)
        self.assertEqual(self.gate("evil/fork"), 1)
        self.assertEqual(self.gate("octo/demo", "pull_request", "octo/demo"), 0)
        self.assertEqual(self.gate("octo/demo", "pull_request", "evil/agent-desktop"), 1)
        self.assertEqual(self.gate("octo/demo", "pull_request_target"), 1)   # no event file: refused
        forks = rd.RepoPolicy(["octo/*"], allow_forks=True)
        self.assertEqual(self.gate("octo/demo", "pull_request", "evil/x", policy=forks), 0)

    def test_cli_refuses_repo_outside_allowlist(self):
        d = tmpdir(self, "cli")
        g = golden(d)
        r = subprocess.run([sys.executable, RUNNERD, "--mode", "github-jit", "--repo", "evil/fork", "--dry-run",
                            "--golden", g], stderr=subprocess.PIPE, stdout=subprocess.PIPE, env=BASE_ENV)
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"not allowed", r.stderr)


class TestWatchdog(unittest.TestCase):
    def test_fires_once_per_idle_period(self):
        now = [1000.0]
        busy = [False]
        ran = []
        w = rd.IdleWatchdog(900, "poweroff", lambda: busy[0], clock=lambda: now[0], run=ran.append)
        now[0] += 899
        self.assertFalse(w.check())
        now[0] += 2
        self.assertTrue(w.check())
        self.assertEqual(ran, ["poweroff"])
        now[0] += 10
        self.assertFalse(w.check())   # re-armed
        busy[0] = True
        now[0] += 5000
        self.assertFalse(w.check())   # busy resets the clock
        busy[0] = False
        now[0] += 899
        self.assertFalse(w.check())
        now[0] += 1
        self.assertTrue(w.check())
        self.assertEqual(w.fired, 2)
        w.touch()
        self.assertFalse(w.check())

    def test_zero_disables(self):
        w = rd.IdleWatchdog(0, "x", lambda: False, clock=lambda: 1e9, run=lambda c: self.fail("ran"))
        self.assertFalse(w.check(now=1e12))


class TestForensics(unittest.TestCase):
    def test_png(self):
        d = tmpdir(self, "png")
        raw = os.path.join(d, "fb.raw")
        with open(raw, "wb") as f:
            f.write(bytes([10, 20, 30, 255]) * (8 * 4))
        out = os.path.join(d, "fb.png")
        self.assertTrue(rd.fb_to_png(raw, 8, 4, out))
        data = readtext(out, "rb")
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(struct.unpack(">II", data[16:24]), (8, 4))
        self.assertFalse(rd.fb_to_png(raw, 100, 100, out + "2"))

    def test_collect(self):
        d = tmpdir(self, "fx")
        root = os.path.join(d, "guest")
        rep = os.path.join(root, "Library", "Logs", "DiagnosticReports")
        os.makedirs(rep)
        with open(os.path.join(rep, "MyApp-2026-12-06.ips"), "w") as f:
            f.write('{"crash": true}')
        with open(os.path.join(rep, "ignored.txt"), "w") as f:
            f.write("x")
        con = os.path.join(d, "console.log")
        with open(con, "w") as f:
            f.write("boot\nuserspace panic: posix_spawn 14\n")
        raw = os.path.join(d, "fb.raw")
        with open(raw, "wb") as f:
            f.write(b"\x00\x00\xff\xff" * 16)
        fx = rd.Forensics(os.path.join(d, "out"), stream_url_cmd="echo https://stream.example/s{slot}")
        out = fx.collect("job-1", "job failed", console=con, dmesg_lines=["XNU panic x"],
                         transport=xe.LocalTransport(root, host_env=dict(BASE_ENV, HOME=root)), since=time.time() - 60,
                         fb=(raw, 4, 4), slot=3)
        m = readjson(os.path.join(out, "manifest.json"))
        names = {x["name"] for x in m["files"]}
        self.assertEqual(names, {"console.log", "dmesg.txt", "diagnostic-reports.tar", "framebuffer.png"})
        self.assertEqual(m["stream_url"], "https://stream.example/s3")
        with tarfile.open(os.path.join(out, "diagnostic-reports.tar")) as t:
            members = [x.name for x in t.getmembers()]
        self.assertTrue(any(x.endswith("MyApp-2026-12-06.ips") for x in members), members)
        self.assertFalse(any(x.endswith("ignored.txt") for x in members))

    def test_golden_dir_scan(self):
        d = tmpdir(self, "gs")
        with open(os.path.join(d, "mac.conf"), "w") as f:
            f.write("ROOT_UUID=x\n")
        self.assertEqual(rd.scan_golden_dir(d), [])
        with open(os.path.join(d, "notes.txt"), "w") as f:
            f.write("token ghp_" + "A" * 36 + "\n")
        self.assertEqual(len(rd.scan_golden_dir(d)), 1)


# --------------------------------------------------------------------------- the warm pool, end to end

class TestPool(unittest.TestCase):
    def test_acquire_release_recycle_and_isolation(self):
        pp = PoolProc(self, "--layout", "4x3c", "--warm", "headless=3,desktop=1", wait_warm=4)
        st = pp.status()
        self.assertEqual(st["host_cpus"], "0,13-15")
        self.assertEqual(sorted(s["cpus"] for s in st["slots"]), ["1-3", "10-12", "4-6", "7-9"])
        self.assertEqual(sorted(s["profile"] for s in st["slots"]), ["desktop", "headless", "headless", "headless"])
        self.assertTrue(all(s["transport"] == "broker" for s in st["slots"]))
        # four leases at once: four different slots, CPUs, links, sockets, directories
        ctls = [pp.ctl() for _ in range(4)]
        leases = [c.acquire("headless" if i < 3 else "desktop", 30, job=f"iso{i}") for i, c in enumerate(ctls)]
        self.assertEqual(len({l["slot"] for l in leases}), 4)
        self.assertTrue(all(l["pickup_s"] < 1.0 for l in leases), [l["pickup_s"] for l in leases])
        self.assertEqual(len({l["broker_sock"] for l in leases}), 4)
        self.assertEqual(len({l["env"]["XNU_HOST_IP"] for l in leases}), 4)
        for i, c in enumerate(ctls):
            rc, out, _ = c.capture(f'echo secret-{i} > mine.txt; echo "$HOME"')
            self.assertEqual(rc, 0)
        homes = set()
        for i, c in enumerate(ctls):
            rc, out, _ = c.capture('cat mine.txt; ls "$HOME"/xnu-ci/work | wc -l; echo "$HOME"')
            lines = out.decode().split()
            self.assertEqual(lines[0], f"secret-{i}")
            self.assertEqual(lines[1], "1", "another lease's work directory is visible")
            homes.add(lines[2])
        self.assertEqual(len(homes), 4)
        # release: the slot is stopped, its CoW discarded, and booted fresh (nothing of the job left)
        first = leases[0]
        ctls[0].release("ok")
        st = pp.wait_for(lambda s: s["slots"][first["slot"]]["state"] == "warm" and
                         s["slots"][first["slot"]]["boots"] >= 2, what="the slot's reboot")
        c = pp.ctl()
        lease = c.acquire("headless", 30)
        self.assertEqual(lease["slot"], first["slot"])   # the other headless slots are still leased
        rc, out, _ = c.capture('ls "$HOME"/xnu-ci/work | wc -l; cat "$HOME"/xnu-ci/work/*/mine.txt 2>/dev/null; true')
        self.assertEqual(out.decode().split(), ["1"], "the previous job's files survived the reset")
        for x in ctls[1:] + [c]:
            x.release("ok")
        recs = pp.telemetry()
        self.assertGreaterEqual(len(recs), 5)
        self.assertTrue(all(r["status"] == "ok" and r["transport"] == "broker" for r in recs))
        st = pp.status()
        self.assertEqual(st["latency"]["pickup_s"]["count"], 5)
        self.assertEqual(pp.stop(), 0)
        self.assertFalse(os.path.exists(pp.sock))
        self.assertFalse([n for n in os.listdir(os.path.join(pp.d, "shm")) if n.startswith("xnu-runnerd-")],
                         "slot directories left after stop")

    def test_recycle_after_scrubs_without_reboot(self):
        # --recycle-after 3: one guest serves 3 jobs (work dir scrubbed between them), then it is destroyed and rebooted
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--recycle-after", "3", wait_warm=1)
        for i in range(3):
            c = pp.ctl()
            c.acquire("headless", 30)
            rc, out, _ = c.capture('ls "$HOME"/xnu-ci/work 2>/dev/null | wc -l; touch "$HOME/marker-$XNU_CI_LEASE"; '
                                   'ls "$HOME" | grep -c marker-')
            self.assertEqual(out.decode().split(), ["1", str(i + 1)])   # work scrubbed, guest kept (not hermetic)
            c.release("ok")
            if i < 2:
                st = pp.wait_warm(1)
                self.assertEqual(st["slots"][0]["boots"], 1)
        st = pp.wait_for(lambda s: s["slots"][0]["boots"] == 2 and s["slots"][0]["state"] == "warm",
                         what="the reboot after the 3rd job")
        self.assertEqual(st["counts"].get("scrubs"), 2)
        c = pp.ctl()
        c.acquire("headless", 30)
        rc, out, _ = c.capture('ls "$HOME" | grep -c marker- || true')
        self.assertEqual(out.decode().split(), ["0"], "a fresh guest still has the old jobs' files")
        c.release("ok")

    def test_failed_job_forensics_and_boot_failure_recovery(self):
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=2", "--golden-desktop", "/nonexistent",
                      env={"XNU_RUNNERD_DRY_FAIL_SLOTS": "1:2"}, wait_warm=2)
        st = pp.status()
        self.assertEqual(st["slots"][1]["boots"], 1)
        self.assertGreaterEqual(st["counts"].get("boot_failures", 0), 2)
        fdirs = sorted(os.listdir(os.path.join(pp.logs, "forensics")))
        self.assertGreaterEqual(len([x for x in fdirs if x.startswith("boot-g1-")]), 1)
        c = pp.ctl()
        c.acquire("headless", 30, job="crashy")
        c.capture('mkdir -p "$HOME/Library/Logs/DiagnosticReports"; echo "{}" > '
                  '"$HOME/Library/Logs/DiagnosticReports/Crashy-1.ips"; exit 3')
        f = c.release("failed")
        self.assertTrue(f and os.path.isdir(f))
        m = readjson(os.path.join(f, "manifest.json"))
        self.assertEqual(m["job"], "crashy")
        self.assertIn("diagnostic-reports.tar", {x["name"] for x in m["files"]})
        self.assertIn("console.log", {x["name"] for x in m["files"]})

    def test_desktop_forensics_has_framebuffer(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "desktop=1", wait_warm=1)
        c = pp.ctl()
        lease = c.acquire("desktop", 30)
        f = c.release("failed")
        names = {x["name"] for x in readjson(os.path.join(f, "manifest.json"))["files"]}
        self.assertIn("framebuffer.png", names)
        png = readtext(os.path.join(f, "framebuffer.png"), "rb")[:24]
        self.assertEqual(struct.unpack(">II", png[16:24]), (1440, 900))
        self.assertEqual(lease["profile"], "desktop")

    def test_broker_falls_back_to_ssh_per_slot(self):
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=2", env={"XNU_RUNNERD_DRY_NO_BROKER_SLOTS": "1"},
                      wait_warm=2)
        tr = {s["slot"]: s["transport"] for s in pp.status()["slots"]}
        self.assertEqual(tr, {0: "broker", 1: "ssh"})
        ctls = [pp.ctl(), pp.ctl()]
        for c in ctls:
            c.acquire("headless", 30)
            rc, out, _ = c.capture("echo ok-$XNU_CI_SLOT")
            self.assertEqual(rc, 0)
            self.assertEqual(out.decode().strip(), f"ok-{c.lease['slot']}")

    def test_a_late_agent_takes_over_from_ssh(self):
        # macOS starts a /Library daemon (the agent) seconds after sshd answers: without --broker-wait-sec the slot
        # goes warm on SSH and changes to its broker once the agent says HELLO, unless a lease has it by then
        gate = os.path.join(tmpdir(self, "gate"), "agent-up")
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=2", "--broker-wait-sec", "0",
                      env={"XNU_RUNNERD_DRY_AGENT_GATE": gate}, wait_warm=2)
        self.assertEqual([s["transport"] for s in pp.status()["slots"]], ["ssh", "ssh"])
        c = pp.ctl()
        lease = c.acquire("headless", 30)   # leased on SSH: the lease keeps it
        self.assertEqual(lease["transport"], "local")   # (the dry run's stand-in for SSH)
        open(gate, "w").close()
        idle = 1 - lease["slot"]
        st = pp.wait_for(lambda st: st["slots"][idle]["transport"] == "broker", what="the idle slot on its broker")
        self.assertEqual(st["slots"][lease["slot"]]["transport"], "ssh")
        self.assertEqual(st["counts"]["agent_late"], 1)
        rc, out, _ = c.capture("echo ok-$XNU_CI_SLOT")
        self.assertEqual((rc, out.decode().strip()), (0, f"ok-{lease['slot']}"))
        c2 = pp.ctl()
        self.assertEqual(c2.acquire("headless", 30)["transport"], "broker")
        rc, out, _ = c2.capture("echo ok-$XNU_CI_SLOT")
        self.assertEqual((rc, out.decode().strip()), (0, f"ok-{idle}"))
        self.assertIn(f"slot {idle}: its agent answered", pp.log())

    def test_a_booting_slot_waits_for_its_agent(self):
        # SSH answers first (the agent is a /Library daemon macOS starts later): the slot stays booting, no lease gets
        # it on SSH, and it goes warm on its broker once the agent says HELLO within --broker-wait-sec
        gate = os.path.join(tmpdir(self, "gate"), "agent-up")
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--broker-wait-sec", "120",
                      env={"XNU_RUNNERD_DRY_AGENT_GATE": gate})
        st = pp.wait_for(lambda st: st["slots"][0]["awaiting_agent"], what="the slot waiting for its agent")
        self.assertEqual((st["slots"][0]["state"], st["slots"][0]["transport"]), ("booting", None))
        with self.assertRaises(ci.CtlError) as cm:
            pp.ctl().acquire("headless", 0.3)
        self.assertIn("no warm headless slot", str(cm.exception))
        open(gate, "w").close()
        st = pp.wait_warm(1)
        self.assertEqual(st["slots"][0]["transport"], "broker")
        self.assertFalse(st["slots"][0]["awaiting_agent"])
        self.assertEqual(st["counts"].get("agent_waited"), 1)
        self.assertNotIn("agent_late", st["counts"])
        self.assertNotIn("agent_wait_expired", st["counts"])
        self.assertRegex(pp.log(), r"slot 0: headless warm in [0-9.]+s \(broker; its agent answered [0-9.]+s after SSH\)")
        c = pp.ctl()
        self.assertEqual(c.acquire("headless", 30)["transport"], "broker")
        self.assertEqual(c.capture("echo ok")[:2], (0, b"ok\n"))

    def test_no_agent_within_the_wait_serves_on_ssh(self):
        # the agent does not answer within --broker-wait-sec: the slot serves on SSH, and changes to its broker when
        # the agent says HELLO later
        gate = os.path.join(tmpdir(self, "gate"), "agent-up")
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--broker-wait-sec", "0.2",
                      env={"XNU_RUNNERD_DRY_AGENT_GATE": gate}, wait_warm=1)
        st = pp.status()
        self.assertEqual(st["slots"][0]["transport"], "ssh")
        self.assertEqual(st["counts"].get("agent_wait_expired"), 1)
        self.assertIn("no agent", pp.log())
        open(gate, "w").close()
        st = pp.wait_for(lambda st: st["slots"][0]["transport"] == "broker", what="the slot on its broker")
        self.assertEqual(st["counts"]["agent_late"], 1)

    def test_broker_wait_is_checked(self):
        for bad in ("-1", "601", "x"):
            r = subprocess.run([sys.executable, RUNNERD, "--mode", "pool", "--dry-run", "--broker-wait-sec", bad],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=BASE_ENV, timeout=60)
            self.assertEqual(r.returncode, 2, (bad, r.stdout.decode()))

    def test_acquire_takes_a_broker_slot_first(self):
        # slot 0 has no agent (SSH only), slot 1 its broker: a lease gets slot 1 while it is warm, whichever is first
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=2", env={"XNU_RUNNERD_DRY_NO_BROKER_SLOTS": "0"},
                      wait_warm=2)
        for _ in range(3):
            pp.wait_warm(2)
            c = pp.ctl()
            lease = c.acquire("headless", 30)
            self.assertEqual((lease["slot"], lease["transport"]), (1, "broker"))
            c.release("ok")
            c.close()

    def test_transport_broker_required_fails_boot_without_agent(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--transport", "broker",
                      "--slot-max-failures", "1", env={"XNU_RUNNERD_DRY_NO_BROKER": "1"})
        st = pp.wait_for(lambda s: s["slots"][0]["state"] == "dead", what="the slot out of service")
        self.assertEqual(st["counts"]["boot_failures"], 1)

    def test_allowlist_enforced_on_acquire(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--allow-repo", "octo/*", wait_warm=1)
        c = pp.ctl()
        with self.assertRaises(ci.CtlError) as cm:
            c.acquire("headless", 10, repo="evil/fork")
        self.assertIn("not allowed", str(cm.exception))
        c.acquire("headless", 10, repo="octo/demo")
        c.release("ok")
        self.assertEqual(pp.status()["counts"].get("rejected"), 1)

    def test_golden_secrets_refused(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1",
                      home={"actions-runner/.credentials": ("{}", 0o600)})
        pp.p.wait(60)
        self.assertEqual(pp.p.returncode, 2)
        self.assertIn("carries secrets", pp.log())

    def test_idle_poweroff(self):
        d = tmpdir(self, "idle")
        mark = os.path.join(d, "powered-off")
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--idle-poweroff-min", "0.01",
                      "--poweroff-cmd", f"touch {mark}")
        deadline = time.monotonic() + 30
        while not os.path.exists(mark) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(os.path.exists(mark), "the idle watchdog did not fire")
        self.assertGreaterEqual(pp.status()["poweroffs"], 1)

    def test_github_runners_on_warm_slots_with_gate(self):
        # a stand-in runner: runs the job gate as the real one does, for the repository the "job" is from
        runner = ('#!/bin/bash\nread -r jit < /dev/stdin 2>/dev/null || true\n'
                  'echo "Running job: build ($XNU_DRY_JOB_REPO)"\n'
                  'GITHUB_REPOSITORY=$XNU_DRY_JOB_REPO GITHUB_EVENT_NAME=push "$ACTIONS_RUNNER_HOOK_JOB_STARTED" || exit 1\n'
                  'echo job-steps-ran\n')
        for repo, want in (("octo/demo", "ok"), ("evil/fork", "job_failed")):
            pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--github-repo", "octo/demo",
                          "--allow-repo", "octo/*", "--poll-interval", "0.5", env={"XNU_RUNNERD_DRY_QUEUED": "1", "XNU_DRY_JOB_REPO": repo},
                          home={"actions-runner/run.sh": (runner, 0o755)}, name="gh")
            pp.wait_for(lambda s: any(k.startswith("status_") for k in s["counts"]), what="a GitHub job")
            pp.stop()
            recs = [r for r in pp.telemetry() if (r.get("job") or "").startswith("github:")]
            self.assertTrue(recs)
            self.assertEqual(recs[0]["status"], want, repo)
            logs = "".join(readtext(os.path.join(pp.logs, f)) for f in os.listdir(pp.logs) if f.startswith("L"))
            self.assertNotIn("DRY-RUN-JIT-CONFIG", logs + pp.log())
            self.assertEqual("job-steps-ran" in logs, want == "ok")

    def test_cache_env_per_slot(self):
        d = tmpdir(self, "cenv")
        env_file = os.path.join(d, "cache.env")
        r = subprocess.run(["bash", CACHE, "--no-system", "--slots", "2", "--root", os.path.join(d, "srv"),
                            "--etc-dir", os.path.join(d, "etc"), "--emit-env", env_file], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, env=BASE_ENV)
        self.assertEqual(r.returncode, 0, r.stdout.decode())
        # a stand-in for --emit-guest-mount's script (the real one calls sudo mount_nfs): records what it was given
        mount = os.path.join(d, "mount.sh")
        with open(mount, "w") as f:
            f.write('#!/bin/bash\necho "$XNU_CACHE_NFS -> $XNU_CACHE_MOUNT" > "$HOME/cache-mounted"\n')
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=2", "--cache-env", env_file,
                      "--cache-mount-script", mount, wait_warm=2)
        ctls = [pp.ctl(), pp.ctl()]
        got = {}
        for c in ctls:
            lease = c.acquire("headless", 30, cache=True)
            rc, out, _ = c.capture('echo "$SCCACHE_REDIS_ENDPOINT $XNU_DERIVED_DATA $RUSTC_WRAPPER"; '
                                   'cat "$HOME/cache-mounted"')
            got[lease["slot"]] = out.decode().split()
        self.assertEqual(got[0], ["redis://192.168.77.1:6379", "/Volumes/xnu-work/derived-data", "sccache",
                                  "192.168.77.1:" + os.path.join(d, "srv", "cache"), "->", "/Volumes/xnu-cache"])
        self.assertEqual(got[1][:4], ["redis://192.168.78.1:6379", "/Volumes/xnu-work/derived-data", "sccache",
                                      "192.168.78.1:" + os.path.join(d, "srv", "cache")])
        self.assertGreaterEqual(pp.status()["counts"].get("cache_mounts", 0), 2)
        c = pp.ctl()   # without --cache: none of it
        for x in ctls:
            x.release("ok")
        pp.wait_warm(1)
        c.acquire("headless", 30)
        rc, out, _ = c.capture('echo "[$RUSTC_WRAPPER]"')
        self.assertEqual(out.decode().strip(), "[]")


    def test_a_slot_without_its_cache_mount_gets_no_volumes_path(self):
        # the mount failed (no sudoers rule in the image, the host's NFS down): CARGO_HOME, SCCACHE_DIR... would point
        # at root's /Volumes, where nothing is mounted; the lease keeps the rest (sccache over Redis)
        d = tmpdir(self, "cnomnt")
        env_file = os.path.join(d, "cache.env")
        r = subprocess.run(["bash", CACHE, "--no-system", "--slots", "1", "--root", os.path.join(d, "srv"),
                            "--etc-dir", os.path.join(d, "etc"), "--emit-env", env_file], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, env=BASE_ENV)
        self.assertEqual(r.returncode, 0, r.stdout.decode())
        mount = os.path.join(d, "mount.sh")
        with open(mount, "w") as f:
            f.write("#!/bin/bash\necho 'sudo: a password is required' >&2\nexit 1\n")
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--cache-env", env_file,
                      "--cache-mount-script", mount, wait_warm=1)
        self.assertEqual(pp.status()["counts"].get("cache_mount_failures"), 1)
        c = pp.ctl()
        c.acquire("headless", 30, cache=True)
        rc, out, _ = c.capture("env")
        env = dict(l.split("=", 1) for l in out.decode().splitlines() if "=" in l)
        self.assertEqual(env.get("SCCACHE_REDIS_ENDPOINT"), "redis://192.168.77.1:6379")
        self.assertEqual(env.get("RUSTC_WRAPPER"), "sccache")
        for k in ("CARGO_HOME", "SCCACHE_DIR", "XNU_DERIVED_DATA", "CCACHE_DIR", "XNU_CACHE_NFS", "XNU_WORK_MOUNT"):
            self.assertNotIn(k, env)
        self.assertNotIn("/Volumes/", out.decode())
        self.assertIn("its cache leases get no /Volumes path", pp.log())


class TestPoolJobTimeout(unittest.TestCase):
    def test_job_timeout_caps_pool_exec(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "2", wait_warm=1)
        t0 = time.monotonic()
        rc, out, err = run_ci(pp.sock, "run", "--", "sleep", "30", timeout=60)
        elapsed = time.monotonic() - t0
        self.assertEqual(rc, 124, (out, err))
        self.assertLess(elapsed, 10)
        counts = pp.status()["counts"]
        self.assertEqual(counts.get("status_timeout"), 1)
        self.assertEqual(counts.get("exec_timeouts"), 1)
        rec = pp.telemetry()[-1]
        self.assertEqual(rec["status"], "timeout")
        self.assertTrue(rec["forensics"] and os.path.isdir(rec["forensics"]))

    def test_timed_out_lease_released_ok_is_recorded_timeout(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "2",
                      "--recycle-after", "3", wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        rc, why, _ = c.exec("sleep 30", timeout=0)
        self.assertEqual((rc, why), (124, "timeout"))
        f = c.release("ok")
        self.assertTrue(f and os.path.isdir(f))
        self.assertEqual(pp.telemetry()[-1]["status"], "timeout")
        st = pp.wait_for(lambda s: s["slots"][0]["boots"] == 2 and s["slots"][0]["state"] == "warm",
                         timeout=10, what="the timed-out slot rebuilt")
        self.assertIsNone(st["counts"].get("scrubs"))

    def test_exec_after_deadline_is_refused(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "1", wait_warm=1)
        before = os.path.join(pp.d, "before")
        after = os.path.join(pp.d, "after")
        c = pp.ctl()
        c.acquire("headless", 30)
        rc, why, _ = c.exec(f"touch {before}; sleep 30", timeout=0)
        self.assertEqual((rc, why), (124, "timeout"))
        self.assertTrue(os.path.exists(before))
        rc, why, _ = c.exec(f"touch {after}", timeout=0)
        self.assertEqual((rc, why), (124, "timeout"))
        self.assertFalse(os.path.exists(after))
        counts = pp.status()["counts"]
        self.assertEqual(counts.get("execs"), 1)
        self.assertEqual(counts.get("exec_timeouts"), 2)
        c.release("ok")

    def test_idle_lease_is_released_after_deadline(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "1",
                      "--recycle-after", "3", env={"XNU_RUNNERD_DRY_LEASE_GRACE_S": "1"}, wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        st = pp.wait_for(lambda s: s["counts"].get("status_timeout") == 1, timeout=10,
                         what="the idle lease released as timeout")
        recs = pp.telemetry()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["status"], "timeout")
        self.assertEqual(recs[0]["ended_by"], "job_timeout")
        self.assertIn("after its deadline (ended by job_timeout): released", pp.log())
        self.assertTrue(recs[0]["forensics"] and os.path.isdir(recs[0]["forensics"]))
        rc, why, _ = c.exec("echo late", timeout=0)
        self.assertEqual((rc, why), (124, "timeout"))
        self.assertFalse(c.release("ok"))
        self.assertEqual(len(pp.telemetry()), 1)
        st = pp.wait_for(lambda s: s["slots"][0]["boots"] == 2 and s["slots"][0]["state"] == "warm",
                         timeout=10, what="the idle lease's slot rebuilt")
        self.assertIsNone(st["counts"].get("scrubs"))

    def test_release_spanning_the_grace_keeps_the_worker_quiet(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "1",
                      env={"XNU_RUNNERD_DRY_LEASE_GRACE_S": "1", "XNU_RUNNERD_DRY_FORENSICS_S": "2.5"}, wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        rc, why, _ = c.exec("sleep 30", timeout=0)
        self.assertEqual((rc, why), (124, "timeout"))
        f = c.release("failed")
        self.assertTrue(f and os.path.isdir(f))
        self.assertEqual(pp.log().count("still held"), 0)
        recs = pp.telemetry()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["status"], "failed")
        self.assertGreaterEqual(recs[0]["lease_s"], 2)
        counts = pp.status()["counts"]
        self.assertEqual(counts.get("status_failed"), 1)
        self.assertNotIn("status_timeout", counts)
        pp.wait_for(lambda s: s["slots"][0]["boots"] == 2 and s["slots"][0]["state"] == "warm",
                    timeout=10, what="the failed lease's slot rebuilt")

    def test_ok_release_past_the_deadline_is_recorded_timeout(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "1",
                      "--recycle-after", "3", wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        time.sleep(1.2)
        f = c.release("ok")
        self.assertTrue(f and os.path.isdir(f))
        self.assertEqual(pp.telemetry()[-1]["status"], "timeout")
        st = pp.wait_for(lambda s: s["slots"][0]["boots"] == 2 and s["slots"][0]["state"] == "warm",
                         timeout=10, what="the timed-out slot rebuilt")
        self.assertIsNone(st["counts"].get("scrubs"))

    def test_failed_daemon_release_still_rebuilds_the_slot(self):
        d = tmpdir(self, "badtele")
        with open(os.path.join(d, "file"), "w"):
            pass
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "1", "--telemetry-log",
                      os.path.join(d, "file", "t.jsonl"), env={"XNU_RUNNERD_DRY_LEASE_GRACE_S": "1"}, wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        self.assertFalse(os.path.exists(pp.tele))
        pp.wait_for(lambda s: s["slots"][0]["boots"] == 2 and s["slots"][0]["state"] == "warm",
                    timeout=10, what="the slot rebuilt after its release failed")
        self.assertFalse(os.path.exists(pp.tele))
        log = pp.log()
        self.assertIn("its release after the job timeout failed", log)
        self.assertIn("Traceback", log)

    def test_lost_exec_after_the_daemon_released_the_lease_revives_nothing(self):
        revived = []

        def revive(slot):
            revived.append(slot.spec.id)
            return True

        pool = types.SimpleNamespace(touch=lambda: None, cond=threading.Condition(), leases={},
                                     counts=collections.Counter(), hist={"exec_s": rd.Hist()},
                                     backend=types.SimpleNamespace(revive_broker=revive))
        slot = types.SimpleNamespace(spec=types.SimpleNamespace(id=0))
        lease = types.SimpleNamespace(id="L1", slot=slot, deadline=None, env={"XNU_CI_WORK": "/w"}, failed_execs=0,
                                      timed_out=False, lost=0, protected_env={})

        def lost_after_release(*args, **kw):
            pool.leases.pop("L1", None)
            return 1, "lost"

        slot.transport = types.SimpleNamespace(name="broker", run=lost_after_release)
        pool.leases["L1"] = lease
        r = rd.Pool.exec(pool, lease, "echo hi")
        self.assertEqual(r[:2], (1, "lost"))
        self.assertEqual(revived, [])
        self.assertNotIn("sessions_lost", pool.counts)
        self.assertEqual(lease.lost, 0)

        def still_lost(*args, **kw):
            return 1, "lost"

        slot.transport = types.SimpleNamespace(name="broker", run=still_lost)
        pool.leases["L1"] = lease
        r = rd.Pool.exec(pool, lease, "echo hi")
        self.assertEqual(r[:2], (1, "lost"))
        self.assertEqual(revived, [0])
        self.assertEqual(pool.counts["sessions_lost"], 1)
        self.assertEqual(lease.lost, 1)

    def test_job_timeout_zero_is_unlimited(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "0",
                      env={"XNU_RUNNERD_DRY_LEASE_GRACE_S": "0.5"}, wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        time.sleep(2.6)
        rc, why, _ = c.exec("echo hi", timeout=0)
        self.assertEqual((rc, why), (0, None))
        c.release("ok")
        self.assertEqual(pp.telemetry()[-1]["status"], "ok")
        counts = pp.status()["counts"]
        self.assertNotIn("exec_timeouts", counts)
        self.assertNotIn("status_timeout", counts)


class TestPoolGuestMaxAge(unittest.TestCase):
    # a guest is never kept past --guest-max-age (a macOS guest with simulators does not give memory back)

    def test_old_guest_is_booted_again_not_scrubbed(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--recycle-after", "5", "--guest-max-age", "1",
                      "--guest-min-left", "0", wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        time.sleep(1.2)
        c.release("ok")
        st = pp.wait_for(lambda s: s["slots"][0]["boots"] == 2 and s["slots"][0]["state"] == "warm", timeout=10,
                         what="the old guest booted again")
        self.assertIsNone(st["counts"].get("scrubs"))
        # its lease ended at the guest's limit: rebuilt as a timed-out lease's guest, not as an age recycle
        rec = pp.telemetry()[-1]
        self.assertEqual((rec["status"], rec["ended_by"]), ("timeout", "guest_max_age"))

    def test_young_guest_is_scrubbed(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--recycle-after", "5", "--guest-max-age", "2",
                      "--guest-min-left", "0", wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        c.release("ok")
        st = pp.wait_for(lambda s: s["counts"].get("scrubs") == 1 and s["slots"][0]["state"] == "warm", timeout=10,
                         what="the scrub")
        self.assertEqual(st["slots"][0]["boots"], 1)
        self.assertIsNone(st["counts"].get("recycled_for_age"))

    def test_idle_warm_guest_is_booted_again(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--guest-max-age", "1", "--guest-min-left", "0",
                      wait_warm=1)
        self.assertEqual(pp.status()["guest_max_age_s"], 1)
        st = pp.wait_for(lambda s: s["slots"][0]["boots"] >= 2 and s["slots"][0]["state"] == "warm", timeout=10,
                         what="the idle guest booted again")
        self.assertLess(st["slots"][0]["guest_age_s"], 1)
        self.assertGreaterEqual(st["counts"].get("recycled_for_age"), 1)

    def test_zero_is_no_limit(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--recycle-after", "5", "--guest-max-age", "0",
                      wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        time.sleep(1.2)
        c.release("ok")
        st = pp.wait_for(lambda s: s["counts"].get("scrubs") == 1 and s["slots"][0]["state"] == "warm", timeout=10,
                         what="the scrub")
        self.assertEqual(st["guest_max_age_s"], 0)
        self.assertEqual(st["slots"][0]["boots"], 1)
        self.assertGreaterEqual(st["slots"][0]["guest_age_s"], 1.1)
        self.assertIsNone(st["counts"].get("recycled_for_age"))

    def test_scrub_keeps_the_guest_age(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--recycle-after", "5", "--guest-max-age", "2",
                      "--guest-min-left", "0", wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        time.sleep(0.5)
        before = pp.status()["slots"][0]["guest_age_s"]
        self.assertGreaterEqual(before, 0.4)
        c.release("ok")
        st = pp.wait_for(lambda s: s["counts"].get("scrubs") == 1 and s["slots"][0]["state"] == "warm", timeout=10,
                         what="the scrub")
        self.assertEqual(st["slots"][0]["boots"], 1)
        self.assertGreaterEqual(st["slots"][0]["guest_age_s"], before)

    def test_acquire_skips_a_guest_at_the_limit(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--recycle-after", "5", "--guest-max-age", "1",
                      "--guest-min-left", "0", wait_warm=1)
        time.sleep(1.0)
        c = pp.ctl()
        lease = c.acquire("headless", 30)
        slot = pp.status()["slots"][lease["slot"]]
        self.assertEqual(slot["lease"], lease["lease"])
        self.assertGreaterEqual(slot["boots"], 2)
        self.assertLess(slot["guest_age_s"], 1)
        c.release("ok")

        # the same in-process, before any worker recycles the old guest: it is skipped, never leased
        def warm(age):
            return types.SimpleNamespace(state=rd.WARM, profile=types.SimpleNamespace(name="headless"), transport=None,
                                         uses=0, last_repo=None, booted_at=rd.mono() - age)
        old, young = warm(1.0), warm(0.0)
        pool = types.SimpleNamespace(profiles={"headless": None}, on_demand_refusal=lambda name: None,
                                     cond=threading.Condition(), waiting=collections.Counter(), stopping=False,
                                     a=types.SimpleNamespace(guest_max_age=1, guest_min_left=0), slots=[old, young],
                                     _lease=lambda s, *args: s)
        pool.too_old = lambda s, left=0: rd.Pool.too_old(pool, s, left)
        self.assertIs(rd.Pool.acquire(pool, "headless", 5), young)
        pool.slots = [old]
        with self.assertRaises(TimeoutError):
            rd.Pool.acquire(pool, "headless", 0.3)

    def test_negative_is_refused(self):
        r = subprocess.run([sys.executable, RUNNERD, "--mode", "pool", "--dry-run", "--guest-max-age", "-1"],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=BASE_ENV, timeout=60)
        self.assertEqual(r.returncode, 2, r.stdout.decode())
        self.assertIn("invalid numeric option", r.stdout.decode())

class TestPoolLeaseGuestAge(unittest.TestCase):
    # a lease ends when its guest reaches --guest-max-age, whatever time its job has left

    def cut(self, pp, limit):
        c = pp.ctl()
        lease = c.acquire("headless", 30)
        self.assertEqual(lease["deadline_by"], limit)
        age = pp.status()["slots"][lease["slot"]]["guest_age_s"]
        rc, why, elapsed = c.exec("sleep 10", timeout=0)
        self.assertEqual((rc, why), (124, "timeout"))
        c.release("ok")
        rec = pp.telemetry()[-1]
        self.assertEqual((rec["status"], rec["ended_by"]), ("timeout", limit))
        self.assertIn(f"ended by {limit}", pp.log())
        return age, elapsed

    def test_guest_age_cuts_a_lease_before_its_job_timeout(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "60", "--guest-max-age", "3",
                      "--guest-min-left", "0", wait_warm=1)
        age, elapsed = self.cut(pp, "guest_max_age")
        self.assertAlmostEqual(age + elapsed, 3, delta=0.7)
        pp.wait_for(lambda s: s["slots"][0]["boots"] == 2 and s["slots"][0]["state"] == "warm", timeout=10,
                    what="the slot booted again")

    def test_job_timeout_still_cuts_first(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "2", "--guest-max-age", "60",
                      "--guest-min-left", "0", wait_warm=1)
        _, elapsed = self.cut(pp, "job_timeout")
        self.assertAlmostEqual(elapsed, 2, delta=0.7)

    def test_guest_age_alone_without_job_timeout(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "0", "--guest-max-age", "3",
                      "--guest-min-left", "0", wait_warm=1)
        age, elapsed = self.cut(pp, "guest_max_age")
        self.assertAlmostEqual(age + elapsed, 3, delta=0.7)

    def test_zero_keeps_the_old_deadlines(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "1", "--guest-max-age", "0",
                      wait_warm=1)
        _, elapsed = self.cut(pp, "job_timeout")
        self.assertAlmostEqual(elapsed, 1, delta=0.7)
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "0", "--guest-max-age", "0",
                      wait_warm=1, name="nolimit")
        c = pp.ctl()
        self.assertIsNone(c.acquire("headless", 30)["deadline_by"])
        self.assertEqual(c.exec("sleep 0.2", timeout=0)[:2], (0, None))
        c.release("ok")
        rec = pp.telemetry()[-1]
        self.assertEqual((rec["status"], rec["ended_by"]), ("ok", None))

    def test_guest_near_the_limit_is_not_leased(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--guest-max-age", "4", "--guest-min-left", "3",
                      wait_warm=1)
        first = pp.status()["slots"][0]
        time.sleep(2)
        c = pp.ctl()
        lease = c.acquire("headless", 30)
        slot = pp.status()["slots"][lease["slot"]]
        self.assertGreater(slot["boots"], first["boots"])
        self.assertLess(slot["guest_age_s"], 1)
        self.assertGreaterEqual(pp.status()["counts"].get("recycled_for_age"), 1)
        c.release("ok")

    def test_bad_min_left_is_refused(self):
        for args in (["--guest-max-age", "60", "--guest-min-left", "60"],
                     ["--guest-max-age", "60", "--guest-min-left", "61"], ["--guest-min-left", "-1"]):
            r = subprocess.run([sys.executable, RUNNERD, "--mode", "pool", "--dry-run", *args],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=BASE_ENV, timeout=60)
            self.assertEqual(r.returncode, 2, (args, r.stdout.decode()))
            self.assertIn("--guest-min-left" if args[0] == "--guest-max-age" else "invalid numeric option",
                          r.stdout.decode())



class TestPoolWhichLimit(unittest.TestCase):
    # the client is told which limit cut its job: the job timeout, or its guest's --guest-max-age

    def run_raw(self, pp, script):
        c = pp.ctl()
        c.acquire("headless", 30)
        c._send({"op": "exec", "script": script, "env": {}, "timeout": 0, "args": [], "workspace": False})
        while True:
            m = c._recv()
            if m.get("ev") == "exit":
                break
        return m, c.call({"op": "release", "status": "ok"})

    def released_line(self, pp):
        lines = [l for l in pp.log().splitlines() if ": released (" in l]
        self.assertEqual(len(lines), 1, lines)
        return lines[0]

    def cut(self, pp, limit):
        ev, rel = self.run_raw(pp, "sleep 10")
        self.assertEqual((ev["rc"], ev["reason"], ev.get("ended_by")), (124, "timeout", limit))
        self.assertEqual(rel.get("ended_by"), limit)
        self.assertRegex(self.released_line(pp), rf"released \(timeout\) after [\d.]+s, ended by {limit}$")

    def test_guest_age_is_named(self):
        self.cut(PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "60", "--guest-max-age",
                          "3", "--guest-min-left", "0", wait_warm=1), "guest_max_age")

    def test_job_timeout_is_named(self):
        self.cut(PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "2", "--guest-max-age",
                          "60", "--guest-min-left", "0", wait_warm=1), "job_timeout")

    def test_job_that_ends_by_itself_names_nothing(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "60", "--guest-max-age", "60",
                      "--guest-min-left", "0", wait_warm=1)
        ev, rel = self.run_raw(pp, "true")
        self.assertEqual((ev["rc"], ev["reason"]), (0, None))
        self.assertNotIn("ended_by", ev)
        self.assertNotIn("ended_by", rel)
        self.assertRegex(self.released_line(pp), r"released \(ok\) after [\d.]+s$")

    def test_xnu_ci_run_says_the_guest_age_cut_it(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "60", "--guest-max-age", "3",
                      "--guest-min-left", "0", wait_warm=1)
        rc, _, err = run_ci(pp.sock, "run", "--", "sleep", "10")
        self.assertEqual(rc, 124, err)
        lines = [l for l in err.splitlines() if l.startswith("xnu-ci: job cut after ")]
        self.assertEqual(len(lines), 1, err)
        self.assertRegex(lines[0], r"^xnu-ci: job cut after [\d.]+s: the guest reached its age limit "
                                   r"\(--guest-max-age\); run it again, it gets a fresh guest$")

    def test_exec_cut_by_its_own_timeout_names_nothing(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "60", "--guest-max-age", "60",
                      "--guest-min-left", "0", wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        c._send({"op": "exec", "script": "sleep 10", "env": {}, "timeout": 1, "args": [], "workspace": False})
        while True:
            ev = c._recv()
            if ev.get("ev") == "exit":
                break
        self.assertEqual((ev["rc"], ev["reason"]), (124, "timeout"))
        self.assertNotIn("ended_by", ev)
        self.assertNotIn("ended_by", c.call({"op": "release", "status": "timeout"}))

    def test_xnu_ci_run_says_the_job_timeout_cut_it(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "2", "--guest-max-age", "60",
                      "--guest-min-left", "0", wait_warm=1)
        rc, _, err = run_ci(pp.sock, "run", "--", "sleep", "10")
        self.assertEqual(rc, 124, err)
        lines = [l for l in err.splitlines() if l.startswith("xnu-ci: job cut after ")]
        self.assertEqual(len(lines), 1, err)
        self.assertRegex(lines[0], r"^xnu-ci: job cut after [\d.]+s: the job timeout$")


class TestPoolBackendSeams(unittest.TestCase):
    # a backend whose guests are born before their slot goes warm (a forked guest's age counts from its parent's boot),
    # and whose warm guest can be gone with no lease talking to it

    def test_born_at_recycles_an_idle_guest_by_its_birth(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--guest-max-age", "60",
                      "--guest-min-left", "0", env={"XNU_RUNNERD_DRY_BORN_AGO_S": "59"})
        st = pp.wait_warm(1)
        self.assertGreaterEqual(st["slots"][0]["guest_age_s"], 59)
        st = pp.wait_for(lambda s: s["slots"][0]["boots"] >= 2 and s["slots"][0]["state"] == "warm", timeout=10,
                         what="the idle guest born 59s before it went warm booted again")
        self.assertGreaterEqual(st["counts"].get("recycled_for_age"), 1)

    def test_born_at_cuts_a_lease_at_the_guest_max_age(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--job-timeout", "120", "--guest-max-age", "60",
                      "--guest-min-left", "0", env={"XNU_RUNNERD_DRY_BORN_AGO_S": "57"}, wait_warm=1)
        c = pp.ctl()
        lease = c.acquire("headless", 30)
        self.assertEqual(lease["deadline_by"], "guest_max_age")
        age = pp.status()["slots"][lease["slot"]]["guest_age_s"]
        self.assertGreaterEqual(age, 57)
        rc, why, elapsed = c.exec("sleep 10", timeout=0)
        self.assertEqual((rc, why), (124, "timeout"))
        # the daemon's own clocks: the guest's age once the exec ended is at least the max age (status rounds to
        # 0.1s), and the exec (timed by the daemon) ended well before its 10s sleep, which load cannot shorten
        self.assertGreaterEqual(pp.status()["slots"][lease["slot"]]["guest_age_s"], 59.9)
        self.assertLess(elapsed, 9)
        c.release("ok")
        rec = pp.telemetry()[-1]
        self.assertEqual((rec["status"], rec["ended_by"]), ("timeout", "guest_max_age"))

    def test_a_gone_warm_guest_is_rebuilt_before_a_job_gets_it(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", env={"XNU_RUNNERD_DRY_LOST_SLOTS": "0:1"})
        st = pp.wait_for(lambda s: s["slots"][0]["boots"] == 2 and s["slots"][0]["state"] == "warm", timeout=10,
                         what="the gone guest rebuilt")
        self.assertEqual(st["counts"].get("sessions_lost"), 1)
        self.assertEqual(st["counts"].get("resets"), 1)
        self.assertIsNone(st["counts"].get("leases"))
        self.assertIn("slot 0: its warm guest is gone (lost): booted fresh", pp.log())
        c = pp.ctl()
        lease = c.acquire("headless", 30)
        slot = pp.status()["slots"][lease["slot"]]
        self.assertEqual((slot["slot"], slot["boots"]), (0, 2))
        self.assertEqual(c.exec("echo hi", timeout=30)[:2], (0, None))
        c.release("ok")
        self.assertEqual(pp.telemetry()[-1]["sessions_lost"], 0)

    def test_a_slot_whose_guests_are_all_gone_once_warm_goes_out_of_service(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--slot-max-failures", "3",
                      env={"XNU_RUNNERD_DRY_LOST_SLOTS": "0:99"})
        st = pp.wait_for(lambda s: s["slots"][0]["state"] == "dead", timeout=20, what="the slot out of service")
        self.assertEqual((st["slots"][0]["boots"], st["slots"][0]["fails"]), (3, 3))
        self.assertEqual(st["counts"].get("sessions_lost"), 3)
        self.assertIn("slot 0: out of service after 3 failure(s)", pp.log())

    def test_a_guest_born_too_old_fails_its_boot_until_out_of_service(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--guest-max-age", "60",
                      "--guest-min-left", "0", "--slot-max-failures", "2", env={"XNU_RUNNERD_DRY_BORN_AGO_S": "61"})
        st = pp.wait_for(lambda s: s["slots"][0]["state"] == "dead", timeout=20, what="the slot out of service")
        self.assertEqual((st["slots"][0]["boots"], st["slots"][0]["fails"]), (0, 2))
        self.assertEqual(st["counts"].get("boot_failures"), 2)
        self.assertIsNone(st["counts"].get("recycled_for_age"))
        self.assertIn("its guest was born 61s ago and the limit is 60s", pp.log())
        self.assertIn("slot 0: out of service after 2 failure(s)", pp.log())

    def test_a_guest_gone_after_it_served_a_job_is_no_failure(self):
        gone = os.path.join(tmpdir(self, "alive"), "gone")
        # --recycle-after 3: the guest is scrubbed after its job and stays warm, with one use
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--slot-max-failures", "1",
                      "--recycle-after", "3", env={"XNU_RUNNERD_DRY_ALIVE_FILE": gone}, wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30)
        self.assertEqual(c.exec("echo hi", timeout=30)[:2], (0, None))
        c.release("ok")
        st = pp.wait_warm(1)
        self.assertEqual((st["slots"][0]["boots"], st["slots"][0]["uses"]), (1, 1))
        with open(gone, "w") as f:
            f.write("gone\n")
        st = pp.wait_for(lambda s: s["counts"].get("sessions_lost") == 1 and s["slots"][0]["boots"] == 2 and
                         s["slots"][0]["state"] == "warm", timeout=10, what="the gone guest that served a job rebuilt")
        self.assertEqual((st["slots"][0]["fails"], st["counts"].get("sessions_lost")), (0, 1))
        self.assertNotIn("out of service", pp.log())

    def test_a_born_at_that_is_no_finite_past_time_fails_the_boot(self):
        for ago, shown in (("nan", "gave nan:"), ("-5", "at or before the slot went warm")):
            pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--slot-max-failures", "1",
                          env={"XNU_RUNNERD_DRY_BORN_AGO_S": ago}, name=f"born{ago}")
            st = pp.wait_for(lambda s: s["slots"][0]["state"] == "dead", timeout=20, what="the slot out of service")
            self.assertEqual((st["slots"][0]["boots"], st["counts"].get("boot_failures")), (0, 1))
            self.assertIsNone(st["slots"][0]["guest_age_s"])
            log = pp.log()
            self.assertIn("BootFailed: the backend's born_at gave ", log)
            self.assertIn(shown, log)

    def test_a_liveness_check_that_raises_counts_the_guest_gone(self):
        gone = os.path.join(tmpdir(self, "alive"), "gone")
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", env={"XNU_RUNNERD_DRY_ALIVE_FILE": gone},
                      wait_warm=1)
        with open(gone, "w") as f:
            f.write("raise\n")
        st = pp.wait_for(lambda s: s["slots"][0]["boots"] == 2 and s["slots"][0]["state"] == "warm", timeout=10,
                         what="the guest whose check raised rebuilt by its worker")
        self.assertEqual(st["counts"].get("sessions_lost"), 1)
        log = pp.log()
        self.assertIn("slot 0: the backend's liveness check raised: its guest counts as gone", log)
        self.assertIn("RuntimeError: dry alive() told to raise", log)


class TestPoolExpectedRunTime(unittest.TestCase):
    # a job is not started on a guest that cannot finish it: an acquire's need_s is the time its guest must have left

    def at_age(self, pp, age):
        """Waits until slot 0's guest is AGE seconds old."""
        time.sleep(max(0.0, age - pp.status()["slots"][0]["guest_age_s"]))

    def test_default_min_left_is_a_sixth_of_the_max_age(self):
        self.assertEqual(PoolProc(self, "--layout", "1x3c", "--warm", "headless=0").status()["guest_min_left_s"],
                         3600)
        self.assertEqual(PoolProc(self, "--layout", "1x3c", "--warm", "headless=0", "--guest-max-age", "60",
                                  name="sixty").status()["guest_min_left_s"], 10)

    def test_need_gets_a_fresh_guest(self):
        args = ("--layout", "1x3c", "--warm", "headless=1", "--guest-max-age", "8", "--guest-min-left", "1")
        need, plain = PoolProc(self, *args, wait_warm=1), PoolProc(self, *args, wait_warm=1, name="plain")
        self.at_age(need, 4)
        self.at_age(plain, 4)
        c = need.ctl()
        t0 = time.monotonic()
        lease = c.acquire("headless", 30, need_s=6)
        self.assertLess(time.monotonic() - t0, 2)   # not left waiting until --guest-min-left recycles the guest
        st = need.status()
        self.assertLess(st["slots"][lease["slot"]]["guest_age_s"], 2)
        self.assertEqual(st["slots"][lease["slot"]]["boots"], 2)
        self.assertEqual(st["counts"].get("recycled_for_age"), 1)
        c.release("ok")
        c = plain.ctl()
        lease = c.acquire("headless", 30)
        st = plain.status()
        self.assertGreaterEqual(st["slots"][lease["slot"]]["guest_age_s"], 3.5)
        self.assertEqual(st["slots"][lease["slot"]]["boots"], 1)
        self.assertIsNone(st["counts"].get("recycled_for_age"))
        c.release("ok")

    def test_bad_need_is_refused(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--guest-max-age", "8", "--guest-min-left", "1",
                      wait_warm=1)
        c = pp.ctl()
        t0 = time.monotonic()
        with self.assertRaises(ci.CtlError) as e:
            c.acquire("headless", 30, need_s=9)
        self.assertLess(time.monotonic() - t0, 1)
        self.assertRegex(str(e.exception), r"\b9\b.*--guest-max-age 8\b")
        for bad in (-1, "x", 1.5, True):
            with self.assertRaises(ci.CtlError) as e:
                c.acquire("headless", 30, need_s=bad)
            self.assertIn("need_s", str(e.exception))
        rc, _, err = run_ci(pp.sock, "run", "--expect", "9", "--", "true")
        self.assertNotEqual(rc, 0, err)
        self.assertRegex(err, r"\b9\b.*--guest-max-age 8\b")
        self.assertEqual(pp.status()["slots"][0]["boots"], 1)

    def test_no_max_age_ignores_need(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--guest-max-age", "0", wait_warm=1)
        self.assertEqual(pp.status()["guest_min_left_s"], 0)
        c = pp.ctl()
        lease = c.acquire("headless", 30, need_s=999999)
        st = pp.status()
        self.assertEqual(st["slots"][lease["slot"]]["boots"], 1)
        self.assertIsNone(st["counts"].get("recycled_for_age"))
        c.release("ok")
        rc, _, err = run_ci(pp.sock, "run", "--expect", "999999", "--", "true")
        self.assertEqual(rc, 0, err)

    def test_need_recycles_only_the_warm_guest(self):
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=2", "--guest-max-age", "8", "--guest-min-left", "1",
                      wait_warm=2)
        held = pp.ctl().acquire("headless", 30)
        self.at_age(pp, 4)
        c = pp.ctl()
        t0 = time.monotonic()
        lease = c.acquire("headless", 30, need_s=6)
        self.assertLess(time.monotonic() - t0, 2)   # not left waiting until --guest-min-left recycles the guest
        self.assertNotEqual(lease["slot"], held["slot"])
        st = pp.status()
        self.assertEqual(st["slots"][held["slot"]]["boots"], 1)
        self.assertEqual(st["slots"][held["slot"]]["lease"], held["lease"])
        self.assertEqual(st["slots"][lease["slot"]]["boots"], 2)
        self.assertLess(st["slots"][lease["slot"]]["guest_age_s"], 2)
        self.assertEqual(st["counts"].get("recycled_for_age"), 1)
        c.release("ok")


class TestPoolNeedBounds(unittest.TestCase):
    # what an acquire's need_s can make the pool do: no guest is destroyed for a need it could have met moments ago

    ARGS = ("--guest-max-age", "8", "--guest-min-left", "2")

    def warm_slot(self, pp):
        return next(s for s in pp.status()["slots"] if s["state"] == "warm")

    def at_age(self, pp, slot, age):
        time.sleep(max(0.0, age - pp.status()["slots"][slot]["guest_age_s"]))

    def test_need_over_max_age_less_min_left_is_refused(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", *self.ARGS, wait_warm=1)
        c = pp.ctl()
        t0 = time.monotonic()
        with self.assertRaises(ci.CtlError) as e:
            c.acquire("headless", 30, need_s=7)
        self.assertLess(time.monotonic() - t0, 1)
        self.assertRegex(str(e.exception), r"need_s 7\b.*--guest-max-age 8\b.*--guest-min-left 2\b.*\b6\b")
        c.acquire("headless", 30, need_s=6)
        c.release("ok")

    def test_need_types(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", *self.ARGS, wait_warm=1)
        c = pp.ctl()
        for bad in (False, True, "", [], {}, -0.0, 5.0):
            with self.assertRaises(ci.CtlError, msg=repr(bad)) as e:
                c.call({"op": "acquire", "profile": "headless", "timeout": 30, "need_s": bad})
            self.assertIn("need_s", str(e.exception))
        for none in (None, 0):
            c.call({"op": "acquire", "profile": "headless", "timeout": 30, "need_s": none})
            c.call({"op": "release", "status": "ok"})
        self.assertIsNone(pp.status()["counts"].get("recycled_for_age"))

    def test_retry_loop_recycles_at_most_once(self):
        # the review's loop: acquires that give up at once, with the largest need the pool accepts
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", *self.ARGS, wait_warm=1)
        self.at_age(pp, 0, 1)
        c = pp.ctl()
        for _ in range(6):
            try:
                c.acquire("headless", 0, need_s=6)
                c.release("ok")
            except ci.CtlError as e:
                self.assertIn("within 0.0s", str(e))
            time.sleep(0.25)
        self.assertLessEqual(pp.status()["counts"].get("recycled_for_age", 0), 1)

    def test_no_recycle_while_a_guest_boots(self):
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=1", *self.ARGS,
                      env={"XNU_RUNNERD_DRY_BOOT_S": "1"}, wait_warm=1)
        old = self.warm_slot(pp)["slot"]
        self.at_age(pp, old, 2.5)   # 5.5s left: too little for a need of 6
        c = pp.ctl()
        t0 = time.monotonic()
        lease = c.acquire("headless", 30, need_s=6)
        self.assertGreater(time.monotonic() - t0, 0.5)   # it waited for the other slot's boot
        self.assertNotEqual(lease["slot"], old)
        st = pp.status()
        self.assertEqual((st["slots"][old]["state"], st["slots"][old]["boots"]), ("warm", 1))
        self.assertIsNone(st["counts"].get("recycled_for_age"))
        c.release("ok")

    def test_timed_out_need_says_so(self):
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=1", *self.ARGS,
                      env={"XNU_RUNNERD_DRY_BOOT_S": "1"}, wait_warm=1)
        self.at_age(pp, self.warm_slot(pp)["slot"], 2.5)
        with self.assertRaises(ci.CtlError) as e:
            pp.ctl().acquire("headless", 0, need_s=6)
        self.assertRegex(str(e.exception), r"within 0.0s with 6s left \(1 warm guest had less\)")
        self.assertIsNone(pp.status()["counts"].get("recycled_for_age"))

    def test_a_leased_guest_is_never_recycled(self):
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=1", *self.ARGS, wait_warm=1)
        held = pp.ctl().acquire("headless", 30)
        pp.wait_for(lambda s: any(x["state"] == "warm" for x in s["slots"]), timeout=10, what="the second slot warm")
        other = self.warm_slot(pp)["slot"]
        self.at_age(pp, other, 2.5)   # both too old for a need of 6, the leased one the older
        before = pp.status()["slots"][held["slot"]]
        lease = pp.ctl().acquire("headless", 30, need_s=6)
        self.assertEqual(lease["slot"], other)
        after = pp.status()["slots"][held["slot"]]
        self.assertEqual((after["lease"], after["boots"]), (held["lease"], before["boots"]))
        self.assertGreaterEqual(after["guest_age_s"], before["guest_age_s"])
        self.assertEqual(pp.status()["counts"].get("recycled_for_age"), 1)


# --------------------------------------------------------------------------- the slot backend (FKI 7, --slot N)

SLOT_BOOT = r"""#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# stand-in of scripts/xnulinux-boot.sh for xnu-runnerd's slot backend: what it was asked, kept in $XNU_TEST_LOG;
# a start "loads" slot N's module (a directory under $XNU_RUNNERD_SYS_MODULE), makes its channel 1 and leaves an
# "insmod" running, as the real one does; a stop undoes it.
#     --slot N      hosted system N of several
set -eu
M=$XNU_RUNNERD_SYS_MODULE; S=$XNU_TEST_STATE
echo "boot $* | MAC_CONF=${MAC_CONF:-} FKI_ARGS=${FKI_ARGS:-} TRUSTCACHE=${TRUSTCACHE:-} KEEP_KEYSTORE=${KEEP_KEYSTORE:-} BOOTARGS=${BOOTARGS:-}" >> "$XNU_TEST_LOG"
stop=0; slot=0
[ "${1:-}" != stop ] || { stop=1; shift; }
while [ $# -gt 0 ]; do case $1 in --slot) slot=$2; shift;; esac; shift; done
mod=xnu; ko=xnu-ko/xnu.ko; [ "$slot" = 0 ] || { mod=xnu$slot; ko=build/xnu-slot$slot/xnu-ko/xnu$slot.ko; }
if [ $stop = 1 ]; then
  [ ! -f "$S/insmod-$slot.pid" ] || kill "$(cat "$S/insmod-$slot.pid")" 2>/dev/null || true
  rm -rf "${M:?}/$mod" "$S/insmod-$slot.pid" "$XNU_TEST_DEV/xnu-g$slot-chan1"
  exit 0
fi
[ ! -e "$S/fail-$slot" ] || exit 1
[ -d "$M/fki" ] || { mkdir -p "$M/fki/parameters"; echo "${FKI_ARGS#slots=}" > "$M/fki/parameters/slots"; }
mkdir -p "$M/$mod"; : > "$XNU_TEST_DEV/xnu-g$slot-chan1"
setsid bash -c "exec -a 'insmod $ko mode=3' sleep 600" < /dev/null > /dev/null 2>&1 &
echo $! > "$S/insmod-$slot.pid"
"""

SLOT_BIN = {
    # sudo: only what the slot backend asks for, without root
    "sudo": "#!/bin/bash\n[ \"$1\" = -n ] && shift\ncase $1 in losetup|blockdev|dmsetup|dmesg) exec \"$@\";; esac\n"
            "[ \"$1\" = install ] && { echo \"sudo install $*\" >> \"$XNU_TEST_LOG\"; exit 0; }\n"
            "echo \"stand-in sudo: not $1\" >&2; exit 1\n",
    "losetup": "#!/bin/bash\necho \"losetup $*\" >> \"$XNU_TEST_LOG\"\n[ \"$1\" = -d ] && exit 0\n"
               "exec 9>> \"$XNU_TEST_STATE/lock\"; flock 9\nn=$(( $(cat \"$XNU_TEST_STATE/loopn\" 2>/dev/null || echo 0) + 1 ))\n"
               "echo $n > \"$XNU_TEST_STATE/loopn\"; echo /dev/loop$((700 + n))\n",
    "blockdev": "#!/bin/bash\necho 131072\n",
    "dmsetup": "#!/bin/bash\necho \"dmsetup $*\" >> \"$XNU_TEST_LOG\"\n",
    # xnu-broker: a MockBroker on --socket, for the --chan the slot was given (which has to be there)
    "xnu-broker": "#!/usr/bin/env python3\n# SPDX-License-Identifier: GPL-2.0-only\nimport os, signal, sys, time\n"
                  f"sys.path.insert(0, {HERE!r})\nimport xnu_exec_client as xe\n"
                  "a = dict(zip(sys.argv[1::2], sys.argv[2::2]))\n"
                  "open(os.environ['XNU_TEST_LOG'], 'a').write(f\"broker --chan {a['--chan']} --socket {a['--socket']}\\n\")\n"
                  "if not os.path.exists(a['--chan']):\n    sys.exit(f\"no {a['--chan']}\")\n"
                  "b = xe.MockBroker(a['--socket']).start()\n"
                  "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\nwhile True:\n    time.sleep(1)\n",
    # xcrun in the "guest" (the stand-in broker runs commands on this host): the ios-sim profile's warm prep
    "xcrun": "#!/bin/bash\necho \"xcrun $*\" >> \"$XNU_TEST_LOG\"\n"
             "[ \"$*\" = \"simctl list runtimes available\" ] || exit 64\n"
             "echo '== Runtimes =='\necho 'iOS 27.0 (27.0 - 24A434) - com.apple.CoreSimulator.SimRuntime.iOS-27-0'\n",
}


class SlotPool:
    """xnu-runnerd --mode pool on its real backend, --guest-backend auto, over the stand-ins above: the slot backend's
    argv, environment, CPU plan, channels, stops and cleanup as the host would see them."""

    def __init__(self, tc, *args, fki_slots=4, carve_mb=None, stale=(), warm="headless=4", layout="4x3c", expect_exit=False,
                 pre=None):
        self.tc = tc
        self.d = d = tmpdir(tc, "slot")
        self.golden = golden(d)
        with open(os.path.join(self.golden, "mac.conf"), "w") as f:
            f.write("ROOT_UUID=00000000-0000-0000-0000-00000000000A\nBOOT_UUID=00000000-0000-0000-0000-00000000000B\n")
        self.sysmod, self.state, self.dev = (os.path.join(d, x) for x in ("sys-module", "state", "dev"))
        self.poc, self.bin, self.run = (os.path.join(d, x) for x in ("poc", "bin", "run"))
        for x in (self.sysmod, self.state, self.dev, os.path.join(self.poc, "scripts"), self.bin):
            os.makedirs(x)
        with open(os.path.join(self.poc, "scripts", "xnulinux-boot.sh"), "w") as f:
            f.write(SLOT_BOOT)
        for name, text in SLOT_BIN.items():
            with open(os.path.join(self.bin, name), "w") as f:
                f.write(text)
            os.chmod(os.path.join(self.bin, name), 0o755)
        if fki_slots:
            os.makedirs(os.path.join(self.sysmod, "fki", "parameters"))
            with open(os.path.join(self.sysmod, "fki", "parameters", "slots"), "w") as f:
                f.write(f"{fki_slots}\n")
            if carve_mb:
                with open(os.path.join(self.sysmod, "fki", "parameters", "carve_mb"), "w") as f:
                    f.write(f"{carve_mb}\n")
        for m in stale:
            os.makedirs(os.path.join(self.sysmod, m))
        self.log = os.path.join(d, "host.log")
        open(self.log, "w").close()
        self.env = dict(BASE_ENV, PYTHONUNBUFFERED="1", PATH=self.bin + os.pathsep + os.environ["PATH"],
                        XNU_RUNNERD_SYS_MODULE=self.sysmod, XNU_TEST_STATE=self.state, XNU_TEST_DEV=self.dev,
                        XNU_TEST_LOG=self.log)
        self.sock = os.path.join(self.run, "ctl.sock")
        # the stand-in broker runs commands here: the guest's home is a directory of the sandbox
        prof = os.path.join(d, "profiles.json")
        with open(prof, "w") as f:
            home = {"HOME": os.path.join(d, "home")}
            # ios-sim's warm prep runs xcrun: the stand-in in self.bin
            sim = dict(home, PATH=self.bin + os.pathsep + os.environ["PATH"], XNU_TEST_LOG=self.log)
            json.dump({"profiles": {"headless": {"env": home}, "ios-sim": {"env": sim}}}, f)
        self.cmd = [sys.executable, RUNNERD, "--mode", "pool", "--golden", self.golden, "--poc-dir", self.poc,
                    "--profile-file", prof,
                    "--layout", layout, "--warm", warm, "--host-ncpu", "16", "--shm-dir", os.path.join(d, "shm"),
                    "--cow-backend", "shm", "--cow-fallback-dir", os.path.join(d, "cowfb"),
                    "--log-dir", os.path.join(d, "logs"), "--telemetry-log", os.path.join(d, "t.jsonl"),
                    "--lock-file", os.path.join(d, "lock"), "--run-dir", self.run, "--ctl-socket", self.sock,
                    "--broker-bin", os.path.join(self.bin, "xnu-broker"), "--transport", "broker",
                    "--chan-template", os.path.join(self.dev, "xnu-g{slot}-chan1"), "--ram-scratch-mb", "0",
                    "--idle-poweroff-min", "0", "--boot-timeout", "30", *args]
        os.makedirs(os.path.join(d, "shm"))
        if pre:
            pre(self)
        self.out = open(os.path.join(d, "out.log"), "wb")
        self.p = subprocess.Popen(self.cmd, stdout=self.out, stderr=subprocess.STDOUT, env=self.env)
        tc.addCleanup(self.stop)
        tc.addCleanup(self.kill_insmods)
        if expect_exit:
            self.p.wait(60)
            return
        deadline = time.monotonic() + 60
        while not os.path.exists(self.sock):
            if self.p.poll() is not None:
                raise AssertionError(f"pool exited rc={self.p.returncode}: {self.text()[-2000:]}")
            if time.monotonic() > deadline:
                raise AssertionError("no control socket: " + self.text()[-2000:])
            time.sleep(0.05)

    status, wait_warm, wait_for = PoolProc.status, PoolProc.wait_warm, PoolProc.wait_for

    def text(self):
        if not self.out.closed:
            self.out.flush()
        return readtext(os.path.join(self.d, "out.log"), "rb").decode(errors="replace")

    def host(self):
        return readtext(self.log).splitlines()

    def insmods(self):
        return sorted(f for f in os.listdir(self.state) if f.startswith("insmod-"))

    def kill_insmods(self):
        for f in self.insmods():
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(readtext(os.path.join(self.state, f))), signal.SIGKILL)

    def stop(self):
        if self.p.poll() is None:
            self.p.send_signal(signal.SIGTERM)
            try:
                self.p.wait(60)
            except subprocess.TimeoutExpired:
                self.p.kill()
                self.p.wait()
        self.out.close()
        return self.p.returncode


class TestSlotBackend(unittest.TestCase):
    def sim_golden(self):
        sim = golden(tmpdir(self, "simgolden"))
        with open(os.path.join(sim, "mac.conf"), "w") as f:
            f.write("ROOT_UUID=00000000-0000-0000-0000-00000000000C\nBOOT_UUID=00000000-0000-0000-0000-00000000000D\n")
        return sim

    def test_backend_choice(self):
        d = tmpdir(self, "choice")
        os.makedirs(os.path.join(d, "scripts"))
        boot = os.path.join(d, "scripts", "xnulinux-boot.sh")
        with open(boot, "w") as f:
            f.write("#!/bin/bash\n# Usage: xnulinux-boot.sh\n")
        self.assertFalse(rd.slot_boot_supported(d))
        if not os.path.exists("/sys/kernel/xnu/ctl"):
            self.assertEqual(rd.choose_guest_backend("auto", d, 1), "legacy")
            with self.assertRaises(rd.FatalError):
                rd.choose_guest_backend("auto", d, 4)
        with self.assertRaises(rd.FatalError):
            rd.choose_guest_backend("slot", d, 1)
        with open(boot, "w") as f:
            f.write(SLOT_BOOT)
        self.assertTrue(rd.slot_boot_supported(d))
        self.assertEqual(rd.choose_guest_backend("auto", d, 4), "slot")
        # the real script of this tree has --slot
        self.assertTrue(rd.slot_boot_supported(ROOT))

    def test_bootargs_poll_window_by_slot_count(self):
        # one guest polls a short while when idle; several do not (their polling CPUs wake one another)
        for n, poll in ((1, "10"), (4, "0")):
            fake = types.SimpleNamespace(a=types.SimpleNamespace(bootargs=None), specs=[object()] * n)
            ba = rd.RealPoolBackend.bootargs(fake, types.SimpleNamespace(gui=False, bootargs=""))
            self.assertIn(f"linux64_idle_poll_us={poll}", ba.split())
            self.assertIn("validation_disables=0x20924", ba.split())
            # the caller's own value is kept
            fake.a.bootargs = "linux64_idle_poll_us=50"
            ba = rd.RealPoolBackend.bootargs(fake, types.SimpleNamespace(gui=False, bootargs=""))
            self.assertEqual([x for x in ba.split() if x.startswith("linux64_idle_poll_us=")], ["linux64_idle_poll_us=50"])

    def test_four_warm_slots_start_serve_recycle_and_stop_clean(self):
        sp = SlotPool(self)
        st = sp.wait_warm(4, timeout=60)
        self.assertEqual({s["transport"] for s in st["slots"]}, {"broker"})
        host = sp.host()
        boots = sorted(l for l in host if l.startswith("boot --slot"))
        self.assertEqual(len(boots), 4, host)
        for n, line in enumerate(boots):
            argv, env = line.split(" | ")
            self.assertRegex(argv, rf"^boot --slot {n} --cpus 3 --ram 7900 --disk /dev/mapper/xnu-runnerd-cow-g{n}-\d+ "
                                   r"--headless$")
            self.assertIn(f"MAC_CONF={sp.golden}/mac.conf ", env)
            self.assertIn("FKI_ARGS=slots=4 ", env)   # for a start that loads fki.ko (this one keeps it)
            self.assertIn("TRUSTCACHE=xnu/trustcache-mac.bin ", env)
            for ba in ("validation_disables=0x20924", "linux64_idle_poll_us=0", "xnu-headless=1"):
                self.assertIn(ba, env.split("BOOTARGS=", 1)[1].split())
        # one broker per slot on that slot's FKI 7 channel 1
        brokers = sorted(l for l in host if l.startswith("broker "))
        self.assertEqual(brokers, [f"broker --chan {sp.dev}/xnu-g{n}-chan1 --socket {sp.run}/agent-g{n}.sock"
                                   for n in range(4)])
        # a dm snapshot each, over one read-only loop of the golden disk
        creates = [l for l in host if l.startswith("dmsetup create")]
        self.assertEqual(len(creates), 4)
        self.assertEqual(len([l for l in host if l.startswith("losetup --find --show --read-only")]), 1)
        self.assertEqual(sorted(os.listdir(sp.sysmod)), ["fki", "xnu", "xnu1", "xnu2", "xnu3"])
        # a lease runs on its slot, and the slot is made again after it (--recycle-after 1)
        c = ci.Ctl(sp.sock)
        self.addCleanup(c.close)
        lease = c.acquire("headless", 30, job="slot-e2e")
        rc, out, _ = c.capture("echo ok-$XNU_CI_SLOT")
        self.assertEqual((rc, out.decode().strip()), (0, f"ok-{lease['slot']}"))
        n = lease["slot"]
        c.release("ok")
        sp.wait_for(lambda s: s["slots"][n]["boots"] == 2 and s["slots"][n]["state"] == "warm", what="slot rebooted")
        host = sp.host()
        self.assertIn(f"boot stop --slot {n} --no-sync", [l.split(" | ")[0] for l in host])
        self.assertEqual(len([l for l in host if l.startswith(f"boot --slot {n} ")]), 2)
        # stop: every slot stopped (no sync), every snapshot and loop gone, nothing left running
        self.assertEqual(sp.stop(), 0)
        host = sp.host()
        stops = sorted({l.split(" | ")[0] for l in host if l.startswith("boot stop")})
        self.assertEqual(stops, [f"boot stop --slot {i} --no-sync" for i in range(4)])
        self.assertEqual(len([l for l in host if l.startswith("dmsetup remove")]), 5)   # 4 + the recycled one
        self.assertEqual(len([l for l in host if l.startswith("losetup -d")]), 5 + 1 + 0)   # 5 CoW loops + the base
        self.assertEqual(sorted(os.listdir(sp.sysmod)), ["fki"])
        self.assertEqual(sp.insmods(), [])
        self.assertEqual(os.listdir(os.path.join(sp.d, "shm")), [])

    def test_fki_not_loaded_is_loaded_by_the_first_start_with_the_slots(self):
        sp = SlotPool(self, fki_slots=0, layout="2x3c", warm="headless=2")
        sp.wait_warm(2, timeout=60)
        args = [l.split("FKI_ARGS=", 1)[1].split(" ", 1)[0] for l in sp.host() if l.startswith("boot --slot")]
        self.assertEqual(args, ["slots=2", "slots=2"])
        self.assertEqual(readtext(os.path.join(sp.sysmod, "fki", "parameters", "slots")).strip(), "2")

    def test_refusals(self):
        cases = [
            (dict(fki_slots=2), "slots=2"),
            (dict(stale=("xnu2",)), "xnu2.ko is loaded already"),
            (dict(warm="headless=3,desktop=1"), "slot 0's alone"),
        ]
        for kw, why in cases:
            sp = SlotPool(self, expect_exit=True, **kw)
            self.assertEqual(sp.p.returncode, 2, sp.text()[-1500:])
            self.assertIn(why, sp.text())
            self.assertFalse([l for l in sp.host() if l.startswith("boot --slot")])
        sp = SlotPool(self, "--host-cpus", "0,1", expect_exit=True)
        self.assertEqual(sp.p.returncode, 2)
        self.assertIn("--host-cpus cannot move slots", sp.text())

    def test_ios_sim_slot_is_headless_on_its_own_golden(self):
        # the simulator renders through the CPU Metal bundle, not the display: its slots are headless, so they pack
        # beside other slots; 48 GiB each, from --golden-ios-sim, warm once CoreSimulator lists an iOS runtime
        sim = self.sim_golden()
        sp = SlotPool(self, "--golden-ios-sim", sim, layout="2x6c", warm="headless=1,ios-sim=1")
        st = sp.wait_warm(2, timeout=60)
        self.assertEqual(sorted(s["profile"] for s in st["slots"]), ["headless", "ios-sim"])
        host = sp.host()
        boots = {l.split(" | ")[0]: l.split(" | ")[1] for l in host if l.startswith("boot --slot")}
        self.assertEqual(len(boots), 2, host)
        sim_boot = [a for a in boots if " --ram 49152 " in a]
        self.assertEqual(len(sim_boot), 1, boots)
        self.assertRegex(sim_boot[0], r"^boot --slot \d --cpus 6 --ram 49152 --disk \S+ --headless$")
        env = boots[sim_boot[0]]
        self.assertIn(f"MAC_CONF={sim}/mac.conf ", env)
        self.assertIn("xnu-headless=1", env.split("BOOTARGS=", 1)[1].split())
        self.assertNotIn("FB_DUMP=", env)
        # the slot's keystore is the golden's copy (its Data volume's pair): the boot script must keep it
        self.assertIn("KEEP_KEYSTORE=1 ", env)
        other = [a for a in boots if a not in sim_boot][0]
        self.assertIn(" --ram 7900 ", other)
        self.assertIn(f"MAC_CONF={sp.golden}/mac.conf ", boots[other])
        loops = {l.split()[-1] for l in host if l.startswith("losetup --find --show --read-only")}
        self.assertEqual(loops, {os.path.join(sp.golden, "mac.img"), os.path.join(sim, "mac.img")})
        self.assertIn("xcrun simctl list runtimes available", host)
        c = ci.Ctl(sp.sock)
        self.addCleanup(c.close)
        c.acquire("ios-sim", 30, job="sim")
        rc, out, _ = c.capture("echo $XNU_CI_PROFILE")
        self.assertEqual((rc, out.decode().strip()), (0, "ios-sim"))
        c.release("ok")

    def test_refuses_fki_with_more_slots_than_its_carve_out_feeds(self):
        # fki splits its carve-out in slots= equal parts: 4 parts of 20000 MiB are too small for 7900 MiB guests even
        # though the 2x layout itself (2 parts) would fit
        sp = SlotPool(self, fki_slots=4, carve_mb=20000, layout="2x3c", warm="headless=2", expect_exit=True)
        self.assertEqual(sp.p.returncode, 2, sp.text()[-1500:])
        self.assertIn("loaded with slots=4: its 20000 MiB carve-out gives each slot 5000 MiB", sp.text())
        self.assertFalse([l for l in sp.host() if l.startswith("boot --slot")])

    def test_refuses_warm_goldens_with_different_trust_caches(self):
        # every slot boots with the one trust cache path: a second macOS build would get the first one's
        sim = self.sim_golden()
        with open(os.path.join(sim, "trustcache.bin"), "wb") as f:
            f.write(b"build-B")
        sp = SlotPool(self, "--golden-ios-sim", sim, layout="2x6c", warm="headless=1,ios-sim=1", expect_exit=True,
                      pre=lambda sp: Path(sp.golden, "trustcache.bin").write_bytes(b"build-A"))
        self.assertEqual(sp.p.returncode, 2, sp.text()[-1500:])
        self.assertIn("trust caches differ", sp.text())
        self.assertFalse([l for l in sp.host() if l.startswith("boot --slot")])

    def test_on_demand_profile_with_another_trust_cache_is_refused(self):
        sim = self.sim_golden()
        with open(os.path.join(sim, "trustcache.bin"), "wb") as f:
            f.write(b"build-B")
        sp = SlotPool(self, "--golden-ios-sim", sim, layout="2x6c", warm="headless=1")
        sp.wait_warm(1, timeout=60)
        c = ci.Ctl(sp.sock)
        self.addCleanup(c.close)
        c.acquire("headless", 30)
        c.release("ok")
        with self.assertRaises(ci.CtlError) as cm:
            c.acquire("ios-sim", 30)
        self.assertIn("not the one the warm goldens installed", str(cm.exception))
        self.assertFalse([l for l in sp.host() if l.startswith("boot --slot") and " --ram 49152 " in l])

    def test_no_warm_profile_says_to_warm_one_for_its_trust_cache(self):
        def add_trustcache(sp):
            with open(os.path.join(sp.golden, "trustcache.bin"), "wb") as f:
                f.write(b"build-A")
        sp = SlotPool(self, warm="", pre=add_trustcache)
        c = ci.Ctl(sp.sock)
        self.addCleanup(c.close)
        with self.assertRaises(ci.CtlError) as cm:
            c.acquire("headless", 30)
        self.assertIn("no profile is warm: warm one (e.g. --warm headless=0) so its trust cache is installed",
                      str(cm.exception))
        self.assertFalse([l for l in sp.host() if l.startswith("boot --slot")])

    def test_warm_zero_installs_the_trust_cache_an_on_demand_profile_needs(self):
        def add_trustcache(sp):
            with open(os.path.join(sp.golden, "trustcache.bin"), "wb") as f:
                f.write(b"build-A")
        sim = self.sim_golden()
        with open(os.path.join(sim, "trustcache.bin"), "wb") as f:
            f.write(b"build-A")
        sp = SlotPool(self, "--golden-ios-sim", sim, layout="2x6c", warm="headless=0", pre=add_trustcache)
        c = ci.Ctl(sp.sock)
        self.addCleanup(c.close)
        c.acquire("ios-sim", 30, job="sim")
        rc, out, _ = c.capture("echo $XNU_CI_PROFILE")
        self.assertEqual((rc, out.decode().strip()), (0, "ios-sim"))
        self.assertIn(f"sudo install install -m 0644 {sp.golden}/trustcache.bin /lib/firmware/xnu/trustcache-mac.bin",
                      sp.host())
        c.release("ok")

    def test_on_demand_profile_over_the_carve_share_is_refused_and_the_plan_is_unchanged(self):
        sim = self.sim_golden()
        sp = SlotPool(self, "--golden-ios-sim", sim, "--carve-block-mb", "32", fki_slots=2, carve_mb=20000,
                      layout="2x3c", warm="headless=2")
        sp.wait_warm(2, timeout=60)
        m = re.search(r"carve (\d+) MiB", sp.text())
        self.assertTrue(m, sp.text()[-1000:])
        self.assertEqual(int(m.group(1)), rd.carve_need_mb(2, 7900, 32))
        self.assertEqual(int(m.group(1)), 16128)
        c = ci.Ctl(sp.sock)
        self.addCleanup(c.close)
        with self.assertRaises(ci.CtlError) as cm:
            c.acquire("ios-sim", 30)
        self.assertIn("slot's share (10000 MiB of fki's 20000 MiB carve-out in 2 parts)", str(cm.exception))
        self.assertFalse([l for l in sp.host() if l.startswith("boot --slot") and " --ram 49152 " in l])
        c.acquire("headless", 30)
        c.release("ok")

    def test_refuses_warm_goldens_when_only_one_has_a_trust_cache(self):
        sim = self.sim_golden()
        with open(os.path.join(sim, "trustcache.bin"), "wb") as f:
            f.write(b"build-B")
        sp = SlotPool(self, "--golden-ios-sim", sim, layout="2x6c", warm="headless=1,ios-sim=1", expect_exit=True)
        self.assertEqual(sp.p.returncode, 2, sp.text()[-1500:])
        self.assertIn("trust caches differ", sp.text())
        self.assertFalse([l for l in sp.host() if l.startswith("boot --slot")])

    def test_on_demand_profile_boots_when_its_trust_cache_and_carve_fit(self):
        sim = self.sim_golden()
        sp = SlotPool(self, "--golden-ios-sim", sim, layout="2x6c", warm="headless=1")
        sp.wait_warm(1, timeout=60)
        c = ci.Ctl(sp.sock)
        self.addCleanup(c.close)
        c.acquire("ios-sim", 30, job="sim")
        rc, out, _ = c.capture("echo $XNU_CI_PROFILE")
        self.assertEqual((rc, out.decode().strip()), (0, "ios-sim"))
        c.release("ok")
        self.assertTrue([l for l in sp.host() if l.startswith("boot --slot") and " --ram 49152 " in l])

    def test_depth_refuses_an_on_demand_profile_with_another_trust_cache(self):
        sim = self.sim_golden()
        with open(os.path.join(sim, "trustcache.bin"), "wb") as f:
            f.write(b"build-B")
        sp = SlotPool(self, "--golden-ios-sim", sim, layout="2x6c", warm="headless=1")
        c = ci.Ctl(sp.sock)
        self.addCleanup(c.close)
        with self.assertRaises(ci.CtlError) as cm:
            c.call({"op": "depth", "profile": "ios-sim", "n": 1})
        self.assertIn("trust cache", str(cm.exception))
        self.assertFalse([l for l in sp.host() if l.startswith("boot --slot") and " --ram 49152 " in l])

    def test_reap_stale_stops_the_crashed_runs_guest_first(self):
        sp = SlotPool(self, "--reap-stale", stale=("xnu1",), layout="2x3c", warm="headless=2")
        sp.wait_warm(2, timeout=60)
        host = [l.split(" | ")[0] for l in sp.host() if l.startswith("boot ")]
        self.assertEqual(host[0], "boot stop --slot 1 --no-sync")
        self.assertIn("boot --slot 1 --cpus 3", " ".join(host))


class TestColdBroker(unittest.TestCase):
    def cold(self, *extra, env=None):
        d = tmpdir(self, "cold")
        g = golden(d)
        job = os.path.join(d, "job.sh")
        with open(job, "w") as f:
            f.write("#!/bin/bash\necho cold-job $1\nexit 4\n")
        tele = os.path.join(d, "t.jsonl")
        r = subprocess.run([sys.executable, RUNNERD, "--dry-run", "--mode", "mock-queue", "--job-script", job,
                            "--job-args", "x", "--golden", g, "--shm-dir", os.path.join(d, "shm"), "--log-dir",
                            os.path.join(d, "logs"), "--telemetry-log", tele, "--boot-timeout", "30",
                            "--ram-scratch-mb", "0", *extra], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env=env or BASE_ENV, timeout=120)
        recs = [json.loads(l) for l in readtext(tele).splitlines() if l.strip()]
        return r, recs, d

    def test_cold_job_through_broker(self):
        r, recs, d = self.cold()
        self.assertEqual(r.returncode, 1)
        self.assertEqual((recs[0]["transport"], recs[0]["exit_code"], recs[0]["status"]), ("broker", 4, "job_failed"))
        self.assertIn(b"cold-job x", r.stdout)
        self.assertTrue(recs[0]["forensics"] and os.path.isdir(recs[0]["forensics"]))

    def test_cold_job_over_ssh(self):
        r, recs, d = self.cold("--transport", "ssh")
        self.assertEqual((recs[0]["transport"], recs[0]["exit_code"]), ("ssh", 4))

    def test_cold_job_waits_for_a_late_agent(self):
        # SSH answers first; the agent says HELLO within --broker-wait-sec (once runnerd says it waits): the broker
        d = tmpdir(self, "cgate")
        gate = os.path.join(d, "agent-up")
        g = golden(d)
        job = os.path.join(d, "job.sh")
        with open(job, "w") as f:
            f.write("#!/bin/bash\necho cold-job $1\n")
        tele = os.path.join(d, "t.jsonl")
        p = subprocess.Popen([sys.executable, RUNNERD, "--dry-run", "--mode", "mock-queue", "--job-script", job,
                              "--job-args", "x", "--golden", g, "--shm-dir", os.path.join(d, "shm"), "--log-dir",
                              os.path.join(d, "logs"), "--telemetry-log", tele, "--boot-timeout", "60",
                              "--ram-scratch-mb", "0", "--broker-wait-sec", "120"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, env=dict(BASE_ENV, XNU_RUNNERD_DRY_AGENT_GATE=gate))
        out = []
        with p.stdout:
            for line in p.stdout:
                out.append(line)
                if b"SSH answered first" in line:
                    open(gate, "w").close()
        self.assertEqual(p.wait(60), 0, b"".join(out).decode())
        recs = [json.loads(l) for l in readtext(tele).splitlines() if l.strip()]
        self.assertTrue(os.path.exists(gate), b"".join(out).decode())
        self.assertEqual((recs[0]["transport"], recs[0]["status"]), ("broker", "ok"))
        self.assertIn(b"its agent answered", b"".join(out))

    def test_cold_job_without_agent_in_time_runs_over_ssh(self):
        d = tmpdir(self, "cgate2")
        r, recs, _ = self.cold("--broker-wait-sec", "0.2",
                               env=dict(BASE_ENV, XNU_RUNNERD_DRY_AGENT_GATE=os.path.join(d, "never")))
        self.assertEqual((recs[0]["transport"], recs[0]["exit_code"]), ("ssh", 4))
        self.assertIn(b"SSH answered first", r.stdout)


# --------------------------------------------------------------------------- xnu-ci shard

class TestShardPlan(unittest.TestCase):
    def test_lpt_deterministic_and_balanced(self):
        tests = [(f"t{i}", float(w)) for i, w in enumerate([30, 25, 20, 18, 15, 12, 10, 9, 7, 5, 3, 2, 1, 1])]
        a = ci.plan_shards(tests, 4, "auto")
        b = ci.plan_shards(list(reversed(tests)), 4, "auto")
        self.assertEqual(a, b, "the split depends on the order of the input")
        shards, load, strat = a
        self.assertEqual(strat, "lpt")
        self.assertEqual(sorted(t for s in shards for t in s), sorted(t for t, _ in tests))
        total = sum(w for _, w in tests)
        self.assertLessEqual(max(load), max(total / 4, 30) * 4 / 3 + 1e-9)   # Graham's LPT bound
        self.assertEqual(max(load), 40.0)

    def test_round_robin_without_timings(self):
        shards, load, strat = ci.plan_shards([(f"x{i}", None) for i in range(10)], 3)
        self.assertEqual(strat, "rr")
        self.assertEqual(shards, [["x0", "x3", "x6", "x9"], ["x1", "x4", "x7"], ["x2", "x5", "x8"]])
        shards, _, _ = ci.plan_shards([("a", None), ("b", None)], 8)
        self.assertEqual(len(shards), 2)

    def test_200_e2e_tests_over_4_slots(self):
        import random
        rnd = random.Random(42)
        tests = [(f"E2E{i:03d}", round(rnd.uniform(2, 40), 1)) for i in range(200)]
        shards, load, _ = ci.plan_shards(tests, 4)
        self.assertEqual(sum(len(s) for s in shards), 200)
        self.assertLess(max(load) - min(load), max(w for _, w in tests))
        self.assertEqual(ci.plan_shards(tests, 4), (shards, load, "lpt"))

    def test_manifest_parsing(self):
        self.assertEqual(ci.parse_test_list("a\t2.5\nb 1\n# c\nd\n"), [("a", 2.5), ("b", 1.0), ("d", None)])
        self.assertEqual(ci.parse_test_list('{"x": 3, "y": 1}'), [("x", 3.0), ("y", 1.0)])
        self.assertEqual(ci.render("run {tests} {shard}/{shards} {junit} {tests_csv}", ["a b", "c"], 1, 4, "/f", "/j"),
                         "run 'a b' c 1/4 /j 'a b,c'")


class TestShardE2E(unittest.TestCase):
    def test_shard_failure_junit_and_forensics(self):
        pp = PoolProc(self, "--layout", "3x3c", "--warm", "headless=3", wait_warm=3)
        out = tmpdir(self, "sh")
        tests = [f"T{i:02d}" for i in range(12)]
        tmpl = ('for t in {tests}; do echo "run $t on shard {shard}"; done; '
                'if [ {shard} = 2 ]; then echo boom >&2; exit 9; fi')
        rc, so, se = run_ci(pp.sock, "shard", "--slots", "3", "--tests", *tests, "--out", out, "--", tmpl)
        self.assertEqual(rc, 1, so + se)
        s = readjson(os.path.join(out, "summary.json"))
        self.assertEqual(s["failed_shards"], [2])
        self.assertEqual(s["tests"], 12)
        self.assertEqual(sorted(t for r in s["shards"] for t in r["tests"]), tests)
        bad = s["shards"][2]
        self.assertEqual(bad["rc"], 9)
        self.assertTrue(bad["forensics"] and os.path.isfile(os.path.join(bad["forensics"], "manifest.json")))
        self.assertIsNone(s["shards"][0]["forensics"])
        self.assertIn("run T00 on shard 0", readtext(s["shards"][0]["log"]))
        j = __import__("xml.etree.ElementTree", fromlist=["x"]).parse(os.path.join(out, "junit.xml")).getroot()
        self.assertEqual((j.get("tests"), j.get("failures")), ("12", "4"))
        self.assertEqual(len({r["slot"] for r in s["shards"]}), 3)

    def test_shard_uses_junit_and_feeds_timings_back(self):
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=2", wait_warm=2)
        out = tmpdir(self, "sh2")
        tmpl = ('{ echo "<testsuite name=\\"s{shard}\\" tests=\\"0\\">"; '
                'for t in {tests}; do echo "<testcase classname=\\"C\\" name=\\"$t\\" time=\\"1.5\\"/>"; done; '
                'echo "</testsuite>"; } > {junit}')
        rc, so, se = run_ci(pp.sock, "shard", "--slots", "2", "--tests", "a", "b", "c", "--out", out, "--", tmpl)
        self.assertEqual(rc, 0, so + se)
        s = readjson(os.path.join(out, "summary.json"))
        self.assertEqual(s["timings"], {"C.a": 1.5, "C.b": 1.5, "C.c": 1.5})
        rc, so, _ = run_ci(pp.sock, "shard", "--slots", "2", "--manifest", os.path.join(out, "summary.json"),
                           "--plan-only", "--out", out, "--", "true")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(so)["strategy"], "lpt")
        # --junit and --summary in a directory not made yet: made before the shards run (not lost after them)
        deep = os.path.join(out, "new", "dir")
        rc, so, se = run_ci(pp.sock, "shard", "--slots", "2", "--tests", "a", "b", "--out", out, "--junit",
                            os.path.join(deep, "j.xml"), "--summary", os.path.join(deep, "s.json"), "--", tmpl)
        self.assertEqual(rc, 0, so + se)
        self.assertEqual(readjson(os.path.join(deep, "s.json"))["tests"], 2)
        self.assertTrue(os.path.isfile(os.path.join(deep, "j.xml")))

    def test_run_mount_artifacts_exit_status(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", wait_warm=1)
        src = tmpdir(self, "src")
        with open(os.path.join(src, "build.sh"), "w") as f:
            f.write("mkdir -p out && echo built > out/result.txt && echo from-mount\n")
        art = tmpdir(self, "art")
        rc, so, se = run_ci(pp.sock, "run", "--mount", src, "--artifacts", "out/*.txt", "--out", art, "--",
                            "bash build.sh && exit 6")
        self.assertEqual(rc, 6, se)
        self.assertIn("from-mount", so)
        self.assertEqual(readtext(os.path.join(art, "out", "result.txt")), "built\n")
        rc, so, se = run_ci(pp.sock, "status", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(so)["counts"]["status_failed"], 1)

    def test_bench_runs(self):
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=2", wait_warm=2)
        out = tmpdir(self, "bench")
        rc, so, se = run_ci(pp.sock, "bench", "--iterations", "3", "--execs", "5", "--slots", "2", "--tests", "4",
                            "--test-seconds", "0.5", "--json", os.path.join(out, "b.json"), "--out", out, timeout=300)
        self.assertEqual(rc, 0, so + se)
        b = readjson(os.path.join(out, "b.json"))
        self.assertTrue(b["dry_run"])
        self.assertEqual(b["headless"]["pickup_server_s"]["n"], 3)
        self.assertEqual(b["headless"]["exec_true_s"]["n"], 7)
        self.assertGreater(b["throughput"]["speedup"], 1.2)   # 2 slots vs 1 on 4 x 0.5 s tests
        self.assertIn("cold_vs_warm", b)


# --------------------------------------------------------------------------- cache plane setup

class TestCacheSetup(unittest.TestCase):
    def run_setup(self, d, *extra):
        return subprocess.run(["bash", CACHE, "--no-system", "--slots", "4", "--root", os.path.join(d, "srv"),
                               "--etc-dir", os.path.join(d, "etc"), "--emit-env", os.path.join(d, "cache.env"),
                               "--emit-guest-mount", os.path.join(d, "mount.sh"), "--broker-user", "ubuntu", *extra],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=BASE_ENV)

    def test_idempotent_and_isolated_exports(self):
        d = tmpdir(self, "cache")
        r1 = self.run_setup(d)
        self.assertEqual(r1.returncode, 0, r1.stdout.decode())
        self.assertIn(b"wrote", r1.stdout)
        r2 = self.run_setup(d)
        self.assertEqual(r2.returncode, 0)
        self.assertIn(b"nothing to change", r2.stdout, r2.stdout.decode())
        self.assertNotIn(b": wrote", r2.stdout)
        ex = readtext(os.path.join(d, "etc", "exports.d", "xnu-ci.exports")).splitlines()
        cache_line = [l for l in ex if l.startswith(os.path.join(d, "srv", "cache") + " ")][0]
        for i in range(4):
            self.assertIn(f"192.168.{77 + i}.0/24(", cache_line)
            work = [l for l in ex if l.startswith(os.path.join(d, "srv", "work", f"g{i}") + " ")][0]
            self.assertEqual(work.count("192.168."), 1)           # its own link only
            self.assertIn(f"192.168.{77 + i}.0/24(", work)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, "srv", "work", "g0")).st_mode), 0o700)
        conf = readtext(os.path.join(d, "etc", "xnu-ci", "redis.conf"))
        self.assertIn("maxmemory-policy allkeys-lru", conf)
        env = readtext(os.path.join(d, "cache.env"))
        self.assertIn("SCCACHE_REDIS_ENDPOINT=redis://${XNU_HOST_IP}:6379", env)
        self.assertIn("RUSTC_WRAPPER=sccache", env)
        self.assertIn('KERNEL=="xnu-chan1", OWNER="ubuntu"', readtext(os.path.join(d, "etc", "udev", "rules.d",
                                                                          "90-xnu-chan.rules")))
        self.assertEqual(subprocess.run(["bash", "-n", os.path.join(d, "mount.sh")]).returncode, 0)
        fwt = readtext(os.path.join(d, "etc", "xnu-ci", "firewall.sh"))
        for port in (2049, 6379):
            self.assertIn(f"iptables -I INPUT -p tcp --dport {port} -j XNU-CACHE", fwt)
        self.assertNotIn("multiport", fwt)   # a kernel without xt_multiport has the tcp match only

    def test_no_nfs_env_names_no_export_path(self):
        # nothing is mounted at /Volumes/xnu-* without NFS: a tool sent there (CARGO_HOME...) would fail on root's /Volumes
        d = tmpdir(self, "cnonfs")
        r = self.run_setup(d, "--no-nfs")
        self.assertEqual(r.returncode, 0, r.stdout.decode())
        env = readtext(os.path.join(d, "cache.env"))
        self.assertNotIn("/Volumes/", env)
        self.assertNotIn("_NFS=", env)
        for line in ("SCCACHE_REDIS_ENDPOINT=redis://${XNU_HOST_IP}:6379", "RUSTC_WRAPPER=sccache", "CARGO_INCREMENTAL=0"):
            self.assertIn(line, env.splitlines())
        self.assertFalse(os.path.exists(os.path.join(d, "etc", "exports.d", "xnu-ci.exports")))
        # with NFS the export paths are there
        d2 = tmpdir(self, "cnfs")
        self.assertEqual(self.run_setup(d2, "--persist-targets").returncode, 0)
        env2 = readtext(os.path.join(d2, "cache.env"))
        for line in ("CARGO_HOME=/Volumes/xnu-cache/cargo", "CCACHE_DIR=/Volumes/xnu-cache/ccache",
                     "CARGO_TARGET_DIR=/Volumes/xnu-work/cargo-target"):
            self.assertIn(line, env2.splitlines())

    def test_dry_run_writes_nothing(self):
        d = tmpdir(self, "cdry")
        r = subprocess.run(["bash", CACHE, "--dry-run", "--root", os.path.join(d, "srv"), "--etc-dir",
                            os.path.join(d, "etc")], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=BASE_ENV)
        self.assertEqual(r.returncode, 0, r.stdout.decode())
        self.assertEqual(os.listdir(d), [])
        self.assertIn(b"would write", r.stdout)

    def test_rejects_bad_args(self):
        for args in (["--slots", "0"], ["--slots", "x"], ["--root", "rel/path"], ["--user", "a;b"]):
            r = subprocess.run(["bash", CACHE, "--dry-run", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(r.returncode, 2, args)


# --------------------------------------------------------------------------- review findings (ci-v4-fleet-review.md)

class TestClientHardening(unittest.TestCase):
    """F2..F5: the client and the mock hold to xe_header_ok, the HELLO's version and the broker's stream rules."""

    def test_strict_frame_headers(self):
        good = [xe.frame(xe.DATA, xe.STDOUT, 0, b"x"), xe.frame(xe.CLOSE, xe.STDERR), xe.frame(xe.CREDIT, 0, 0, b"\0" * 4),
                xe.frame(xe.EXIT, 0, 0, b"\0" * 8), xe.frame(xe.HELLO, 0, 0, xe.hello_payload(1))]
        for f in good:
            self.assertEqual(len(xe.FrameReader().feed(f)), 1)
        bad = [xe.frame(xe.DATA, 3, 0, b"x"),                 # no stream 3
               xe.frame(xe.DATA, 0, 0, b""),                  # empty DATA
               xe.frame(xe.DATA, 0, 0, b"x" * (xe.XE_DATA_MAX + 1)),
               xe.frame(xe.CLOSE, 1, 0, b"x"),                # CLOSE with a payload
               xe.frame(xe.CREDIT, 0, 0, b"\0" * 3),
               xe.frame(xe.SIGNAL, 1, 0, b"\0" * 4),          # SIGNAL has no stream
               xe.frame(xe.EXIT, 0, 0, b"\0" * 4),
               xe.frame(xe.HELLO, 0, 1, xe.hello_payload(1)),  # HELLO is never a session's
               xe.frame(xe.START, 0, 0, b"\0" * 10),          # shorter than its fixed part
               xe.frame(9, 0, 0, b""),                        # no such type
               struct.pack("<IBBHI", 1, xe.DATA, 0, 7, 0) + b"x"]   # the zero field is not zero
        for f in bad:
            with self.assertRaises(xe.ProtocolError, msg=f[:12].hex()):
                xe.FrameReader().feed(f)

    def test_hello_of_another_version_is_refused(self):
        d = tmpdir(self, "hv")
        path = os.path.join(d, "b.sock")
        ls = socket.socket(socket.AF_UNIX)
        ls.bind(path)
        ls.listen(1)
        self.addCleanup(ls.close)
        hello = bytearray(xe.hello_payload(5))
        struct.pack_into("<I", hello, 8, xe.XE_VERSION + 1)

        def serve():
            c, _ = ls.accept()
            with c:
                c.sendall(xe.frame(xe.HELLO, 0, 0, bytes(hello)))
                c.recv(10)
        t = threading.Thread(target=serve, daemon=True)
        t.start()
        cl = xe.BrokerClient(path)
        self.addCleanup(cl.close)
        with self.assertRaises(xe.ProtocolError):
            cl.wait_hello(5)
        cl.close()
        t.join(5)

    def test_frames_after_hello_are_kept_once(self):
        d = tmpdir(self, "hp")
        path = os.path.join(d, "b.sock")
        ls = socket.socket(socket.AF_UNIX)
        ls.bind(path)
        ls.listen(1)
        self.addCleanup(ls.close)

        def serve():
            c, _ = ls.accept()
            with c:   # HELLO and a frame in one write: the frame must be pending once, not twice
                c.sendall(xe.frame(xe.HELLO, 0, 0, xe.hello_payload(5)) + xe.frame(xe.CREDIT, 0, 0, b"\0" * 4))
                c.recv(10)
        t = threading.Thread(target=serve, daemon=True)
        t.start()
        cl = xe.BrokerClient(path)
        self.addCleanup(cl.close)
        self.assertTrue(cl.wait_hello(5))
        self.assertEqual([f[0] for f in cl.pending], [xe.CREDIT])
        cl.close()
        t.join(5)

    def test_env_names_are_checked_on_every_transport(self):
        for bad in ("A;touch /tmp/x", "1A", "A B", "", "A=B", "A$(id)"):
            with self.assertRaises(ValueError, msg=bad):
                xe.check_env({bad: "1"})
        xe.check_env({"PATH": "/bin", "_x1": "$(not run)"})
        d = tmpdir(self, "envinj")
        mark = os.path.join(d, "ran")
        ssh = os.path.join(d, "ssh")
        with open(ssh, "w") as f:
            f.write(f'#!/bin/sh\ntouch {shlex.quote(mark)}\nexit 0\n')
        os.chmod(ssh, 0o755)
        t = xe.SshTransport("127.0.0.1", user="ubuntu", ssh_bin=ssh)
        with self.assertRaises(ValueError):
            t.run("true", env={"X;touch /tmp/pwn": "1"})
        self.assertFalse(os.path.exists(mark), "ssh ran with a bad environment name")
        b = xe.MockBroker(os.path.join(d, "b.sock")).start()
        self.addCleanup(b.stop)
        with self.assertRaises(ValueError):
            xe.BrokerTransport(b.path).run("true", env={"A B": "1"})

    def _session(self, b, argv):
        s = socket.socket(socket.AF_UNIX)
        s.connect(b.path)
        s.settimeout(5)
        self.addCleanup(s.close)
        s.recv(xe.XE_HDR + xe.XE_HELLO_LEN)
        s.sendall(xe.frame(xe.START, 0, 0, xe.encode_start(argv, dict(BASE_ENV))))
        return s

    def _closed(self, s):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            try:
                if not s.recv(1 << 16):
                    return True
            except socket.timeout:
                return False
        return False

    def test_mock_ends_the_stream_like_the_broker(self):
        d = tmpdir(self, "mpar")
        b = xe.MockBroker(os.path.join(d, "b.sock")).start()
        self.addCleanup(b.stop)
        s = self._session(b, ["/bin/cat"])   # DATA after its stream's CLOSE
        s.sendall(xe.frame(xe.CLOSE, xe.STDIN) + xe.frame(xe.DATA, xe.STDIN, 0, b"late"))
        self.assertTrue(self._closed(s))
        s = self._session(b, ["/bin/sleep", "5"])   # a signal number out of 1..31
        s.sendall(xe.frame(xe.SIGNAL, 0, 0, struct.pack("<I", 64)))
        self.assertTrue(self._closed(s))
        time.sleep(0.1)
        self.assertEqual(len(b.errors), 2, b.errors)

    def test_control_path_guard(self):
        d = tmpdir(self, "cp")
        cd = os.path.join(d, "ssh")
        p = xe.control_path(cd, "g0-b1")
        self.assertEqual(p, os.path.join(cd, "g0-b1"))
        self.assertEqual(stat.S_IMODE(os.stat(cd).st_mode), 0o700)
        os.chmod(cd, 0o755)   # others could plant a socket there
        with self.assertRaises(PermissionError):
            xe.control_path(cd, "g0-b1")
        os.chmod(cd, 0o700)
        link = os.path.join(d, "link")
        os.symlink(cd, link)
        with self.assertRaises(PermissionError):
            xe.control_path(link, "g0-b1")
        self.assertIsNone(xe.control_path(os.path.join(d, "x" * 120), "g0-b1"))   # too long for sun_path

    def test_ssh_mux_options(self):
        t = xe.SshTransport("10.0.0.2", user="ubuntu", control_path="/run/x/ssh/g0-b1")
        argv = t.argv("true")
        self.assertIn("ControlMaster=auto", argv)
        self.assertIn("ControlPath=/run/x/ssh/g0-b1", argv)
        self.assertIn("ControlPersist=600", argv)
        self.assertNotIn("ControlMaster=auto", xe.SshTransport("10.0.0.2", user="ubuntu").argv("true"))


class TestRunnerdHardening(unittest.TestCase):
    def test_peer_without_credentials_is_refused(self):
        d = tmpdir(self, "peer")

        class P:
            def touch(self):
                raise AssertionError("a request was served")
        srv = rd.CtlServer(os.path.join(d, "ctl.sock"), P())
        srv.peer_uid = lambda c: None
        srv.start()
        self.addCleanup(srv.close)
        c = ci.Ctl(srv.path)
        self.addCleanup(c.close)
        with self.assertRaises(ci.CtlError):
            c.call({"op": "status"})

    def test_seconds(self):
        self.assertEqual(rd.seconds(None, 30), 30.0)
        self.assertEqual(rd.seconds("2.5", 30), 2.5)
        for bad in ("nan", "inf", -1, 8 * 86400, "x", [], {}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                rd.seconds(bad, 30)

    def test_control_socket_checks_numbers_and_types(self):
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", wait_warm=1)
        c = pp.ctl()
        with self.assertRaises(ci.CtlError):
            c.acquire("headless", "nan")
        c = pp.ctl()
        c.acquire("headless", 30)
        for req in ({"script": "true", "env": ["A=1"]}, {"script": ["true"]}, {"script": "true", "args": "x"},
                    {"script": "true", "timeout": -5}, {"script": "true", "env": {"A;id": "1"}}):
            with self.assertRaises(ci.CtlError, msg=repr(req)):
                c.call({"op": "exec", **req})
        rc, out, _ = c.capture('echo "$A"', env={"A": "1"})
        self.assertEqual((rc, out), (0, b"1\n"))
        c.release("ok")

    def test_scrubbed_guest_serves_one_repository(self):
        # --recycle-after 3 keeps a guest across jobs; a job of another repository never gets that guest
        pp = PoolProc(self, "--layout", "1x3c", "--warm", "headless=1", "--recycle-after", "3",
                      "--allow-repo", "octo/*", wait_warm=1)
        c = pp.ctl()
        c.acquire("headless", 30, repo="octo/a")
        c.capture('touch "$HOME/from-a"')
        c.release("ok")
        pp.wait_warm(1)
        c = pp.ctl()
        c.acquire("headless", 30, repo="octo/b")
        rc, out, _ = c.capture('ls "$HOME" | grep -c from-a || true')
        self.assertEqual(out.decode().split(), ["0"], "repository b got a's guest")
        c.release("ok")
        st = pp.status()
        self.assertEqual(st["counts"].get("recycled_for_repo"), 1)
        self.assertEqual(st["slots"][0]["boots"], 2)
        c = pp.ctl()   # the same repository again: kept (scrubbed, not rebooted)
        pp.wait_warm(1)
        c.acquire("headless", 30, repo="octo/b")
        c.release("ok")
        self.assertEqual(pp.wait_warm(1)["slots"][0]["boots"], 2)

    def test_event_allowlist(self):
        p = rd.RepoPolicy(["octo/*"])
        run = {"repository": {"full_name": "octo/a"}, "head_repository": {"full_name": "octo/a"}}
        for ev in ("push", "pull_request", "workflow_dispatch", "schedule"):
            self.assertTrue(p.run_allowed(dict(run, event=ev))[0], ev)
        for ev in ("issue_comment", "workflow_run", "pull_request_review_thread", "watch", ""):
            self.assertFalse(p.run_allowed(dict(run, event=ev))[0], ev)
        self.assertTrue(rd.RepoPolicy(["octo/*"], events=["workflow_run"]).run_allowed(
            dict(run, event="workflow_run"))[0])
        self.assertTrue(rd.RepoPolicy(["octo/*"], events=["*"]).run_allowed(dict(run, event="issue_comment"))[0])
        with self.assertRaises(ValueError):
            rd.RepoPolicy(["octo/*"], events=["push);id;("])
        gate = TestPolicy.gate
        self.assertEqual(gate(self, "octo/a", "issue_comment", policy=p), 1)
        self.assertEqual(gate(self, "octo/a", "workflow_run", policy=p), 1)
        self.assertEqual(gate(self, "octo/a", "", policy=p), 1)
        self.assertEqual(gate(self, "octo/a", "push", policy=p), 0)
        self.assertEqual(gate(self, "octo/a", "issue_comment", policy=rd.RepoPolicy(["octo/*"],
                                                                                         events=["issue_comment"])), 0)

    def test_channel_per_guest(self):
        slots, _, _ = rd.plan_slots(16, "4x3c", run_dir="/run/x")
        # fki's guest slots (FKI 7): /dev/xnu-gN-chan1 for every slot, slot 0 included
        self.assertEqual([s.chan for s in slots], ["/dev/xnu-g0-chan1", "/dev/xnu-g1-chan1", "/dev/xnu-g2-chan1",
                                                   "/dev/xnu-g3-chan1"])
        # the {guest} scheme stays available through --chan-template
        slots, _, _ = rd.plan_slots(16, "2x3c", run_dir="/run/x", chan_template="/dev/xnu{guest}-chan1")
        self.assertEqual([s.chan for s in slots], ["/dev/xnu-chan1", "/dev/xnu1-chan1"])

    def test_reap_takes_the_fallback_dir_too(self):
        d = tmpdir(self, "reap")
        shm, fb = os.path.join(d, "shm"), os.path.join(d, "fb")
        for x in (shm, fb):
            os.makedirs(os.path.join(x, rd.SHM_PREFIX + "g0-old"))
            with open(os.path.join(x, rd.SHM_PREFIX + "g1.img"), "w") as f:
                f.write("x")
            with open(os.path.join(x, "keep"), "w") as f:
                f.write("x")
        rd.log.disabled = True
        self.addCleanup(setattr, rd.log, "disabled", False)
        rd.DryHost.reap_stale(rd.DryHost.__new__(rd.DryHost), shm, extra_dirs=(fb, None))
        self.assertEqual(sorted(os.listdir(shm)), ["keep"])
        self.assertEqual(sorted(os.listdir(fb)), ["keep"])

    def test_lock_file_link_is_not_followed(self):
        d = tmpdir(self, "lock")
        victim = os.path.join(d, "victim")
        with open(victim, "w") as f:
            f.write("keep me\n")
        link = os.path.join(d, "x.lock")
        os.symlink(victim, link)
        g = golden(d)
        r = subprocess.run([sys.executable, RUNNERD, "--mode", "pool", "--dry-run", "--golden", g, "--log-dir",
                            os.path.join(d, "logs"), "--lock-file", link, "--layout", "1x3c"],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=BASE_ENV, timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"lock file", r.stdout)
        self.assertEqual(readtext(victim), "keep me\n")

    def test_cache_password_never_logged(self):
        d = tmpdir(self, "red")
        env = os.path.join(d, "cache.env")
        with open(env, "w") as f:
            f.write("SCCACHE_REDIS_PASSWORD=0123abcd4567ef\n"
                    "CCACHE_REMOTE_STORAGE=redis://89abcdef0123@${XNU_HOST_IP}:6379\nRUSTC_WRAPPER=sccache\n")
        got = rd.read_cache_env(env)
        self.assertEqual(got["RUSTC_WRAPPER"], "sccache")
        rec = logging.LogRecord("x", logging.INFO, __file__, 1, "env %s %s", (got["SCCACHE_REDIS_PASSWORD"],
                                                                                got["CCACHE_REMOTE_STORAGE"]), None)
        rd.REDACTOR.filter(rec)
        self.assertNotIn("0123abcd4567ef", rec.getMessage())
        self.assertNotIn("89abcdef0123", rec.getMessage())


class TestCacheHardening(unittest.TestCase):
    def setup(self, d, *extra):
        return TestCacheSetup.run_setup(self, d, *extra)

    def test_redis_password_and_lockdown(self):
        d = tmpdir(self, "credis")
        r1 = self.setup(d)
        self.assertEqual(r1.returncode, 0, r1.stdout.decode())
        auth = os.path.join(d, "etc", "xnu-ci", "redis-auth.conf")
        self.assertEqual(stat.S_IMODE(os.stat(auth).st_mode), 0o600)
        pw = [l.split()[1] for l in readtext(auth).splitlines() if l.startswith("requirepass ")][0]
        self.assertRegex(pw, r"^[0-9a-f]{48}$")
        self.assertNotIn(pw.encode(), r1.stdout)   # never printed
        conf = readtext(os.path.join(d, "etc", "xnu-ci", "redis.conf"))
        self.assertIn(f"include {auth}", conf)
        self.assertNotIn(pw, conf)
        for cmd in ("CONFIG", "DEBUG", "MODULE", "SLAVEOF", "REPLICAOF", "MIGRATE"):
            self.assertIn(f'rename-command {cmd} ""', conf)
        self.assertIn("enable-protected-configs no", conf)
        unit = readtext(os.path.join(d, "etc", "systemd", "system", "xnu-ci-redis.service"))
        for k in ("ProtectSystem=strict", "ProtectHome=yes", "NoNewPrivileges=yes", "CapabilityBoundingSet=",
                  f"ReadWritePaths={os.path.join(d, 'srv', 'redis')}"):
            self.assertIn(k, unit)
        env = os.path.join(d, "cache.env")
        self.assertEqual(stat.S_IMODE(os.stat(env).st_mode), 0o640)
        self.assertIn(f"SCCACHE_REDIS_PASSWORD={pw}", readtext(env))
        self.assertIn(f"CCACHE_REMOTE_STORAGE=redis://{pw}@${{XNU_HOST_IP}}:6379", readtext(env))
        r2 = self.setup(d)   # a second run keeps the password (the guests' env stays right)
        self.assertEqual(r2.returncode, 0)
        self.assertIn(b"nothing to change", r2.stdout, r2.stdout.decode())
        self.assertIn(f"requirepass {pw}", readtext(auth))

    def test_exports_slot_dirs_and_firewall(self):
        d = tmpdir(self, "cfw")
        r = self.setup(d)
        self.assertEqual(r.returncode, 0, r.stdout.decode())
        ex = readtext(os.path.join(d, "etc", "exports.d", "xnu-ci.exports"))
        self.assertNotIn("insecure", ex)
        self.assertIn(",secure", ex)
        self.assertNotIn("no_subtree_check", ex)   # a temp dir is no filesystem of its own
        self.assertIn("subtree_check", ex)
        srv = os.path.join(d, "srv")
        for k in range(4):
            for sub in ("sccache", "derived-data", "cargo-target"):
                p = os.path.join(srv, "work", f"g{k}", sub)
                self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o700, p)
        for sub in ("sccache", "derived-data", "cargo-target"):   # nothing a slot runs from in the shared export
            self.assertFalse(os.path.exists(os.path.join(srv, "cache", sub)), sub)
        env = readtext(os.path.join(d, "cache.env"))
        self.assertIn("SCCACHE_DIR=/Volumes/xnu-work/sccache", env)
        self.assertIn("XNU_DERIVED_DATA=/Volumes/xnu-work/derived-data", env)
        fw = os.path.join(d, "etc", "xnu-ci", "firewall.sh")
        text = readtext(fw)
        for k in range(4):
            self.assertIn(f"iptables -A XNU-CACHE -i xnu{k} -s 192.168.{77 + k}.0/24 -j RETURN", text)
        self.assertNotIn("xnu+", text)
        for port in (2049, 6379):
            self.assertIn(f"iptables -C INPUT -p tcp --dport {port} -j XNU-CACHE 2>/dev/null || "
                          f"iptables -I INPUT -p tcp --dport {port} -j XNU-CACHE", text)
        self.assertEqual(subprocess.run(["bash", "-n", fw]).returncode, 0)
        self.assertTrue(os.access(fw, os.X_OK))
        unit = readtext(os.path.join(d, "etc", "systemd", "system", "xnu-ci-firewall.service"))
        self.assertIn(f"ExecStart=/bin/bash {fw}", unit)
        self.assertIn("WantedBy=multi-user.target", unit)
        self.assertIn(b"systemctl enable xnu-ci-firewall.service", r.stdout)
        rules = readtext(os.path.join(d, "etc", "udev", "rules.d", "90-xnu-chan.rules"))
        self.assertIn('KERNEL=="xnu-chan1", OWNER="ubuntu"', rules)
        self.assertIn('KERNEL=="xnu-g[0-9]*-chan1", OWNER="ubuntu"', rules)
        self.assertNotIn("chan[0-9]", rules)   # the console (chan0) stays root's

    def test_guest_mounts_cache_and_own_work(self):
        d = tmpdir(self, "cmnt")
        self.assertEqual(self.setup(d).returncode, 0)
        bind = os.path.join(d, "bin")
        os.makedirs(bind)
        log_ = os.path.join(d, "calls")
        for name, body in (("sudo", f'shift; echo "$*" >> {shlex.quote(log_)}\n'), ("mount", "exit 0\n")):
            with open(os.path.join(bind, name), "w") as f:
                f.write("#!/bin/sh\n" + body)
            os.chmod(os.path.join(bind, name), 0o755)
        env = dict(BASE_ENV, PATH=bind + ":/usr/bin:/bin", XNU_CACHE_NFS="h:/srv/cache", XNU_WORK_NFS="h:/srv/work/g1",
                   XNU_CACHE_MOUNT="/Volumes/xnu-cache", XNU_WORK_MOUNT="/Volumes/xnu-work")
        r = subprocess.run(["bash", os.path.join(d, "mount.sh")], env=env, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT)
        self.assertEqual(r.returncode, 0, r.stdout.decode())
        calls = readtext(log_)
        self.assertIn("h:/srv/cache /Volumes/xnu-cache", calls)
        self.assertIn("h:/srv/work/g1 /Volumes/xnu-work", calls)
        self.assertIn("resvport", calls)

    def test_guest_sudoers_allow_exactly_what_the_mount_script_runs(self):
        # macOS lets only root mount NFS: the golden's sudoers rule names each command the mount script runs, for each
        # slot, argument for argument, and nothing else
        d = tmpdir(self, "csudo")
        rules = os.path.join(d, "sudoers")
        r = self.setup(d, "--emit-guest-sudoers", rules)
        self.assertEqual(r.returncode, 0, r.stdout.decode())
        self.assertEqual(stat.S_IMODE(os.stat(rules).st_mode), 0o644)   # (a template for the image, no secret)
        text = readtext(rules)
        alias = text.replace("\\\n", "").split("Cmnd_Alias XNU_CI_CACHE_MOUNT = ", 1)[1].split("\n", 1)[0]
        self.assertNotIn("*", alias)
        self.assertNotIn("?", alias)
        allowed = {re.sub(r"\\(.)", r"\1", c).strip() for c in re.split(r"(?<!\\), ", alias)}
        self.assertIn("#501 ALL = (root) NOPASSWD: XNU_CI_CACHE_MOUNT", text.splitlines())
        srv = os.path.join(d, "srv")
        bind = os.path.join(d, "bin")
        os.makedirs(bind)
        calls = os.path.join(d, "calls")
        for name, body in (("sudo", f'shift; echo "$*" >> {shlex.quote(calls)}\n'), ("mount", "exit 0\n")):
            with open(os.path.join(bind, name), "w") as f:
                f.write("#!/bin/sh\n" + body)
            os.chmod(os.path.join(bind, name), 0o755)
        for i in range(4):
            env = dict(BASE_ENV, PATH=bind + ":/usr/bin:/bin", XNU_CACHE_NFS=f"192.168.{77 + i}.1:{srv}/cache",
                       XNU_WORK_NFS=f"192.168.{77 + i}.1:{srv}/work/g{i}", XNU_CACHE_MOUNT="/Volumes/xnu-cache",
                       XNU_WORK_MOUNT="/Volumes/xnu-work")
            rm = subprocess.run(["bash", os.path.join(d, "mount.sh")], env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
            self.assertEqual(rm.returncode, 0, rm.stdout.decode())
        ran = set(readtext(calls).splitlines())
        self.assertEqual(ran, allowed)   # each command it runs is allowed, and the rule allows no other
        self.assertEqual(len(allowed), 2 + 2 * 4)
        self.assertNotIn(f"/sbin/mount_nfs -o vers=4,tcp,noacl,nosuid,nodev,resvport,soft,intr "
                         f"192.168.77.1:{srv}/work/g1 /Volumes/xnu-work", allowed)   # another slot's work
        visudo = shutil.which("visudo") or ("/usr/sbin/visudo" if os.access("/usr/sbin/visudo", os.X_OK) else None)
        if visudo:
            v = subprocess.run([visudo, "-cf", rules], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            self.assertEqual(v.returncode, 0, v.stdout.decode())
        r2 = self.setup(d, "--emit-guest-sudoers", rules)
        self.assertIn(b"nothing to change", r2.stdout, r2.stdout.decode())
        r3 = self.setup(tmpdir(self, "csudo2"), "--no-nfs", "--emit-guest-sudoers", rules)
        self.assertEqual(r3.returncode, 2)
        self.assertIn(b"nothing to mount", r3.stdout)

    def test_root_must_be_plain(self):
        for root in ("/srv/a b", "/srv/x(rw)", "/srv/a,b", "/srv/$(id)", "/srv/a\nb"):
            r = subprocess.run(["bash", CACHE, "--dry-run", "--root", root], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE)
            self.assertEqual(r.returncode, 2, root)


class TestShardHardening(unittest.TestCase):
    def test_render_quotes_every_id(self):
        ids = ["a b", "c'd", 'e"f', "g;touch x", "{junit}"]
        out = ci.render("run {tests} -- {tests_csv} {shard}", ids, 1, 4, "/f", "/j")
        words = shlex.split(out)
        self.assertEqual(words[1:6], ids)                 # {junit} inside an ID stays itself
        self.assertEqual(words[7], ",".join(ids))
        self.assertEqual(words[8], "1")

    def test_ids_with_line_breaks_or_nul_are_refused(self):
        a = argparse_ns(tests=["ok", "a\nb"])
        with self.assertRaises(SystemExit):
            ci.load_tests(a)
        for bad in ("", "x\0y", "x\ry"):
            with self.assertRaises(SystemExit):
                ci.load_tests(argparse_ns(tests=[bad]))
        d = tmpdir(self, "man")
        man = os.path.join(d, "m.json")
        with open(man, "w") as f:
            json.dump({"t1": 1.0, "t\n2": 2.0}, f)
        with self.assertRaises(SystemExit):
            ci.load_tests(argparse_ns(manifest=man))

    def test_timings_keyed_by_classname_match_plain_ids(self):
        # a summary's timings are CLASSNAME.NAME; the manifest has the names: LPT uses them, an ending two classes
        # share is no timing
        d = tmpdir(self, "tim")
        man, tim = os.path.join(d, "t.txt"), os.path.join(d, "s.json")
        with open(man, "w") as f:
            f.write("sieve_1\nspawn_4\nx.y\ndup\nnew\n")
        with open(tim, "w") as f:
            json.dump({"timings": {"xt.sieve.sieve_1": 0.4, "xt.spawn.spawn_4": 1.6, "pkg.x.y": 2.0,
                                   "a.dup": 1.0, "b.dup": 3.0}}, f)
        got = dict(ci.load_tests(argparse_ns(manifest=man, timings=tim)))
        self.assertEqual(got, {"sieve_1": 0.4, "spawn_4": 1.6, "x.y": 2.0, "dup": None, "new": None})
        shards, _, strategy = ci.plan_shards(list(got.items()), 2)
        self.assertEqual(strategy, "lpt")
        self.assertEqual(shards[0][0], "x.y")

    def test_empty_list_is_exit_2(self):
        d = tmpdir(self, "empty")
        man = os.path.join(d, "m.txt")
        with open(man, "w") as f:
            f.write("# nothing\n\n")
        rc, so, se = run_ci(os.path.join(d, "no.sock"), "shard", "--slots", "2", "--manifest", man, "--out", d,
                            "--", "true")
        self.assertEqual(rc, 2, so + se)
        self.assertIn("no tests", se)

    def test_xml_sanitized(self):
        res = [{"shard": 0, "tests": ["bad\x01name\x1b[31m", "ok"], "status": "failed", "rc": 1, "exec_s": 1.0,
                "log": "/l", "error": "boom \x00\x07", "junit": None}]
        suites, _ = ci.merge_junit(res, 1)
        d = tmpdir(self, "xml")
        p = os.path.join(d, "j.xml")
        ci.ET.ElementTree(ci.xml_sanitize(suites)).write(p, encoding="utf-8", xml_declaration=True)
        root = ci.ET.parse(p).getroot()   # parses: no character XML 1.0 refuses
        names = [tc.get("name") for tc in root.iter("testcase")]
        self.assertIn("bad\\x01name\\x1b[31m", names)

    def test_partial_report_of_a_timed_out_shard_still_fails(self):
        d = tmpdir(self, "part")
        j = os.path.join(d, "junit-0.xml")
        with open(j, "w") as f:
            f.write('<testsuite name="s"><testcase classname="C" name="a" time="1"/></testsuite>')
        res = [{"shard": 0, "tests": ["a", "b", "c"], "status": "timeout", "rc": 124, "exec_s": 9.0, "log": "/l",
                "junit": j}]
        suites, _ = ci.merge_junit(res, 1)
        self.assertEqual(suites.get("failures"), "1")
        self.assertIn("shard 0 (timeout)", [tc.get("name") for tc in suites.iter("testcase")])

    def test_capture_is_capped(self):
        c = ci.Ctl.__new__(ci.Ctl)

        def exec_(script, on_out=None, **kw):
            for _ in range(100):
                on_out(1, b"x" * 65536)
                on_out(2, b"e" * 65536)
            return 0, None, 0.1
        c.exec = exec_
        with self.assertRaises(ci.TooBig):
            c.capture("cat big", limit=1 << 20)
        rc, out, err = c.capture("cat big", limit=None)
        self.assertEqual((len(out), len(err)), (100 * 65536, 65536))

    def test_names_with_spaces_and_quotes_end_to_end(self):
        pp = PoolProc(self, "--layout", "2x3c", "--warm", "headless=2", wait_warm=2)
        out = tmpdir(self, "shq")
        tests = ["a b", "it's", 'say "hi"', "x;touch /tmp/xnu-v4-pwn", "$(id)"]
        tmpl = ('for t in {tests}; do printf "ran[%s]\\n" "$t"; done; printf "csv[%s]\\n" {tests_csv}; '
                'cmp -s <(printf "%s\\n" {tests}) {tests_file} && echo same-file')
        rc, so, se = run_ci(pp.sock, "shard", "--slots", "2", "--tests", *tests, "--out", out, "--", tmpl)
        self.assertEqual(rc, 0, so + se)
        s = readjson(os.path.join(out, "summary.json"))
        logs = "".join(readtext(r["log"]) for r in s["shards"])
        for t in tests:
            self.assertIn(f"ran[{t}]", logs)
        self.assertEqual(logs.count("same-file"), 2)
        self.assertEqual(logs.count("csv["), 2)
        self.assertFalse(os.path.exists("/tmp/xnu-v4-pwn"))


def argparse_ns(**kw):
    import argparse
    base = {"tests": None, "manifest": None, "discover": None, "discover_local": False, "timings": None}
    base.update(kw)
    return argparse.Namespace(**base)


if __name__ == "__main__":
    unittest.main()
