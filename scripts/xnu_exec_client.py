#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""xnu-exec-v1 from the Linux host, in Python's standard library alone, for xnu-runnerd and xnu-ci.

- BrokerClient: a client of xnu-broker's socket (/run/xnulinux/agent.sock, mode 0600). One connection is one command:
  wait for the broker's HELLO, send START, stream stdin as DATA within the stream's credit, take stdout/stderr DATA
  and give CREDIT back as the bytes are passed on, end on EXIT. The frames and their rules are those of
  tools/agent/xnu_exec.h (xnu-exec-v1, as added by #144); a client always speaks session 0.
- MockBroker: the broker's side of the same socket, with the agent's part played by local processes: it checks every
  frame as xnu-broker does (session 0, a START that xe_start_ok accepts, credit within the window) and runs the
  command with exactly the given argv, environment and directory, in a process group of its own. xnu-runnerd's
  --dry-run and the tests use it, so the client path they exercise is the real one.
- Transports (BrokerTransport, SshTransport, LocalTransport): "run this script in the guest, stream its output, tell
  me how it ended", whichever way the guest is reached.

As a command:  xnu_exec_client.py --socket PATH [--wait-ready SECONDS] [--timeout S] [--cwd DIR] [-e K=V]... -- ARGV...
               (stdin is passed to the command; exit status as a shell gives it: 128+N for a signal, 124 timed out,
               127 not started, 255 instance lost)
"""

import argparse
import contextlib
import os
import re
import secrets
import select
import shlex
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

XE_MAGIC = b"XNUEXEC1"
XE_VERSION = 1
XE_HDR = 12
XE_WINDOW = 65536
XE_DATA_MAX = 16384
XE_START_MAX = 262144
XE_HELLO_LEN = 28
XE_START_FIXED = 24

HELLO, START, DATA, CREDIT, CLOSE, SIGNAL, WINCH, EXIT = range(1, 9)
STDIN, STDOUT, STDERR = 0, 1, 2
EXITED, SIGNALED, SPAWN_ERRNO, TIMED_OUT, INSTANCE_LOST = range(1, 6)
START_PTY, START_WORKSPACE = 1, 2

EXIT_NAMES = {EXITED: "exited", SIGNALED: "signaled", SPAWN_ERRNO: "spawn_errno", TIMED_OUT: "timed_out",
              INSTANCE_LOST: "instance_lost"}

DEFAULT_SOCKET = "/run/xnulinux/agent.sock"
GUEST_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


class ProtocolError(Exception):
    pass


def frame(ftype, arg=0, sid=0, payload=b""):
    return struct.pack("<IBBHI", len(payload), ftype, arg, 0, sid) + payload


def hello_payload(epoch, ack=0):
    return XE_MAGIC + struct.pack("<IQQ", XE_VERSION, epoch, ack)


def encode_start(argv, env, cwd="", flags=0, timeout_ms=0, winsize=(0, 0, 0, 0)):
    """START's payload: the fixed part, then cwd, argv, env, each ended by a 0 byte."""
    if not argv or not argv[0]:
        raise ValueError("argv[0] is required")
    if flags & ~(START_PTY | START_WORKSPACE):
        raise ValueError("unknown START flags")
    envs = [f"{k}={v}" for k, v in env.items()] if isinstance(env, dict) else list(env)
    strings = [cwd or ""] + list(argv) + envs
    for s in strings:
        if "\0" in s:
            raise ValueError("a 0 byte in an argument, the environment or the directory")
    rows, cols, xp, yp = winsize
    body = b"".join(s.encode() + b"\0" for s in strings)
    p = struct.pack("<IIHHHHII", flags, timeout_ms, rows, cols, xp, yp, len(argv), len(envs)) + body
    if len(p) > XE_START_MAX:
        raise ValueError(f"START is {len(p)} bytes, more than {XE_START_MAX}")
    return p


def start_ok(p):
    """xe_start_ok: is a START payload well formed?"""
    if len(p) < XE_START_FIXED + 2:
        return False
    flags, _t, _r, _c, _x, _y, argc, envc = struct.unpack_from("<IIHHHHII", p)
    if flags & ~(START_PTY | START_WORKSPACE) or not argc or argc > len(p) or envc > len(p) or p[-1] != 0:
        return False
    strings = p[XE_START_FIXED:].count(b"\0")
    first = p.index(b"\0", XE_START_FIXED)
    return strings == 1 + argc + envc and p[first + 1] != 0


def decode_start(p):
    flags, timeout_ms, rows, cols, xp, yp, argc, envc = struct.unpack_from("<IIHHHHII", p)
    parts = p[XE_START_FIXED:-1].split(b"\0")
    cwd = parts[0].decode()
    argv = [x.decode() for x in parts[1:1 + argc]]
    env = {}
    for e in parts[1 + argc:1 + argc + envc]:
        k, _, v = e.decode().partition("=")
        env[k] = v
    return {"flags": flags, "timeout_ms": timeout_ms, "winsize": (rows, cols, xp, yp), "argv": argv, "env": env,
            "cwd": cwd}


def header_ok(ftype, arg, sid, ln, zero=0):
    """xe_header_ok (tools/agent/xnu_exec.c): what a frame's header may say, whoever sent it. A frame that breaks it
    ends the stream it came on, in the broker and the agent alike, so the mock and the client hold to it too."""
    stream = ftype in (DATA, CREDIT, CLOSE)
    if zero or not HELLO <= ftype <= EXIT or arg >= (3 if stream else 1):
        return False
    if ftype == HELLO:
        return ln == XE_HELLO_LEN and not sid
    if ftype == START:
        return XE_START_FIXED < ln <= XE_START_MAX
    if ftype == DATA:
        return 0 < ln <= XE_DATA_MAX
    if ftype == CLOSE:
        return ln == 0
    if ftype in (CREDIT, SIGNAL):
        return ln == 4
    return ln == 8   # WINCH, EXIT


ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def check_env(env):
    """Environment names as a shell takes them in `export NAME=...`: anything else is refused, on every transport (the
    SSH path builds a command line from them)."""
    for k in (env or {}):
        if not isinstance(k, str) or not ENV_NAME_RE.match(k):
            raise ValueError(f"bad environment variable name {k!r}")
    return env


class FrameReader:
    """Whole frames out of a byte stream; a header that xe_header_ok refuses raises ProtocolError."""

    def __init__(self, max_payload=XE_START_MAX):
        self.buf = bytearray()
        self.max_payload = max_payload

    def feed(self, data):
        self.buf += data
        out = []
        while len(self.buf) >= XE_HDR:
            ln, ftype, arg, zero, sid = struct.unpack_from("<IBBHI", self.buf)
            if ln > self.max_payload or not header_ok(ftype, arg, sid, ln, zero):
                raise ProtocolError(f"bad frame header type={ftype} arg={arg} len={ln}")
            if len(self.buf) < XE_HDR + ln:
                break
            out.append((ftype, arg, sid, bytes(self.buf[XE_HDR:XE_HDR + ln])))
            del self.buf[:XE_HDR + ln]
        return out


class ExecResult:
    def __init__(self, kind, value, elapsed=0.0):
        self.kind, self.value, self.elapsed = kind, value, elapsed

    @property
    def rc(self):
        return {EXITED: self.value, SIGNALED: 128 + self.value, SPAWN_ERRNO: 127, TIMED_OUT: 124,
                INSTANCE_LOST: 255}.get(self.kind, 255)

    @property
    def reason(self):
        return {EXITED: None, SIGNALED: None, SPAWN_ERRNO: "spawn", TIMED_OUT: "timeout",
                INSTANCE_LOST: "lost"}.get(self.kind, "lost")

    def __repr__(self):
        return f"ExecResult({EXIT_NAMES.get(self.kind, self.kind)}, {self.value})"


class BrokerClient:
    def __init__(self, path=DEFAULT_SOCKET, connect_timeout=5.0):
        self.path = path
        self.connect_timeout = connect_timeout
        self.sock = None
        self.reader = FrameReader()
        self.pending = []
        self.peer_epoch = None

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:   # (a broker that was killed leaves its socket: refused)
            s.settimeout(self.connect_timeout)
            s.connect(self.path)
            s.setblocking(False)
        except BaseException:
            s.close()
            raise
        self.sock = s

    def close(self):
        if self.sock:
            with contextlib.suppress(OSError):
                self.sock.close()
            self.sock = None

    def _recv_frames(self, timeout):
        r, _, _ = select.select([self.sock], [], [], max(0.0, timeout))
        if not r:
            return []
        try:
            data = self.sock.recv(1 << 16)
        except BlockingIOError:
            return []
        if not data:
            raise EOFError
        return self.reader.feed(data)

    def wait_hello(self, timeout):
        """True once the broker says HELLO: the hosted system's agent is there."""
        if self.sock is None:
            self.connect()
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            try:
                frames = self._recv_frames(min(left, 0.25))
            except EOFError:
                return False
            for i, f in enumerate(frames):
                if f[0] == HELLO:
                    if len(f[3]) != XE_HELLO_LEN or f[3][:8] != XE_MAGIC:
                        raise ProtocolError("bad HELLO")
                    if struct.unpack_from("<I", f[3], 8)[0] != XE_VERSION:
                        raise ProtocolError("HELLO of another xnu-exec version")
                    self.peer_epoch = struct.unpack_from("<Q", f[3], 12)[0]
                    self.pending.extend(frames[i + 1:])   # (what came before it is already there)
                    return True
                self.pending.append(f)

    def _sendall(self, data, deadline=None):
        view = memoryview(data)
        while view:
            try:
                n = self.sock.send(view)
                view = view[n:]
            except BlockingIOError:
                left = None if deadline is None else max(0.0, deadline - time.monotonic())
                select.select([], [self.sock], [], 0.5 if left is None else min(0.5, left))

    def run(self, argv, env, cwd="", stdin=None, on_out=None, timeout_ms=0, workspace=False, pty=False,
            winsize=(24, 80, 0, 0), hello_timeout=10.0, stdin_fd=None, signal_box=None, winch_box=None,
            cancel=None):
        """Runs one command. stdin: bytes, a readable binary file, or None; stdin_fd: a raw descriptor (PTY use).
        on_out(stream, bytes). signal_box/winch_box: lists the caller appends to (from a signal handler) to send
        SIGNAL / WINCH. cancel: a threading.Event; once set, the connection is closed (the broker then kills the
        command's process group) and TIMED_OUT is returned. Returns ExecResult."""
        t0 = time.monotonic()
        try:   # whatever happens (the broker gone between HELLO and START too), the connection is closed
            return self._run(t0, argv, env, cwd, stdin, on_out, timeout_ms, workspace, pty, winsize, hello_timeout,
                             stdin_fd, signal_box, winch_box, cancel)
        except (OSError, ProtocolError, EOFError):
            return ExecResult(INSTANCE_LOST, 0, time.monotonic() - t0)
        finally:
            self.close()

    def _run(self, t0, argv, env, cwd, stdin, on_out, timeout_ms, workspace, pty, winsize, hello_timeout, stdin_fd,
             signal_box, winch_box, cancel):
        if not self.wait_hello(hello_timeout):
            return ExecResult(INSTANCE_LOST, 0, time.monotonic() - t0)
        flags = (START_PTY if pty else 0) | (START_WORKSPACE if workspace else 0)
        self._sendall(frame(START, 0, 0, encode_start(argv, env, cwd, flags, timeout_ms,
                                                      winsize if pty else (0, 0, 0, 0))))
        credit = XE_WINDOW
        src = stdin
        if isinstance(stdin, (bytes, bytearray)):
            src = memoryview(bytes(stdin))
        stdin_open = stdin is not None or stdin_fd is not None
        if not stdin_open:
            self._sendall(frame(CLOSE, STDIN, 0))
        out_closed = set()
        hard_deadline = None if not timeout_ms else t0 + timeout_ms / 1000.0 + 30.0
        frames = self.pending
        self.pending = []
        while True:
            for ftype, arg, sid, p in frames:
                if sid != 0:
                    raise ProtocolError("frame for a session other than 0")
                if ftype == DATA and arg in (STDOUT, STDERR):
                    if on_out:
                        on_out(arg, p)
                    if p:
                        self._sendall(frame(CREDIT, arg, 0, struct.pack("<I", len(p))))
                elif ftype == CREDIT and arg == STDIN:
                    credit += struct.unpack("<I", p)[0]
                    if credit > XE_WINDOW:
                        raise ProtocolError("credit beyond the window")
                elif ftype == CLOSE and arg == STDIN:
                    stdin_open = False   # the command closed its stdin: no more is wanted
                    src = None
                elif ftype == CLOSE:
                    out_closed.add(arg)
                elif ftype == EXIT:
                    kind, value = struct.unpack("<II", p)
                    return ExecResult(kind, value, time.monotonic() - t0)
            while signal_box:
                self._sendall(frame(SIGNAL, 0, 0, struct.pack("<I", signal_box.pop(0))))
            while winch_box:
                self._sendall(frame(WINCH, 0, 0, struct.pack("<HHHH", *winch_box.pop(0))))
            # stdin within the credit
            if stdin_open and credit > 0 and stdin_fd is None:
                if isinstance(src, memoryview):
                    n = min(len(src), credit, XE_DATA_MAX)
                    if n:
                        self._sendall(frame(DATA, STDIN, 0, src[:n].tobytes()))
                        src = src[n:]
                        credit -= n
                    if not len(src):
                        self._sendall(frame(CLOSE, STDIN, 0))
                        stdin_open = False
                elif src is not None:
                    chunk = src.read(min(credit, XE_DATA_MAX))
                    if chunk:
                        self._sendall(frame(DATA, STDIN, 0, chunk))
                        credit -= len(chunk)
                    else:
                        self._sendall(frame(CLOSE, STDIN, 0))
                        stdin_open = False
            if (hard_deadline and time.monotonic() > hard_deadline) or (cancel is not None and cancel.is_set()):
                return ExecResult(TIMED_OUT, 0, time.monotonic() - t0)
            rl = [self.sock]
            if stdin_fd is not None and stdin_open and credit > 0:
                rl.append(stdin_fd)
            more = stdin_open and credit > 0 and stdin_fd is None and src is not None
            r, _, _ = select.select(rl, [], [], 0 if more else 0.2)
            frames = []
            if stdin_fd is not None and stdin_fd in r:
                chunk = os.read(stdin_fd, min(credit, XE_DATA_MAX))
                if chunk:
                    self._sendall(frame(DATA, STDIN, 0, chunk))
                    credit -= len(chunk)
                else:
                    self._sendall(frame(CLOSE, STDIN, 0))
                    stdin_open = False
            if self.sock in r:
                try:
                    data = self.sock.recv(1 << 16)
                except BlockingIOError:
                    data = None
                if data == b"":
                    return ExecResult(INSTANCE_LOST, 0, time.monotonic() - t0)
                if data:
                    frames = self.reader.feed(data)


def broker_ready(path, timeout):
    """--wait-ready: is the hosted system's agent there? A broker just started makes its socket a moment later: that
    is waited for too, within the same timeout."""
    deadline = time.monotonic() + timeout
    while not path or not os.path.exists(path):
        if not path or time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    c = BrokerClient(path, connect_timeout=min(2.0, max(0.1, timeout)))
    try:
        return c.wait_hello(max(0.0, deadline - time.monotonic()))
    except (OSError, ProtocolError):
        return False
    finally:
        c.close()


# --------------------------------------------------------------------------- the broker's side, for tests and dry runs

class MockBroker:
    """A broker socket whose agent is local processes. ready=False: no HELLO (no agent); a callable: whether the agent
    is there, asked at each connection and while a client waits (as the broker: a client that came before the agent
    gets its HELLO when the agent is there). lose=True: every START ends with EXIT InstanceLost. workspace_hook(): what XE_START_WORKSPACE does
    first (returns an exit status, 0 = ok)."""

    def __init__(self, path, ready=True, lose=False, workspace_hook=None, epoch=None):
        self.path = path
        self.ready = ready
        self.lose = lose
        self.workspace_hook = workspace_hook
        self.epoch = epoch or (secrets.randbits(63) | 1)
        self.starts = []
        self.errors = []
        self.lock = threading.Lock()
        self.stopping = False
        self.lsock = None
        self.thread = None

    def start(self):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.path)
        os.chmod(self.path, 0o600)
        s.listen(64)
        s.settimeout(0.2)
        self.lsock = s
        self.thread = threading.Thread(target=self._accept, daemon=True, name=f"mock-broker:{self.path}")
        self.thread.start()
        return self

    def stop(self):
        self.stopping = True
        if self.thread:
            self.thread.join(timeout=2)
        if self.lsock:
            with contextlib.suppress(OSError):
                self.lsock.close()
        with contextlib.suppress(OSError):
            os.unlink(self.path)

    def _accept(self):
        while not self.stopping:
            try:
                c, _ = self.lsock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _err(self, why):
        with self.lock:
            self.errors.append(why)

    @staticmethod
    def _end(c):
        """After the EXIT, as the broker does: shut down only this side and let the client close. A close here would
        fail a write the client has not made yet (its CLOSE(stdin) right after START), and it would take that for a
        lost instance before it read the EXIT."""
        with contextlib.suppress(OSError):
            c.shutdown(socket.SHUT_WR)
        with contextlib.suppress(OSError):
            c.settimeout(5)
            while c.recv(4096):
                pass

    def _serve(self, c):
        c.setblocking(True)
        reader = FrameReader()
        proc = None
        ready = self.ready() if callable(self.ready) else self.ready
        try:
            while not ready and callable(self.ready) and not self.stopping:
                if select.select([c], [], [], 0.02)[0]:
                    break   # the client wrote, or went away, before any HELLO: as below
                ready = self.ready()
            if ready:
                c.sendall(frame(HELLO, 0, 0, hello_payload(self.epoch, 0)))
            started = None
            early = []   # frames that came with START, in the same read: they are the session's
            while started is None:
                data = c.recv(1 << 16)
                if not data:
                    return
                for ftype, arg, sid, p in reader.feed(data):
                    if started is not None:
                        early.append((ftype, arg, sid, p))
                        continue
                    if sid or ftype in (HELLO, EXIT):
                        self._err(f"client frame type={ftype} sid={sid}")
                        return
                    if ftype == START:
                        if not start_ok(p):
                            self._err("bad START")
                            return
                        started = decode_start(p)
                        continue
                    self._err(f"frame type={ftype} before START")
                    return
            with self.lock:
                self.starts.append(started)
            if not ready or self.lose:
                c.sendall(frame(EXIT, 0, 0, struct.pack("<II", INSTANCE_LOST, 0)))
                self._end(c)
                return
            self._run(c, reader, started, early)
        except (OSError, ProtocolError) as e:
            self._err(f"{type(e).__name__}: {e}")
        finally:
            if proc:
                with contextlib.suppress(Exception):
                    os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(OSError):
                c.close()

    def _run(self, c, reader, st, early=()):
        wlock = threading.Lock()

        def send(b):
            with wlock:
                c.sendall(b)

        if st["flags"] & START_WORKSPACE and self.workspace_hook:
            rc = self.workspace_hook()
            if rc:
                send(frame(CLOSE, STDOUT) + frame(CLOSE, STDERR) + frame(EXIT, 0, 0, struct.pack("<II", SPAWN_ERRNO, rc)))
                self._end(c)
                return
        cwd = st["cwd"] or None
        pty_mode = bool(st["flags"] & START_PTY)
        master = None
        try:
            if pty_mode:
                import pty as _pty
                master, slave = _pty.openpty()
                proc = subprocess.Popen(st["argv"], env=st["env"], cwd=cwd, stdin=slave, stdout=slave, stderr=slave,
                                        start_new_session=True)
                os.close(slave)
            else:
                proc = subprocess.Popen(st["argv"], env=st["env"], cwd=cwd, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        except OSError as e:
            send(frame(CLOSE, STDOUT) + frame(CLOSE, STDERR) +
                 frame(EXIT, 0, 0, struct.pack("<II", SPAWN_ERRNO, e.errno or 2)))
            self._end(c)
            return
        credit = {STDOUT: XE_WINDOW, STDERR: XE_WINDOW}
        cond = threading.Condition()
        window_in = [XE_WINDOW]
        gone = threading.Event()
        timed_out = threading.Event()

        def pump(stream, fd):
            while True:
                try:
                    chunk = os.read(fd, XE_DATA_MAX)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                view = chunk
                while view:
                    with cond:
                        while credit[stream] <= 0 and not gone.is_set():
                            cond.wait(0.2)
                        if gone.is_set():
                            return
                        n = min(len(view), credit[stream])
                        credit[stream] -= n
                    send(frame(DATA, stream, 0, view[:n]))
                    view = view[n:]
            if not gone.is_set():
                send(frame(CLOSE, stream))

        if pty_mode:
            outs = [threading.Thread(target=pump, args=(STDOUT, master), daemon=True)]
            send(frame(CLOSE, STDERR))
        else:
            outs = [threading.Thread(target=pump, args=(STDOUT, proc.stdout.fileno()), daemon=True),
                    threading.Thread(target=pump, args=(STDERR, proc.stderr.fileno()), daemon=True)]
        for t in outs:
            t.start()

        def watchdog():
            if st["timeout_ms"] and proc.poll() is None:
                try:
                    proc.wait(timeout=st["timeout_ms"] / 1000.0)
                except subprocess.TimeoutExpired:
                    timed_out.set()
                    with contextlib.suppress(Exception):
                        os.killpg(proc.pid, signal.SIGKILL)

        threading.Thread(target=watchdog, daemon=True).start()

        stdin_eof = [False]

        def reader_loop():
            try:
                reader_frames()
            except OSError:   # the client went away while a frame was sent back: its command goes with it
                gone.set()
                with contextlib.suppress(Exception):
                    os.killpg(proc.pid, signal.SIGKILL)
                with cond:
                    cond.notify_all()
            finally:   # the one writer of the command's stdin closes it, however the session ended
                if not pty_mode and proc.stdin:
                    with contextlib.suppress(OSError):
                        proc.stdin.close()

        def reader_frames():
            stdin_w = master if pty_mode else (proc.stdin.fileno() if proc.stdin else None)
            pending = list(early)
            while True:
                if pending:
                    data, frames0, pending = None, pending, []
                else:
                    frames0 = None
                    try:
                        data = c.recv(1 << 16)
                    except OSError:
                        data = b""
                if frames0 is None and not data:
                    gone.set()   # the client is gone: its command goes with it
                    with contextlib.suppress(Exception):
                        os.killpg(proc.pid, signal.SIGKILL)
                    with cond:
                        cond.notify_all()
                    return
                try:
                    frames = frames0 if frames0 is not None else reader.feed(data)
                except ProtocolError as e:
                    self._err(str(e))
                    gone.set()
                    with contextlib.suppress(Exception):
                        os.killpg(proc.pid, signal.SIGKILL)
                    return
                for ftype, arg, sid, p in frames:
                    if sid or ftype in (HELLO, START, EXIT):
                        self._err(f"bad frame after START type={ftype}")
                        gone.set()
                        with contextlib.suppress(Exception):
                            os.killpg(proc.pid, signal.SIGKILL)
                        return
                    if ftype == DATA:
                        if arg != STDIN or len(p) > XE_DATA_MAX or len(p) > window_in[0] or stdin_eof[0]:
                            self._err("DATA beyond the window" if not stdin_eof[0] else "DATA after CLOSE(stdin)")
                            gone.set()
                            with contextlib.suppress(Exception):
                                os.killpg(proc.pid, signal.SIGKILL)
                            return
                        window_in[0] -= len(p)
                        if stdin_w is not None:
                            with contextlib.suppress(OSError):
                                os.write(stdin_w, p)
                        window_in[0] += len(p)
                        send(frame(CREDIT, STDIN, 0, struct.pack("<I", len(p))))
                    elif ftype == CREDIT:
                        n = struct.unpack("<I", p)[0]
                        with cond:
                            if arg == STDIN or credit[arg] + n > XE_WINDOW:
                                self._err("CREDIT beyond the window")
                                gone.set()
                                return
                            credit[arg] += n
                            cond.notify_all()
                    elif ftype == CLOSE:
                        if arg == STDIN:
                            stdin_eof[0] = True
                        if arg == STDIN and not pty_mode and proc.stdin:
                            with contextlib.suppress(OSError):
                                proc.stdin.close()
                            stdin_w = None
                    elif ftype == SIGNAL:
                        n = struct.unpack("<I", p)[0]
                        if not 0 < n < 32:   # xe_signal_ok: the broker drops the connection
                            self._err(f"SIGNAL {n}")
                            gone.set()
                            with contextlib.suppress(Exception):
                                os.killpg(proc.pid, signal.SIGKILL)
                            return
                        with contextlib.suppress(Exception):
                            os.killpg(proc.pid, n)
                    elif ftype == WINCH and pty_mode:
                        import fcntl
                        import termios
                        with contextlib.suppress(OSError):
                            fcntl.ioctl(master, termios.TIOCSWINSZ, p[:8])

        threading.Thread(target=reader_loop, daemon=True).start()
        rc = proc.wait()
        for t in outs:
            t.join(timeout=5)
        if not pty_mode and not any(t.is_alive() for t in outs):
            for f in (proc.stdout, proc.stderr):
                with contextlib.suppress(OSError):
                    f.close()
        if master is not None:
            with contextlib.suppress(OSError):
                os.close(master)
        if gone.is_set():
            return
        if timed_out.is_set():
            kind, value = TIMED_OUT, 0
        elif rc < 0:
            kind, value = SIGNALED, -rc
        else:
            kind, value = EXITED, rc
        send(frame(EXIT, 0, 0, struct.pack("<II", kind, value)))
        self._end(c)


# --------------------------------------------------------------------------- transports

def guest_env(user="xnu", extra=None, home=None):
    env = {"PATH": GUEST_PATH, "HOME": home or f"/Users/{user}", "USER": user, "LOGNAME": user,
           "SHELL": "/bin/bash", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    if extra:
        env.update(extra)
    return env


class Transport:
    name = "none"

    def ready(self, timeout):
        raise NotImplementedError

    def run(self, script, env=None, stdin_data=None, stdin_path=None, timeout=0, on_out=None, workspace=False,
            args=(), cwd="", cancel=None):
        """Runs `bash -c script` (args after it as $1...). Returns (rc, reason): reason None, 'timeout', 'lost',
        'spawn'."""
        raise NotImplementedError

    def describe(self):
        return {"transport": self.name}


class BrokerTransport(Transport):
    name = "broker"

    def __init__(self, sock_path, user="xnu", base_env=None, shell="/bin/bash", home=None):
        self.sock_path = sock_path
        self.user = user
        self.home = home
        self.base_env = base_env
        self.shell = shell

    def ready(self, timeout):
        return broker_ready(self.sock_path, timeout)

    def run(self, script, env=None, stdin_data=None, stdin_path=None, timeout=0, on_out=None, workspace=False,
            args=(), cwd="", cancel=None):
        e = dict(self.base_env) if self.base_env is not None else guest_env(self.user, home=self.home)
        if env:
            e.update(check_env(env))
        argv = [self.shell, "-c", script, "bash", *(str(x) for x in args)]
        fin = open(stdin_path, "rb") if stdin_path else None
        try:
            r = BrokerClient(self.sock_path).run(argv, e, cwd=cwd, stdin=fin if fin else stdin_data, on_out=on_out,
                                                 timeout_ms=int(timeout * 1000) if timeout else 0,
                                                 workspace=workspace, cancel=cancel)
        finally:
            if fin:
                fin.close()
        return r.rc, r.reason

    def describe(self):
        return {"transport": self.name, "broker_sock": self.sock_path}


SSH_OPTS = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
            "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=8"]


def run_streaming(argv, stdin_data=None, stdin_path=None, env=None, cwd=None, timeout=0, on_out=None, cancel=None):
    """A local process, its stdout and stderr to on_out(stream, bytes). Returns (rc, reason)."""
    fin = open(stdin_path, "rb") if stdin_path else None
    stdin = fin if fin else (subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL)
    try:
        p = subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=cwd,
                             start_new_session=True)
    except OSError:
        if fin:
            fin.close()
        return 127, "spawn"

    def pump(stream, f):
        for chunk in iter(lambda: f.read1(1 << 15) if hasattr(f, "read1") else f.read(1 << 15), b""):
            if on_out:
                on_out(stream, chunk)

    ts = [threading.Thread(target=pump, args=(STDOUT, p.stdout), daemon=True),
          threading.Thread(target=pump, args=(STDERR, p.stderr), daemon=True)]
    for t in ts:
        t.start()
    reason = None
    try:
        if stdin_data is not None:
            with contextlib.suppress(BrokenPipeError, OSError):
                p.stdin.write(stdin_data)
                p.stdin.close()
        t0 = time.monotonic()
        while True:
            try:
                rc = p.wait(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                if (timeout and time.monotonic() - t0 > timeout) or (cancel is not None and cancel.is_set()):
                    reason = "timeout"
                    kill_group(p)
                    rc = 124
                    break
    except BaseException:
        kill_group(p)
        raise
    finally:
        for t in ts:
            t.join(timeout=5)
        if fin:
            fin.close()
        for f in (p.stdin, p.stdout, p.stderr):
            if f is not None and not (f in (p.stdout, p.stderr) and any(t.is_alive() for t in ts)):
                with contextlib.suppress(OSError):
                    f.close()
    return rc, reason


def kill_group(p):
    for sig, wait in ((signal.SIGTERM, 3), (signal.SIGKILL, 3)):
        if p.poll() is not None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(p.pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            p.wait(timeout=wait)


CONTROL_PATH_MAX = 90   # sun_path is 108 bytes; ssh adds ".XXXXXXXXXXXXXXXX" while it makes the socket


def control_path(control_dir, tag):
    """A ControlPath for one guest boot (tag: slot and boot number, so a stopped guest's master is never reused), in
    a directory of this user's alone; None when the path would be too long for a socket."""
    if not control_dir:
        return None
    os.makedirs(control_dir, mode=0o700, exist_ok=True)
    st = os.lstat(control_dir)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise PermissionError(f"{control_dir}: not a private directory of this user (0700)")
    p = os.path.join(control_dir, tag)
    return p if len(p) <= CONTROL_PATH_MAX else None


class SshTransport(Transport):
    """ssh per command; with control_path, one multiplexed connection per guest (ControlMaster): a command after the
    first pays a channel open on that connection, not a TCP + key exchange + authentication handshake."""
    name = "ssh"

    def __init__(self, ip, user="xnu", key="~/.ssh/hosted", host_env=None, ssh_bin="ssh", control_path=None,
                 control_persist=600):
        self.ip = ip
        self.user = user
        self.key = os.path.expanduser(key)
        self.host_env = host_env
        self.ssh_bin = ssh_bin
        self.control_path = control_path
        self.control_persist = control_persist

    def mux_opts(self, master="auto"):
        if not self.control_path:
            return []
        return ["-o", f"ControlMaster={master}", "-o", f"ControlPath={self.control_path}",
                "-o", f"ControlPersist={int(self.control_persist)}"]

    def argv(self, remote, connect_timeout=10, tty=False, master="auto"):
        return [self.ssh_bin, "-i", self.key, *SSH_OPTS, *self.mux_opts(master), "-o",
                f"ConnectTimeout={connect_timeout}", *(["-tt"] if tty else []), f"{self.user}@{self.ip}", remote]

    def close(self):
        """Ends the multiplexing master (the guest is going away: a master left behind would hold its dead connection
        until ServerAlive gives up, and a command through it would wait for that)."""
        if not self.control_path:
            return
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run([self.ssh_bin, *self.mux_opts(), "-O", "exit", f"{self.user}@{self.ip}"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                           env=self.host_env)

    def ready(self, timeout):
        try:
            r = subprocess.run(self.argv("true", max(1, int(min(timeout, 3)))), stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout + 5,
                               env=self.host_env)
            return r.returncode == 0
        except (subprocess.TimeoutExpired, OSError):
            return False

    def run(self, script, env=None, stdin_data=None, stdin_path=None, timeout=0, on_out=None, workspace=False,
            args=(), cwd="", cancel=None):
        ex = "".join(f"export {k}={shlex.quote(str(v))}; " for k, v in check_env(env or {}).items())
        if workspace:
            ex = "sudo -n /usr/local/libexec/xnu-mount-workspace || exit 127; " + ex
        if cwd:
            ex += f"cd {shlex.quote(cwd)} || exit 127; "
        remote = "/bin/bash -c " + shlex.quote(ex + script) + " bash " + " ".join(shlex.quote(str(a)) for a in args)
        # the master is made only by ready(), whose ssh has /dev/null for stdio: a master forked off a command's ssh
        # would keep that command's output pipes open after it ended. No master to be had: one connection for this.
        master = "auto"
        if self.control_path and not os.path.exists(self.control_path) and not self.ready(10):
            master = "no"
        rc, why = run_streaming(self.argv(remote, master=master), stdin_data=stdin_data, stdin_path=stdin_path,
                                env=self.host_env, timeout=timeout, on_out=on_out, cancel=cancel)
        if rc == 255 and why is None:
            why = "lost"
        return rc, why

    def describe(self):
        return {"transport": self.name, "ip": self.ip, "user": self.user, "ssh_key": self.key,
                "ssh_argv": self.argv("", tty=True)[:-1]}


class LocalTransport(Transport):
    """dry runs: the 'guest' is a directory on this host; commands run with bash -c there."""
    name = "ssh"   # it stands in for SSH in dry runs

    def __init__(self, root, host_env=None, ok=True):
        self.root = root
        self.host_env = host_env
        self.ok = ok

    def ready(self, timeout):
        return self.ok and os.path.isdir(self.root)

    def run(self, script, env=None, stdin_data=None, stdin_path=None, timeout=0, on_out=None, workspace=False,
            args=(), cwd="", cancel=None):
        e = dict(self.host_env if self.host_env is not None else os.environ)
        e.update({"HOME": self.root})
        if env:
            e.update({k: str(v) for k, v in check_env(env).items()})
        return run_streaming(["bash", "-c", script, "bash", *(str(x) for x in args)], stdin_data=stdin_data, stdin_path=stdin_path,
                             env=e, cwd=cwd or self.root, timeout=timeout, on_out=on_out, cancel=cancel)

    def describe(self):
        return {"transport": "local", "root": self.root}


# --------------------------------------------------------------------------- an interactive terminal over the broker

def interactive(sock_path, argv, env, cwd=""):
    """A PTY session: this terminal raw, its size sent at start and on SIGWINCH, its keys as stdin."""
    import fcntl
    import termios
    import tty

    def size():
        with contextlib.suppress(OSError):
            rows, cols, xp, yp = struct.unpack("HHHH", fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, b"\0" * 8))
            return rows, cols, xp, yp
        return 24, 80, 0, 0

    winch = []
    old = signal.signal(signal.SIGWINCH, lambda *_: winch.append(size()))
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd) if os.isatty(fd) else None
    try:
        if saved:
            tty.setraw(fd)

        def out(_stream, b):
            os.write(sys.stdout.fileno(), b)

        r = BrokerClient(sock_path).run(argv, env, cwd=cwd, stdin_fd=fd, on_out=out, pty=True, winsize=size(),
                                        winch_box=winch)
    finally:
        if saved:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        signal.signal(signal.SIGWINCH, old)
    return r.rc


def main(argv=None):
    p = argparse.ArgumentParser(prog="xnu_exec_client.py", description="Run one command through xnu-broker.")
    p.add_argument("--socket", default=DEFAULT_SOCKET)
    p.add_argument("--wait-ready", type=float, default=None, metavar="SECONDS",
                   help="only check that the agent is there (exit 0) within SECONDS")
    p.add_argument("--timeout", type=float, default=0, help="seconds, 0 = none")
    p.add_argument("--cwd", default="")
    p.add_argument("-e", "--env", action="append", default=[], help="NAME=value (on top of a guest default env)")
    p.add_argument("--user", default="xnu")
    p.add_argument("--workspace", action="store_true", help="mount the workspace first")
    p.add_argument("--pty", action="store_true", help="a terminal (interactive)")
    p.add_argument("argv", nargs="*")
    a = p.parse_args(argv)
    if a.wait_ready is not None:
        return 0 if broker_ready(a.socket, a.wait_ready) else 1
    if not a.argv:
        p.error("ARGV required")
    env = guest_env(a.user)
    for kv in a.env:
        k, _, v = kv.partition("=")
        env[k] = v
    if a.pty:
        return interactive(a.socket, a.argv, env, a.cwd)

    def out(stream, b):
        (sys.stdout if stream == STDOUT else sys.stderr).buffer.write(b)
        (sys.stdout if stream == STDOUT else sys.stderr).buffer.flush()

    # stdin by its descriptor: the client reads what select says is there, so a slow pipe holds up neither the
    # command's output nor a signal (a buffered read(n) waits for n bytes or the end)
    stdin_fd = None if sys.stdin is None or sys.stdin.isatty() else sys.stdin.fileno()
    sigs, cancel = [], threading.Event()
    got = []

    def on_signal(signum, _frame):
        # SIGHUP, SIGINT, SIGTERM have the same numbers in the hosted system: passed on to the command's group; the
        # third one ends the session (the broker then kills the group)
        got.append(signum)
        sigs.append(signum)
        if len(got) >= 3:
            cancel.set()

    old = {s: signal.signal(s, on_signal) for s in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)}
    try:
        r = BrokerClient(a.socket).run(a.argv, env, cwd=a.cwd, stdin_fd=stdin_fd, on_out=out,
                                       timeout_ms=int(a.timeout * 1000), workspace=a.workspace, signal_box=sigs,
                                       cancel=cancel)
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    if cancel.is_set() and got:
        return 128 + got[-1]
    return r.rc


if __name__ == "__main__":
    sys.exit(main())
