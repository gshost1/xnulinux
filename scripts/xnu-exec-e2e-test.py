#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""xnu_exec_client.py and xnu-runnerd against the real xnu-broker and xnu-agentd (tools/agent), on this Linux host.

    python3 scripts/xnu-exec-e2e-test.py [-v] [-k PATTERN]

The two programs are built as tools/agent/test/run.sh builds them (AddressSanitizer + UndefinedBehaviorSanitizer, a
warning is an error): as they are, except that the channel's device is a socket (tools/agent/test/chan_sock.c) and
the agent's workspace helper is ./mount-helper in its directory (tools/agent/test/agentd_test.h). The two "devices"
are joined by tools/agent/test/test_agent.py's Relay, as fki joins /dev/xnu-chan1 and the guest's /dev/xnuchan1.
XNU_AGENT_BUILD=DIR uses binaries run.sh built there instead of building them.

Covered: the same commands give the same result through the real broker and through MockBroker (exit kinds, exit
codes, stdout/stderr bytes, 1 MiB of stdin, output through several credit windows, timeouts, spawn errors, the exact
environment and directory); protocol violations end the connection in both; cancel kills the command's process group;
SIGNAL; a terminal (PTY) with its size and WINCH; the workspace helper (ok and failed); the agent going away
(InstanceLost) and a new agent; two slots, each with its own broker (--chan/--socket), isolated; the CLI's stdin
streaming and signal forwarding; xnu-runnerd's per-slot broker start, revival and stop with the real binary; SSH
ControlMaster multiplexing against a throwaway local sshd (when there is one); and a latency comparison.
"""

import errno
import hashlib
import importlib.machinery
import importlib.util
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest

HERE = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(HERE)
AGENT = os.path.join(ROOT, "tools", "agent")
CLIENT = os.path.join(HERE, "xnu_exec_client.py")
sys.dont_write_bytecode = True
sys.path.insert(0, HERE)
import xnu_exec_client as xe  # noqa: E402


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


ta = load("xnu_agent_test", os.path.join(AGENT, "test", "test_agent.py"))   # (Relay)
rd = load("xnu_runnerd", os.path.join(HERE, "xnu-runnerd"))

TIMEOUT = 30
SAN = ["-O1", "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=undefined", "-Wall", "-Wextra", "-Werror"]
BUILD = None
RESULTS = {}


def build():
    """The sanitizer builds of xnu-broker and xnu-agentd (once)."""
    global BUILD
    if BUILD:
        return BUILD
    given = os.environ.get("XNU_AGENT_BUILD")
    if given and all(os.access(os.path.join(given, n), os.X_OK) for n in ("xnu-broker", "xnu-agentd")):
        BUILD = given
        return BUILD
    w = tempfile.mkdtemp(prefix="xnu-e2e-build-")
    cc = os.environ.get("CC", "cc")
    t = os.path.join(AGENT, "test")
    for out, src in (("xnu-broker", [os.path.join(AGENT, "xnu-broker.c"), os.path.join(AGENT, "xnu_exec.c"),
                                     os.path.join(t, "chan_sock.c")]),
                     ("xnu-agentd", ["-include", os.path.join(t, "agentd_test.h"), os.path.join(AGENT, "xnu-agentd.c"),
                                     os.path.join(AGENT, "agentd_gui.c"), os.path.join(AGENT, "xnu_exec.c"),
                                     os.path.join(t, "chan_sock.c")])):
        r = subprocess.run([cc, *SAN, *src, "-o", os.path.join(w, out)], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT)
        if r.returncode:
            raise RuntimeError(f"building {out}: {r.stdout.decode(errors='replace')}")
    BUILD = w
    return w


class Slot:
    """One slot's channel: a Relay, its broker (--chan HOST --socket SOCK) and the guest's agent on the other end."""

    def __init__(self, tc, d, name):
        self.tc, self.d, self.name = tc, os.path.join(d, name), name
        os.makedirs(self.d)
        self.host, self.hosted, self.sock = (os.path.join(self.d, n) for n in ("host", "hosted", "sock"))
        self.relay = ta.Relay(self.host, self.hosted)
        self.relay.start()
        self.logs = []
        self.broker = self.spawn("xnu-broker", "--chan", self.host, "--socket", self.sock)
        self.agent = None
        self.start_agent()
        tc.addCleanup(self.close)
        if not self.relay.host_spoke.wait(TIMEOUT):
            raise AssertionError("the broker did not open its device")
        if not xe.broker_ready(self.sock, TIMEOUT):
            raise AssertionError(f"{name}: no HELLO through the broker: {self.said()}")

    def spawn(self, prog, *args):
        log = open(os.path.join(self.d, f"{prog}.{len(self.logs)}.log"), "w+b")
        self.logs.append(log)
        return subprocess.Popen([os.path.join(build(), prog), *args], cwd=self.d, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log)

    def start_agent(self):
        self.agent = self.spawn("xnu-agentd", self.hosted)

    def kill_agent(self):
        self.agent.send_signal(signal.SIGKILL)
        self.agent.wait(TIMEOUT)

    def said(self):
        out = []
        for log in self.logs:
            log.flush()
            log.seek(0)
            out.append(log.read().decode(errors="replace"))
        return "\n".join(out)

    def close(self):
        for p in (self.agent, self.broker):
            if p and p.poll() is None:
                p.send_signal(signal.SIGTERM)
        for p in (self.agent, self.broker):
            if p:
                with __import__("contextlib").suppress(subprocess.TimeoutExpired):
                    p.wait(TIMEOUT)
        self.relay.close()
        text = self.said()
        for log in self.logs:
            log.close()
        if "Sanitizer" in text or "runtime error" in text:
            raise AssertionError(f"a sanitizer stopped a program in {self.name}:\n{text}")


def tmpdir(tc):
    d = tempfile.mkdtemp(prefix="xe", dir="/tmp")   # short: socket paths
    tc.addCleanup(shutil.rmtree, d, True)
    return d


def run(sock, argv, env=None, **kw):
    out = {1: bytearray(), 2: bytearray()}
    r = xe.BrokerClient(sock).run(argv, env if env is not None else {"PATH": "/usr/bin:/bin"},
                                  on_out=lambda s, b: out[s].extend(b), **kw)
    return r.kind, r.value, r.rc, r.reason, bytes(out[1]), bytes(out[2])


def gone(pid, timeout=TIMEOUT):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with open(f"/proc/{pid}/stat") as f:
                if f.read().split(") ", 1)[1].startswith("Z"):
                    return True
        except FileNotFoundError:
            return True
        time.sleep(0.01)
    return False


# --------------------------------------------------------------------------- real broker vs MockBroker

BLOB = bytes((i * 7 + (i >> 9)) & 0xff for i in range(1 << 20))
SCENARIOS = [
    ("exit status, both streams", ["/bin/sh", "-c", "echo out; echo err >&2; exit 7"], {}, {}),
    ("stdin 1 MiB through cat", ["/bin/cat"], {"stdin": BLOB}, {}),
    ("several credit windows of output", ["/bin/sh", "-c", "head -c 300000 /dev/zero | tr '\\0' x"], {}, {}),
    ("spawn error", ["/nonexistent/command"], {}, {}),
    ("cwd", ["/bin/pwd"], {"cwd": "/tmp"}, {}),
    ("environment exactly the START's", ["/usr/bin/env"], {}, {"ONLY": "this"}),
    ("signaled", ["/bin/sh", "-c", "kill -9 $$"], {}, {}),
    ("timeout", ["/bin/sleep", "1000"], {"timeout_ms": 300}, {}),
    ("command closes stdin", ["/bin/sh", "-c", "exec <&-; echo closed"], {"stdin": b"x" * 200000}, {}),
]


class TestParity(unittest.TestCase):
    """Every scenario, through the real broker + agent and through MockBroker: the same result."""

    def test_same_results(self):
        d = tmpdir(self)
        real = Slot(self, d, "real")
        mock = xe.MockBroker(os.path.join(d, "mock.sock")).start()
        self.addCleanup(mock.stop)
        for what, argv, kw, env in SCENARIOS:
            with self.subTest(what):
                e = env or {"PATH": "/usr/bin:/bin"}
                r = run(real.sock, argv, e, **kw)
                m = run(mock.path, argv, e, **kw)
                self.assertEqual(r[:4], m[:4], what)
                self.assertEqual((hashlib.sha256(r[4]).hexdigest(), r[5]), (hashlib.sha256(m[4]).hexdigest(), m[5]),
                                 what)
        self.assertEqual(run(real.sock, ["/bin/cat"], stdin=BLOB)[4], BLOB)
        self.assertEqual(run(real.sock, ["/nonexistent/command"])[:4], (xe.SPAWN_ERRNO, errno.ENOENT, 127, "spawn"))
        self.assertEqual(run(real.sock, ["/bin/sleep", "1000"], timeout_ms=300)[:4], (xe.TIMED_OUT, 0, 124, "timeout"))
        self.assertEqual(run(real.sock, ["/usr/bin/env"], {"ONLY": "this"})[4], b"ONLY=this\n")
        self.assertEqual(mock.errors, [])

    def test_transport_parity(self):
        d = tmpdir(self)
        real = Slot(self, d, "real")
        mock = xe.MockBroker(os.path.join(d, "mock.sock")).start()
        self.addCleanup(mock.stop)
        script = 'printf "%s|%s|%s\\n" "$1" "$2" "$GREETING"; read -r line; echo "in:$line"; echo e >&2; exit 5'
        got = []
        for path in (real.sock, mock.path):
            out = []
            rc = xe.BrokerTransport(path, base_env={"PATH": "/usr/bin:/bin"}).run(
                script, env={"GREETING": "hi there"}, args=("a b", "c"), stdin_data=b"stdin-line\n",
                on_out=lambda s, b: out.append((s, b)))
            got.append((rc, b"".join(b for s, b in out if s == 1), b"".join(b for s, b in out if s == 2)))
        self.assertEqual(got[0], ((5, None), b"a b|c|hi there\nin:stdin-line\n", b"e\n"))
        self.assertEqual(got[0], got[1])

    def test_after_the_exit_both_take_the_clients_frames(self):
        # an EXIT that comes before the client's CLOSE(stdin) (a spawn error, at once): the broker shuts down only its
        # side, so that CLOSE is still written and the client reads the EXIT, not a lost instance
        d = tmpdir(self)
        real = Slot(self, d, "real")
        mock = xe.MockBroker(os.path.join(d, "mock.sock")).start()
        self.addCleanup(mock.stop)
        for path in (real.sock, mock.path):
            with self.subTest(broker="real" if path == real.sock else "mock"):
                s = socket.socket(socket.AF_UNIX)
                self.addCleanup(s.close)
                s.settimeout(TIMEOUT)
                s.connect(path)
                r = xe.FrameReader()
                while not any(f[0] == xe.HELLO for f in r.feed(s.recv(4096))):
                    pass
                s.sendall(xe.frame(xe.START, 0, 0, xe.encode_start(["/nonexistent/command"], {"PATH": "/bin"})))
                got, data = [], b"x"
                while data:   # to the end of what the broker sends: the EXIT, then its side's shutdown
                    data = s.recv(4096)
                    got += [f[:2] for f in r.feed(data)]
                self.assertEqual(got[-1], (xe.EXIT, 0))
                s.sendall(xe.frame(xe.CLOSE, xe.STDIN))   # (a broker that closed would fail this with EPIPE)

    def test_violations_end_the_connection_in_both(self):
        d = tmpdir(self)
        real = Slot(self, d, "real")
        mock = xe.MockBroker(os.path.join(d, "mock.sock")).start()
        self.addCleanup(mock.stop)
        start = xe.frame(xe.START, 0, 0, xe.encode_start(["/bin/sleep", "1000"], {"PATH": "/bin"}))
        bad = {
            "SIGNAL 0": xe.frame(xe.SIGNAL, 0, 0, struct.pack("<I", 0)),
            "SIGNAL 40": xe.frame(xe.SIGNAL, 0, 0, struct.pack("<I", 40)),
            "DATA after CLOSE(stdin)": xe.frame(xe.CLOSE, xe.STDIN) + xe.frame(xe.DATA, xe.STDIN, 0, b"x"),
            "CLOSE with a payload": xe.frame(xe.CLOSE, xe.STDOUT, 0, b"x"),
            "empty DATA": xe.frame(xe.DATA, xe.STDIN, 0, b""),
            "WINCH of 4 bytes": xe.frame(xe.WINCH, 0, 0, b"\0" * 4),
            "CREDIT for stream 3": xe.frame(xe.CREDIT, 3, 0, struct.pack("<I", 1)),
            "nonzero session": xe.frame(xe.CLOSE, xe.STDIN, 5),
            "DATA longer than a frame": struct.pack("<IBBHI", xe.XE_DATA_MAX + 1, xe.DATA, 0, 0, 0),
        }
        for what, frames in bad.items():
            for path in (real.sock, mock.path):
                with self.subTest(what=what, broker="real" if path == real.sock else "mock"):
                    s = socket.socket(socket.AF_UNIX)
                    s.settimeout(TIMEOUT)
                    s.connect(path)
                    r = xe.FrameReader()
                    while not any(f[0] == xe.HELLO for f in r.feed(s.recv(4096))):
                        pass
                    s.sendall(start + frames)
                    ended = False
                    end = time.monotonic() + TIMEOUT
                    while time.monotonic() < end:
                        try:
                            data = s.recv(65536)
                        except ConnectionResetError:
                            data = b""
                        if not data:
                            ended = True
                            break
                    s.close()
                    self.assertTrue(ended, f"{what}: the connection is still there")


# --------------------------------------------------------------------------- the real programs with the client

class TestRealBroker(unittest.TestCase):
    def setUp(self):
        self.d = tmpdir(self)
        self.slot = Slot(self, self.d, "g0")

    def test_cancel_kills_the_process_group(self):
        cancel = threading.Event()
        pids = []

        def out(s, b):
            pids.extend(int(x) for x in b.split())
            cancel.set()

        r = xe.BrokerClient(self.slot.sock).run(["/bin/sh", "-c", "sleep 1000 & echo $!; wait"], {"PATH": "/bin"},
                                                on_out=out, cancel=cancel)
        self.assertEqual((r.kind, r.rc, r.reason), (xe.TIMED_OUT, 124, "timeout"))
        self.assertTrue(pids and gone(pids[0]), f"the command's child {pids} outlived the cancelled session")

    def test_signal(self):
        box = []
        r = xe.BrokerClient(self.slot.sock).run(
            ["/bin/sh", "-c", "trap 'echo term; exit 3' TERM; echo ready; while :; do sleep 0.05; done"],
            {"PATH": "/usr/bin:/bin"}, on_out=lambda s, b: box.append(15) if b"ready" in b else None, signal_box=box)
        self.assertEqual((r.kind, r.value), (xe.EXITED, 3))

    def test_pty_size_and_winch(self):
        winch, out = [], bytearray()

        def on(s, b):
            out.extend(b)
            if b"ready" in out and not winch and b"40 120" not in out:
                winch.append((40, 120, 0, 0))

        r = xe.BrokerClient(self.slot.sock).run(
            ["/bin/bash", "-c", "stty size; trap 'stty size; exit 0' WINCH; echo ready; "
                                "while :; do sleep 0.05; done"],
            {"PATH": "/usr/bin:/bin", "TERM": "xterm"}, on_out=on, pty=True, winsize=(33, 101, 0, 0), winch_box=winch,
            timeout_ms=20000)
        self.assertEqual((r.kind, r.value), (xe.EXITED, 0), bytes(out))
        self.assertIn(b"33 101", out)
        self.assertIn(b"40 120", out)

    def test_workspace_helper(self):
        helper = os.path.join(self.slot.d, "mount-helper")
        with open(helper, "w") as f:
            f.write("#!/bin/sh\necho called >> mount.calls\nexit ${XE_TEST_MOUNT_RC:-0}\n")
        os.chmod(helper, 0o755)
        self.assertEqual(run(self.slot.sock, ["/bin/echo", "mounted"], workspace=True)[2:5], (0, None, b"mounted\n"))
        with open(helper, "w") as f:
            f.write("#!/bin/sh\necho called >> mount.calls\nexit 3\n")
        self.assertEqual(run(self.slot.sock, ["/bin/echo", "x"], workspace=True)[:5],
                         (xe.SPAWN_ERRNO, 3, 127, "spawn", b""))
        with open(os.path.join(self.slot.d, "mount.calls")) as f:
            self.assertEqual(f.read(), "called\ncalled\n")

    def test_instance_lost_and_a_new_agent(self):
        t = threading.Thread(target=lambda: RESULTS.__setitem__("lost", run(self.slot.sock, ["/bin/sleep", "1000"])))
        t.start()
        time.sleep(0.3)
        self.slot.kill_agent()
        t.join(TIMEOUT)
        self.assertEqual(RESULTS["lost"][:4], (xe.INSTANCE_LOST, 0, 255, "lost"))
        self.assertFalse(xe.broker_ready(self.slot.sock, 0.3), "HELLO without an agent")
        self.assertEqual(run(self.slot.sock, ["/bin/true"], hello_timeout=0.3)[:4], (xe.INSTANCE_LOST, 0, 255, "lost"))
        self.slot.start_agent()
        self.assertTrue(xe.broker_ready(self.slot.sock, TIMEOUT))
        self.assertEqual(run(self.slot.sock, ["/bin/echo", "back"])[2:5], (0, None, b"back\n"))

    def test_cli_stdin_streams_and_signals(self):
        # the producer's first line must come back before the producer ends: stdin is read as it comes
        p = subprocess.Popen(f"(echo first; sleep 2; echo second) | {sys.executable} -I {CLIENT} --socket "
                             f"{self.slot.sock} -- /bin/cat", shell=True, stdout=subprocess.PIPE)
        t0 = time.monotonic()
        line = p.stdout.readline()
        first = time.monotonic() - t0
        rest = p.stdout.read()
        p.stdout.close()
        self.assertEqual((line, rest, p.wait(TIMEOUT)), (b"first\n", b"second\n", 0))
        self.assertLess(first, 1.5, f"the first line took {first:.2f}s: stdin was held until the producer ended")
        q = subprocess.Popen([sys.executable, "-I", CLIENT, "--socket", self.slot.sock, "--", "/bin/sh", "-c",
                              "trap 'echo got-term; exit 3' TERM; echo ready; while :; do sleep 0.05; done"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        self.assertEqual(q.stdout.readline(), b"ready\n")
        q.send_signal(signal.SIGTERM)
        self.assertEqual(q.stdout.read(), b"got-term\n")
        q.stdout.close()
        self.assertEqual(q.wait(TIMEOUT), 3)


class TestSlots(unittest.TestCase):
    def test_two_slots_each_with_its_broker(self):
        d = tmpdir(self)
        g = [Slot(self, d, "g0"), Slot(self, d, "g1")]
        res = {}

        def job(i):
            res[i] = run(g[i].sock, ["/bin/sh", "-c", 'for n in 1 2 3 4 5; do echo "$SLOT:$n"; done'],
                         {"PATH": "/usr/bin:/bin", "SLOT": f"g{i}"})

        ts = [threading.Thread(target=job, args=(i,)) for i in (0, 1) for _ in range(1)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(TIMEOUT)
        for i in (0, 1):
            self.assertEqual(res[i][4], "".join(f"g{i}:{n}\n" for n in range(1, 6)).encode())
        g[1].kill_agent()
        self.assertFalse(xe.broker_ready(g[1].sock, 0.3))
        self.assertEqual(run(g[0].sock, ["/bin/echo", "g0 still"])[4], b"g0 still\n")


class TestRunnerdBroker(unittest.TestCase):
    """xnu-runnerd's RealPoolBackend starting, reviving and stopping the real broker for a slot."""

    def test_start_revive_stop(self):
        d = tmpdir(self)
        relay = ta.Relay(os.path.join(d, "host"), os.path.join(d, "hosted"))
        relay.start()
        self.addCleanup(relay.close)
        # the slot backend (this tree's xnulinux-boot.sh has --slot), its broker on the slot's channel
        a = types.SimpleNamespace(guest_backend="slot", poc_dir=os.path.dirname(HERE), transport="auto",
                                  broker_bin=os.path.join(build(), "xnu-broker"), shm_dir=os.path.join(d, "shm"),
                                  guest_user="xnu", run_dir=os.path.join(d, "run"))
        spec = rd.SlotSpec(0, [1, 2, 3], a.run_dir, os.path.join(d, "host"))
        backend = rd.RealPoolBackend(a, [spec], {"backend": "disk"})
        slot = rd.Slot(spec)
        os.makedirs(backend.slot_dir(slot))
        self.addCleanup(lambda: backend.stop_broker(slot))
        agent = subprocess.Popen([os.path.join(build(), "xnu-agentd"), os.path.join(d, "hosted")], cwd=d,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (agent.poll() is None and agent.terminate(), agent.wait(TIMEOUT)))
        backend.start_broker(slot)
        t = xe.BrokerTransport(spec.broker_sock, base_env={"PATH": "/usr/bin:/bin"})
        self.assertTrue(t.ready(TIMEOUT), "no HELLO through the slot's broker")
        self.assertEqual(t.run("echo slot $XNU_X", env={"XNU_X": "0"}, on_out=lambda s, b: RESULTS.__setitem__(
            "slot0", b)), (0, None))
        self.assertEqual(RESULTS["slot0"], b"slot 0\n")
        st = os.stat(spec.broker_sock)
        self.assertEqual(st.st_mode & 0o777, 0o600)
        # the broker dies: an exec finds the session lost, the backend starts a new broker, the next exec works
        backend.brokers[0].send_signal(signal.SIGKILL)
        backend.brokers[0].wait(TIMEOUT)
        self.assertEqual(t.run("true")[1], "lost")
        self.assertTrue(backend.revive_broker(slot))
        self.assertTrue(t.ready(TIMEOUT))
        self.assertEqual(t.run("exit 4"), (4, None))
        self.assertFalse(backend.revive_broker(slot), "a broker that runs is not started again")
        backend.stop_broker(slot)
        self.assertFalse(os.path.exists(spec.broker_sock), "the broker's socket outlived it")


# --------------------------------------------------------------------------- SSH multiplexing, latency

def throwaway_sshd(d):
    """sshd as this user on 127.0.0.1 with a key of its own; None when it cannot run here."""
    sshd = shutil.which("sshd") or "/usr/sbin/sshd"
    if not os.access(sshd, os.X_OK) or not shutil.which("ssh-keygen"):
        return None
    for n in ("host", "user"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", os.path.join(d, n)], check=True)
    with open(os.path.join(d, "user.pub")) as f, open(os.path.join(d, "authorized_keys"), "w") as g:
        g.write(f.read())
    os.chmod(os.path.join(d, "authorized_keys"), 0o600)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    conf = os.path.join(d, "sshd_config")
    with open(conf, "w") as f:
        f.write(f"Port {port}\nListenAddress 127.0.0.1\nHostKey {d}/host\nAuthorizedKeysFile {d}/authorized_keys\n"
                f"PidFile {d}/sshd.pid\nUsePAM no\nStrictModes no\nPasswordAuthentication no\n"
                "KbdInteractiveAuthentication no\nPermitRootLogin no\nX11Forwarding no\nAllowTcpForwarding no\n"
                "AllowAgentForwarding no\nPermitTunnel no\n")
    with open(os.path.join(d, "sshd.log"), "wb") as slog:
        p = subprocess.Popen([sshd, "-D", "-e", "-f", conf], stdout=subprocess.DEVNULL, stderr=slog)
    end = time.monotonic() + 10
    while time.monotonic() < end:
        if p.poll() is not None:
            return None
        with __import__("contextlib").suppress(OSError):
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return p, port
        time.sleep(0.05)
    p.kill()
    return None


def p50(v):
    v = sorted(v)
    return v[len(v) // 2]


class TestSshMux(unittest.TestCase):
    def test_controlmaster_multiplexing(self):
        d = tmpdir(self)
        got = throwaway_sshd(d)
        if not got:
            self.skipTest("no sshd that runs as this user here")
        p, port = got
        self.addCleanup(lambda: (p.terminate(), p.wait(10)))
        wrap = os.path.join(d, "ssh")   # the port: SshTransport speaks to port 22 as a guest's sshd listens there
        with open(wrap, "w") as f:
            f.write(f'#!/bin/sh\nexec ssh -p {port} "$@"\n')
        os.chmod(wrap, 0o755)
        user = os.environ.get("USER") or __import__("pwd").getpwuid(os.getuid()).pw_name
        env = dict(os.environ)
        plain = xe.SshTransport("127.0.0.1", user, os.path.join(d, "user"), host_env=env, ssh_bin=wrap)
        cp = xe.control_path(os.path.join(d, "cm"), "g0-b1")
        self.assertIsNotNone(cp)
        self.assertEqual(os.stat(os.path.join(d, "cm")).st_mode & 0o777, 0o700)
        mux = xe.SshTransport("127.0.0.1", user, os.path.join(d, "user"), host_env=env, ssh_bin=wrap, control_path=cp)
        self.assertTrue(plain.ready(10))
        self.assertTrue(mux.ready(10))   # the first command makes the master
        timing = {}
        for name, t in (("plain", plain), ("mux", mux)):
            v = []
            for _ in range(10):
                t0 = time.monotonic()
                self.assertEqual(t.run("true"), (0, None))
                v.append(time.monotonic() - t0)
            timing[name] = p50(v)
        out = []
        self.assertEqual(mux.run('echo "$X"', env={"X": "via the master"}, on_out=lambda s, b: out.append(b)), (0, None))
        self.assertEqual(b"".join(out), b"via the master\n")
        sockets = [n for n in os.listdir(os.path.join(d, "cm"))]
        self.assertEqual(len(sockets), 1, sockets)
        mux.close()
        end = time.monotonic() + 10
        while os.listdir(os.path.join(d, "cm")) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual(os.listdir(os.path.join(d, "cm")), [], "the master outlived close()")
        RESULTS["ssh"] = timing
        sys.stderr.write(f"\n  ssh exec(true) p50 over loopback: plain {timing['plain'] * 1000:.1f} ms, "
                         f"ControlMaster {timing['mux'] * 1000:.1f} ms\n")
        self.assertLess(timing["mux"], timing["plain"])

    def test_control_path_guard(self):
        d = tmpdir(self)
        self.assertIsNone(xe.control_path(os.path.join(d, "x" * 80), "g0-1"), "a path too long for a socket")
        os.makedirs(os.path.join(d, "open"), mode=0o755)
        os.chmod(os.path.join(d, "open"), 0o755)
        with self.assertRaises(PermissionError):
            xe.control_path(os.path.join(d, "open"), "g0-1")
        argv = xe.SshTransport("192.0.2.1", control_path="/run/x/g0-b1").argv("true")
        self.assertIn("ControlMaster=auto", argv)
        self.assertIn("ControlPath=/run/x/g0-b1", argv)
        self.assertNotIn("ControlMaster=auto", xe.SshTransport("192.0.2.1").argv("true"))


class TestLatency(unittest.TestCase):
    def test_exec_round_trip(self):
        d = tmpdir(self)
        real = Slot(self, d, "lat")
        mock = xe.MockBroker(os.path.join(d, "mock.sock")).start()
        self.addCleanup(mock.stop)
        res = {}
        for name, path in (("real broker+agent (socket relay for the channel)", real.sock), ("MockBroker", mock.path)):
            v = []
            for _ in range(40):
                t0 = time.monotonic()
                self.assertEqual(run(path, ["/bin/true"])[2], 0)
                v.append(time.monotonic() - t0)
            res[name] = p50(v)
        sys.stderr.write("\n" + "".join(f"  exec(/bin/true) p50 {k}: {v * 1000:.2f} ms\n" for k, v in res.items()))
        self.assertLess(res["real broker+agent (socket relay for the channel)"], 0.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
