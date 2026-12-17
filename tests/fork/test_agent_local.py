#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Local tests for sm-agent, the guest exec agent."""

import base64
import hashlib
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest


REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
AGENT_SRC = os.path.join(REPO, "tools", "samemoment", "guest", "sm-agent.c")
GUESTD_SRC = os.path.join(REPO, "tools", "samemoment", "guest", "samemoment-guestd.c")


def static_libc_available(cc):
    td = tempfile.TemporaryDirectory()
    try:
        src = os.path.join(td.name, "static-test.c")
        binary = os.path.join(td.name, "static-test")
        with open(src, "w") as f:
            f.write("int main(void) { return 0; }\n")
        cp = subprocess.run(
            [cc, "-static", "-o", binary, src], capture_output=True, timeout=10)
        return cp.returncode == 0
    finally:
        td.cleanup()


def proc_parts(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            data = f.read()
    except (FileNotFoundError, ProcessLookupError):
        return None
    rest = data[data.rindex(")") + 1:].split()
    return {"state": rest[0], "ppid": int(rest[1])}


class AgentLocal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="smt")
        cls.agent = os.path.join(cls.tmp.name, "sm-agent")
        cls.guestd = os.path.join(cls.tmp.name, "samemoment-guestd")
        cc = shutil.which("cc")
        if not cc:
            raise unittest.SkipTest("cc not installed")
        cls.cc = cc
        for binary, src in ((cls.agent, AGENT_SRC), (cls.guestd, GUESTD_SRC)):
            build = subprocess.run(
                [cc, "-O2", "-Wall", "-Wextra", "-Werror", "-o", binary, src],
                capture_output=True, text=True)
            if build.returncode != 0:
                raise AssertionError(build.stdout + build.stderr)
        cls.sockdir = tempfile.TemporaryDirectory(prefix="sm", dir="/tmp")
        cls.sockpath = os.path.join(cls.sockdir.name, "a")
        env = os.environ.copy()
        env["SM_AGENT_HOST_SENTINEL"] = "must-not-leak"
        cls.proc = subprocess.Popen(
            [cls.agent, "--unix", cls.sockpath], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if cls.proc.poll() is not None:
                raise AssertionError(f"agent exited with {cls.proc.returncode}")
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(0.2)
                    s.connect(cls.sockpath)
                break
            except OSError:
                pass
        else:
            raise AssertionError("timeout waiting for agent socket")

    @classmethod
    def tearDownClass(cls):
        if cls.proc.poll() is None:
            cls.proc.kill()
        cls.proc.wait(timeout=5)
        cls.sockdir.cleanup()
        cls.tmp.cleanup()

    def wait_for(self, fn, what, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = fn()
            if value:
                return value
        self.fail(f"timeout {timeout}s waiting for {what}")

    def raw(self, data, eof=True):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(self.sockpath)
            sock.sendall(data)
            if eof:
                sock.shutdown(socket.SHUT_WR)
            out = b""
            while True:
                chunk = sock.recv(262144)
                if not chunk:
                    break
                out += chunk
        return out

    def raw_line(self, data, eof=False):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(self.sockpath)
            sock.sendall(data)
            if eof:
                sock.shutdown(socket.SHUT_WR)
            out = b""
            while not out.endswith(b"\n"):
                chunk = sock.recv(262144)
                if not chunk:
                    break
                out += chunk
        return out

    def request(self, obj):
        if isinstance(obj, bytes):
            line = obj
        else:
            line = json.dumps(obj, separators=(",", ":")).encode()
        out = self.raw(line + b"\n")
        self.assertTrue(out.endswith(b"\n"), f"answer does not end in a newline: {out[-200:]!r}")
        self.assertEqual(out.count(b"\n"), 1, f"answer is not exactly one line: {out[-200:]!r}")
        return json.loads(out)

    def execsh(self, command, **kw):
        req = {"argv": ["/bin/sh", "-c", command]}
        req.update(kw)
        ans = self.request(req)
        self.assertNotIn("error", ans)
        return ans

    def decoded(self, ans, key):
        return base64.b64decode(ans[key], validate=True)

    def gone(self, pid):
        parts = proc_parts(pid)
        return parts is None or parts["state"] == "Z"

    def test_static_build(self):
        binary = os.path.join(self.tmp.name, "sm-agent-static")
        if not static_libc_available(self.cc):
            self.skipTest("static libc missing")
        build = subprocess.run(
            [self.cc, "-O2", "-static", "-Wall", "-Wextra", "-Werror", "-o", binary, AGENT_SRC],
            capture_output=True, text=True)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)

    def test_ping(self):
        ans = self.request({"ping": True})
        self.assertEqual(set(ans), {"ok", "pid", "boot_id", "mono_ns"})
        self.assertIs(ans["ok"], True)
        self.assertEqual(ans["pid"], self.proc.pid)
        with open("/proc/sys/kernel/random/boot_id") as f:
            self.assertEqual(ans["boot_id"], f.read().strip())
        self.assertIsInstance(ans["mono_ns"], int)
        self.assertGreater(ans["mono_ns"], 0)

    def test_exec_output_stdin_and_environment(self):
        ans = self.execsh("printf out; printf err >&2; exit 3")
        self.assertEqual(ans["rc"], 3)
        self.assertEqual(self.decoded(ans, "stdout_b64"), b"out")
        self.assertEqual(self.decoded(ans, "stderr_b64"), b"err")
        self.assertIs(ans["timed_out"], False)
        self.assertNotIn("truncated", ans)

        binary = bytes(range(256)) * 17
        ans = self.request({
            "argv": ["/bin/cat"],
            "stdin_b64": base64.b64encode(binary).decode(),
            "timeout_ms": 10000,
        })
        self.assertEqual(ans["rc"], 0)
        self.assertEqual(self.decoded(ans, "stdout_b64"), binary)

        ans = self.request({
            "argv": ["/usr/bin/env"],
            "env": {"SM_REQUEST_KEY": "present"},
        })
        lines = dict(
            line.split("=", 1) for line in
            self.decoded(ans, "stdout_b64").decode().splitlines() if "=" in line)
        self.assertEqual(lines["PATH"], "/sbin:/bin:/usr/sbin:/usr/bin")
        self.assertEqual(lines["HOME"], "/")
        self.assertEqual(lines["SM_REQUEST_KEY"], "present")
        self.assertNotIn("SM_AGENT_HOST_SENTINEL", lines)

    def test_signal_death(self):
        ans = self.execsh("kill -TERM $$")
        self.assertEqual(ans["rc"], 143)
        self.assertIs(ans["timed_out"], False)

    def test_timeout_kills_process_group(self):
        with tempfile.TemporaryDirectory(prefix="sm", dir="/tmp") as td:
            pidfile = os.path.join(td, "pid")
            ans = self.execsh(
                f"sleep 100 & echo $! > {pidfile}; sleep 100", timeout_ms=300)
            self.assertEqual(ans["rc"], 124)
            self.assertIs(ans["timed_out"], True)
            with open(pidfile) as f:
                pid = int(f.read())
            self.wait_for(lambda: self.gone(pid), f"background pid {pid} gone", 3)

    def test_detached_daemon_does_not_delay_answer(self):
        with tempfile.TemporaryDirectory(prefix="sm", dir="/tmp") as td:
            pidfile = os.path.join(td, "pid")
            command = (
                f"(setsid /bin/sh -c 'echo $$ > {pidfile}; exec sleep 60' "
                "</dev/null >/dev/null 2>&1 &) ; exit 0")
            start = time.monotonic()
            ans = self.execsh(command, timeout_ms=20000)
            elapsed = time.monotonic() - start
            self.assertEqual(ans["rc"], 0)
            self.assertIs(ans["timed_out"], False)
            self.assertLess(elapsed, 5)
            pid = None
            try:
                def pid_line():     # the shell creates the file before echo writes into it: wait for the whole line
                    try:
                        with open(pidfile) as f:
                            text = f.read()
                    except FileNotFoundError:
                        return None
                    return text if text.endswith("\n") else None
                pid = int(self.wait_for(pid_line, "daemon pid line", 3))
                self.assertFalse(self.gone(pid))
            finally:
                if pid is not None:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_background_writer_holding_stdout_does_not_delay_answer(self):
        with tempfile.TemporaryDirectory(prefix="sm", dir="/tmp") as td:
            pidfile = os.path.join(td, "pid")
            start = time.monotonic()
            ans = self.execsh(f"sleep 30 & echo $! > {pidfile}; echo hi", timeout_ms=10000)
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 5)
            self.assertEqual(ans["rc"], 0)
            self.assertIs(ans["timed_out"], False)
            self.assertEqual(self.decoded(ans, "stdout_b64"), b"hi\n")
            with open(pidfile) as f:
                pid = int(f.read())
            try:
                self.assertFalse(self.gone(pid))
            finally:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_eight_requests_run_concurrently(self):
        with tempfile.TemporaryDirectory(prefix="sm", dir="/tmp") as td:
            command = (
                f"touch {td}/$$; "
                f"while [ $(ls {td} | wc -l) -lt 8 ]; do sleep 0.01; done")
            answers = [None] * 8

            def run(i):
                answers[i] = self.execsh(command, timeout_ms=10000)

            threads = [threading.Thread(target=run, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(15)
            self.assertTrue(all(not t.is_alive() for t in threads))
            self.assertEqual(len([a for a in answers if a is not None]), 8)
            for ans in answers:
                self.assertEqual(ans["rc"], 0, ans)
                self.assertIs(ans["timed_out"], False, ans)

    def test_malformed_requests_get_error_and_agent_survives(self):
        bad = [
            b"not json",
            b"[]",
            b'{"ping": true} garbage',
            b'{"bogus": true}',
            b'{"ping": true, "ping": true}',
            b'{"ping": false}',
            b'{"ping": true, "argv": ["/bin/cat"]}',
            b'{"argv": []}',
            b'{"argv": ["/bin/sh", 3]}',
            b'{"argv": ["bin/cat"]}',
            b'{"argv": ["/bin/cat", "\\u0000"]}',
            b'{"argv": ["/bin/cat", "\\ud800"]}',
            b'{"argv": ["/bin/cat"], "stdin_b64": "not base64!"}',
            b'{"argv": ["/bin/cat"], "timeout_ms": -1}',
            b'{"argv": ["/bin/cat"], "timeout_ms": 1.5}',
            b'{"argv": ["/bin/cat"], "timeout_ms": 86400001}',
            b'{"argv": ["/bin/cat"], "env": {"K": 3}}',
            b'{"argv": ["/bin/cat"], "env": {"A=B": "x"}}',
        ]
        for line in bad:
            with self.subTest(line=line[:100]):
                ans = self.request(line)
                self.assertEqual(set(ans), {"error"}, ans)
        out = self.raw(b'{"ping": true')
        self.assertTrue(out.endswith(b"\n"))
        ans = json.loads(out)
        self.assertEqual(set(ans), {"error"})
        ans = self.request({"ping": True})
        self.assertIs(ans["ok"], True)

    def test_invalid_utf8_and_unknown_key_errors_are_valid_utf8(self):
        bad = [
            b'{"argv": ["/bin/cat", "' + b"\xff" + b'"]}',
            b'{"argv": ["/bin/cat", "' + b"\xc0\xaf" + b'"]}',
            '{"bad-é": true}'.encode(),
        ]
        for line in bad:
            with self.subTest(line=line):
                out = self.raw(line + b"\n")
                text = out.decode("utf-8")
                ans = json.loads(text)
                self.assertEqual(set(ans), {"error"}, ans)

    def test_bytes_after_newline_get_error(self):
        out = self.raw(b'{"ping": true}\n{"ping": true}', eof=True)
        ans = json.loads(out.decode("utf-8"))
        self.assertEqual(set(ans), {"error"})
        self.assertEqual(ans["error"], "bytes after the newline")

    def test_nonexistent_exec_path(self):
        ans = self.request({"argv": ["/nonexistent"]})
        self.assertEqual(ans["rc"], 127)
        self.assertIn(b"sm-agent: exec /nonexistent", self.decoded(ans, "stderr_b64"))

    def test_oversized_request_gets_error_and_agent_survives(self):
        out = self.raw(b"x" * (1048576 + 100))
        self.assertTrue(out.endswith(b"\n"))
        ans = json.loads(out)
        self.assertEqual(set(ans), {"error"})
        self.assertIn("1 MiB", ans["error"])
        ans = self.request({"ping": True})
        self.assertIs(ans["ok"], True)

    def test_oversized_request_answers_before_client_eof(self):
        start = time.monotonic()
        out = self.raw_line(b"x" * (1048576 + 100), eof=False)
        elapsed = time.monotonic() - start
        ans = json.loads(out.decode("utf-8"))
        self.assertEqual(set(ans), {"error"})
        self.assertIn("1 MiB", ans["error"])
        self.assertLess(elapsed, 5)

    def test_output_over_four_mib_is_cut(self):
        ans = self.request({"argv": ["/usr/bin/head", "-c", "5000000", "/dev/zero"], "timeout_ms": 10000})
        self.assertEqual(ans["rc"], 0)
        self.assertEqual(len(self.decoded(ans, "stdout_b64")), 4194304)
        self.assertIs(ans["truncated"], True)

    def test_samemoment_guestd_through_agent(self):
        state = tempfile.mkdtemp(prefix="sm", dir="/tmp")
        daemon_pid = None
        try:
            start = time.monotonic()
            ans = self.request({
                "argv": [self.guestd, "start", "--dir", state, "--arena-mib", "1"],
                "timeout_ms": 10000,
            })
            self.assertLess(time.monotonic() - start, 5)
            self.assertEqual(ans["rc"], 0, ans)
            start_out = json.loads(self.decoded(ans, "stdout_b64"))
            self.assertTrue(start_out["ok"], start_out)
            daemon_pid = start_out["pid"]
            self.assertFalse(self.gone(daemon_pid))

            ans = self.request({"argv": [self.guestd, "query", "--dir", state], "timeout_ms": 10000})
            self.assertEqual(ans["rc"], 0, ans)
            query = json.loads(self.decoded(ans, "stdout_b64"))
            self.assertTrue(query["ok"], query)
            self.assertEqual(query["pid"], daemon_pid)

            ans = self.request({"argv": [self.guestd, "stop", "--dir", state], "timeout_ms": 10000})
            self.assertEqual(ans["rc"], 0, ans)
            stop = json.loads(self.decoded(ans, "stdout_b64"))
            self.assertTrue(stop["ok"], stop)
            self.wait_for(lambda: self.gone(daemon_pid), "samemoment daemon gone", 5)
        finally:
            if daemon_pid is not None and not self.gone(daemon_pid):
                try:
                    os.kill(daemon_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            shutil.rmtree(state, ignore_errors=True)


def vsock_loopback_missing():
    if not hasattr(socket, "AF_VSOCK"):
        return "socket.AF_VSOCK missing"
    try:
        srv = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    except OSError as e:
        return f"socket(AF_VSOCK): {e}"
    with srv:
        try:
            srv.bind((socket.VMADDR_CID_ANY, socket.VMADDR_PORT_ANY))
            srv.listen(1)
            with socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM) as cli:
                cli.settimeout(5)
                cli.connect((socket.VMADDR_CID_LOCAL, srv.getsockname()[1]))
        except OSError as e:
            return f"vsock loopback to CID {socket.VMADDR_CID_LOCAL}: {e}"
    return None


def free_vsock_port():
    for port in range(49152, 65536):
        with socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM) as s:
            try:
                s.bind((socket.VMADDR_CID_ANY, port))
            except OSError:
                continue
            return port
    raise AssertionError("no free vsock port in 49152..65535")


class AgentRelay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc = shutil.which("cc")
        if not cc:
            raise unittest.SkipTest("cc not installed")
        cls.tmp = tempfile.TemporaryDirectory(prefix="smr", dir="/tmp")
        cls.agent = os.path.join(cls.tmp.name, "sm-agent")
        build = subprocess.run(
            [cc, "-O2", "-Wall", "-Wextra", "-Werror", "-o", cls.agent, AGENT_SRC],
            capture_output=True, text=True)
        if build.returncode != 0:
            raise AssertionError(build.stdout + build.stderr)
        cls.echo_path = os.path.join(cls.tmp.name, "e")
        cls.relay_path = os.path.join(cls.tmp.name, "r")
        cls.missing_path = os.path.join(cls.tmp.name, "m")
        cls.echo_stop = threading.Event()
        cls.echo_threads = []
        cls.echo_listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        cls.echo_listener.bind(cls.echo_path)
        cls.echo_listener.listen(16)
        cls.echo_listener.settimeout(0.1)

        def echo_conn(conn):
            try:
                while True:
                    part = conn.recv(65536)
                    if not part:
                        break
                    conn.sendall(part)
                conn.sendall(b"END\n")
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        def accept_echo():
            while not cls.echo_stop.is_set():
                try:
                    conn, _ = cls.echo_listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                thread = threading.Thread(target=echo_conn, args=(conn,), daemon=True)
                cls.echo_threads.append(thread)
                thread.start()

        cls.echo_thread = threading.Thread(target=accept_echo, daemon=True)
        cls.echo_thread.start()
        cls.proc = subprocess.Popen(
            [cls.agent, "--relay-unix", cls.relay_path, cls.echo_path], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.missing = subprocess.Popen(
            [cls.agent, "--relay-unix", cls.missing_path, os.path.join(cls.tmp.name, "missing")],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for proc, path in ((cls.proc, cls.relay_path), (cls.missing, cls.missing_path)):
            end = time.monotonic() + 5
            while time.monotonic() < end:
                if proc.poll() is not None:
                    raise AssertionError(f"agent exited with {proc.returncode}")
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                        sock.settimeout(0.2)
                        sock.connect(path)
                    break
                except OSError:
                    pass
            else:
                raise AssertionError("timeout waiting for relay socket")

    @classmethod
    def tearDownClass(cls):
        for proc in (cls.proc, cls.missing):
            if proc.poll() is None:
                proc.kill()
        for proc in (cls.proc, cls.missing):
            proc.wait(timeout=5)
        cls.echo_stop.set()
        cls.echo_listener.close()
        cls.echo_thread.join(timeout=5)
        for thread in cls.echo_threads:
            thread.join(timeout=5)
        cls.tmp.cleanup()

    def wait_for(self, fn, what, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = fn()
            if value:
                return value
        self.fail(f"timeout {timeout}s waiting for {what}")

    def relay_children(self):
        parents = {self.proc.pid, self.missing.pid}
        children = []
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            parts = proc_parts(int(name))
            if parts and parts["ppid"] in parents:
                children.append(int(name))
        return children

    def assert_no_children(self):
        self.wait_for(lambda: not self.relay_children(), "relay children gone")

    def roundtrip(self, data):
        errors = []
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(self.relay_path)

            def send():
                try:
                    sock.sendall(data)
                    sock.shutdown(socket.SHUT_WR)
                except OSError as e:
                    errors.append(e)

            sender = threading.Thread(target=send)
            sender.start()
            out = b""
            while True:
                part = sock.recv(262144)
                if not part:
                    break
                out += part
            sender.join(10)
        if sender.is_alive():
            raise AssertionError("relay sender did not finish")
        if errors:
            raise errors[0]
        return out

    def test_listen_socket_mode_is_owner_only(self):
        self.assertEqual(stat.S_IMODE(os.stat(self.relay_path).st_mode), 0o600)

    def test_large_stream_and_half_close_are_intact(self):
        data = os.urandom(8 << 20)
        out = self.roundtrip(data)
        self.assertEqual(len(out), len(data) + 4)
        self.assertEqual(hashlib.sha256(out[:-4]).digest(), hashlib.sha256(data).digest())
        self.assertEqual(out[-4:], b"END\n")
        self.assert_no_children()

    def test_small_half_close(self):
        self.assertEqual(self.roundtrip(b"abc"), b"abcEND\n")
        self.assert_no_children()

    def test_four_connections_at_once(self):
        values = [os.urandom(1 << 20) for _ in range(4)]
        answers = [None] * 4
        errors = []

        def run(i):
            try:
                answers[i] = self.roundtrip(values[i])
            except OSError as e:
                errors.append(e)

        threads = [threading.Thread(target=run, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        for i, data in enumerate(values):
            self.assertEqual(answers[i], data + b"END\n")
        self.assert_no_children()

    def test_missing_target_closes_without_reading(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(self.missing_path)
            try:
                self.assertEqual(sock.recv(1), b"")
            except ConnectionResetError:
                pass
        self.assert_no_children()


class AgentArgs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc = shutil.which("cc")
        if not cc:
            raise unittest.SkipTest("cc not installed")
        cls.tmp = tempfile.TemporaryDirectory(prefix="smt")
        cls.agent = os.path.join(cls.tmp.name, "sm-agent")
        build = subprocess.run(
            [cc, "-O2", "-Wall", "-Wextra", "-Werror", "-o", cls.agent, AGENT_SRC],
            capture_output=True, text=True)
        if build.returncode != 0:
            raise AssertionError(build.stdout + build.stderr)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_bad_vsock_port_is_usage_error(self):
        for args in (["--vsock", "0"], ["--vsock", "65536"], ["--vsock", "12x"], ["--vsock", ""],
                     ["--vsock"], ["--vsock", "-1"], ["--vsock", "+1"], ["--vsock", " 1"]):
            with self.subTest(args=args):
                cp = subprocess.run(
                    [self.agent] + args, stdin=subprocess.DEVNULL, capture_output=True,
                    text=True, timeout=10)
                self.assertEqual(cp.returncode, 2, cp.stderr)
                self.assertIn("usage: sm-agent", cp.stderr)
                self.assertIn("--unix PATH", cp.stderr)
                self.assertIn("--vsock PORT", cp.stderr)

    def test_bad_relay_arguments_are_usage_error(self):
        for args in (["--relay"], ["--relay", "5002"], ["--relay", "0", "/x"], ["--relay", "12x", "/x"],
                     ["--relay-unix", "/x"], ["--relay-unix"]):
            with self.subTest(args=args):
                cp = subprocess.run(
                    [self.agent] + args, stdin=subprocess.DEVNULL, capture_output=True,
                    text=True, timeout=10)
                self.assertEqual(cp.returncode, 2, cp.stderr)
                self.assertIn("usage: sm-agent", cp.stderr)
                self.assertIn("--relay VPORT PATH", cp.stderr)
                self.assertIn("--relay-unix LISTEN_PATH PATH", cp.stderr)


class AgentVsock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The agent runs what it is sent and vsock does not say who connects: on a shared host every local process,
        # sandboxed ones included, could reach it while the test runs. So this class runs only where that is acceptable.
        if os.environ.get("SM_TEST_VSOCK") != "1":
            raise unittest.SkipTest("set SM_TEST_VSOCK=1 to start an agent on a host vsock port")
        cc = shutil.which("cc")
        if not cc:
            raise unittest.SkipTest("cc not installed")
        missing = vsock_loopback_missing()
        if missing:
            raise unittest.SkipTest(missing)
        cls.tmp = tempfile.TemporaryDirectory(prefix="smt")
        cls.agent = os.path.join(cls.tmp.name, "sm-agent")
        build = subprocess.run(
            [cc, "-O2", "-Wall", "-Wextra", "-Werror", "-o", cls.agent, AGENT_SRC],
            capture_output=True, text=True)
        if build.returncode != 0:
            cls.tmp.cleanup()
            raise AssertionError(build.stdout + build.stderr)
        cls.port = free_vsock_port()
        cls.proc = subprocess.Popen(
            [cls.agent, "--vsock", str(cls.port)], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if cls.proc.poll() is not None:
                err = cls.proc.stderr.read().decode(errors="replace")
                cls.tmp.cleanup()
                raise AssertionError(f"agent exited with {cls.proc.returncode}: {err}")
            try:
                with socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM) as s:
                    s.settimeout(0.2)
                    s.connect((socket.VMADDR_CID_LOCAL, cls.port))
                break
            except OSError:
                pass
        else:
            cls.proc.kill()
            cls.proc.wait(timeout=5)
            cls.tmp.cleanup()
            raise AssertionError("timeout waiting for agent vsock port")

    @classmethod
    def tearDownClass(cls):
        if cls.proc.poll() is None:
            cls.proc.kill()
        cls.proc.wait(timeout=5)
        cls.proc.stderr.close()
        cls.tmp.cleanup()

    def request(self, obj):
        with socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect((socket.VMADDR_CID_LOCAL, self.port))
            sock.sendall(json.dumps(obj, separators=(",", ":")).encode() + b"\n")
            sock.shutdown(socket.SHUT_WR)
            out = b""
            while True:
                chunk = sock.recv(262144)
                if not chunk:
                    break
                out += chunk
        self.assertTrue(out.endswith(b"\n"), f"answer does not end in a newline: {out[-200:]!r}")
        self.assertEqual(out.count(b"\n"), 1, f"answer is not exactly one line: {out[-200:]!r}")
        return json.loads(out)

    def test_ping_over_vsock(self):
        ans = self.request({"ping": True})
        self.assertIs(ans["ok"], True)
        self.assertEqual(ans["pid"], self.proc.pid)

    def test_exec_over_vsock(self):
        ans = self.request({
            "argv": ["/bin/sh", "-c", "cat; printf err >&2; exit 3"],
            "stdin_b64": base64.b64encode(b"in\x00put").decode(),
            "timeout_ms": 10000,
        })
        self.assertEqual(ans["rc"], 3, ans)
        self.assertIs(ans["timed_out"], False)
        self.assertEqual(base64.b64decode(ans["stdout_b64"], validate=True), b"in\x00put")
        self.assertEqual(base64.b64decode(ans["stderr_b64"], validate=True), b"err")


def tool_path(name):
    found = shutil.which(name)
    if found:
        return found
    for directory in ("/usr/sbin", "/sbin"):
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


class GuestImageBuild(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cc = shutil.which("cc")
        if not cls.cc:
            raise unittest.SkipTest("cc not installed")
        cls.mkfs = tool_path("mkfs.ext4")
        if not cls.mkfs:
            raise unittest.SkipTest("mkfs.ext4 missing")
        cls.debugfs = tool_path("debugfs")
        if not cls.debugfs:
            raise unittest.SkipTest("debugfs missing")
        if not static_libc_available(cls.cc):
            raise unittest.SkipTest("static libc missing")
        cls.script = os.path.join(REPO, "tools", "samemoment", "guest", "build-image.sh")

    def run_builder(self, out):
        return subprocess.run(
            ["bash", self.script, out], capture_output=True, text=True, timeout=60)

    def debugfs_ls(self, image, path):
        cp = subprocess.run(
            [self.debugfs, "-R", f"ls -l {path}", image],
            capture_output=True, text=True, timeout=10)
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        entries = []
        for line in cp.stdout.splitlines():
            parts = line.split()
            if len(parts) < 8 or not parts[0].isdigit():
                continue
            entries.append((parts[-1], parts[1], int(parts[5])))
        return entries, cp.stdout

    def sha256(self, path):
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()

    def test_script_syntax(self):
        cp = subprocess.run(["bash", "-n", self.script], capture_output=True, text=True)
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        shellcheck = shutil.which("shellcheck")
        if shellcheck:
            cp = subprocess.run([shellcheck, self.script], capture_output=True, text=True)
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)

    def test_build_image_contents(self):
        with tempfile.TemporaryDirectory(prefix="smimg", dir="/tmp") as out:
            cp = self.run_builder(out)
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            self.assertEqual(sorted(os.listdir(out)), ["image.json", "rootfs.ext4", "scratch.ext4"])

            rootfs = os.path.join(out, "rootfs.ext4")
            scratch = os.path.join(out, "scratch.ext4")
            image_json = os.path.join(out, "image.json")
            with open(image_json) as f:
                meta = json.load(f)
            self.assertEqual(set(meta), {"arch", "rootfs_sha256", "scratch_sha256", "agent_port"})
            self.assertEqual(meta["rootfs_sha256"], self.sha256(rootfs))
            self.assertEqual(meta["scratch_sha256"], self.sha256(scratch))
            self.assertEqual(meta["agent_port"], 5000)
            machine = subprocess.check_output([self.cc, "-dumpmachine"], text=True).split("-", 1)[0]
            self.assertEqual(meta["arch"], machine)

            sbin_entries, sbin_text = self.debugfs_ls(rootfs, "/sbin")
            sbin_names = {entry[0] for entry in sbin_entries}
            self.assertIn("init", sbin_names, sbin_text)
            self.assertIn("samemoment-guestd", sbin_names, sbin_text)
            root_entries, root_text = self.debugfs_ls(rootfs, "/")
            root = {name: (mode, size) for name, mode, size in root_entries}
            for name in ("proc", "sys", "dev", "run", "scratch", "tmp"):
                self.assertIn(name, root, root_text)
                self.assertTrue(root[name][0].startswith("40755"), (name, root[name], root_text))

            self.assertEqual(os.path.getsize(scratch), 64 * 1024 * 1024)
            stats = subprocess.run(
                [self.debugfs, "-R", "stats", scratch], capture_output=True, text=True, timeout=10)
            self.assertEqual(stats.returncode, 0, stats.stdout + stats.stderr)
            self.assertRegex(stats.stdout, r"Filesystem volume name:\s+scratch")

            lines = cp.stdout.splitlines()
            self.assertEqual(len(lines), 3, cp.stdout)
            self.assertEqual([line.split()[1] for line in lines],
                             ["rootfs.ext4", "scratch.ext4", "image.json"])
            for line in lines:
                digest, name = line.split()
                self.assertEqual(digest, self.sha256(os.path.join(out, name)))

            for binary in ("/sbin/init", "/sbin/samemoment-guestd"):
                stat = subprocess.run(
                    [self.debugfs, "-R", f"stat {binary}", rootfs],
                    capture_output=True, text=True, timeout=10)
                self.assertEqual(stat.returncode, 0, stat.stdout + stat.stderr)
                self.assertRegex(stat.stdout, r"Mode:\s+0755\s", stat.stdout)
                self.assertRegex(
                    stat.stdout,
                    r"User:\s+0\s+Group:\s+0\s",
                    stat.stdout)

    def test_second_run_has_same_file_list(self):
        with tempfile.TemporaryDirectory(prefix="smimg", dir="/tmp") as out1, \
                tempfile.TemporaryDirectory(prefix="smimg", dir="/tmp") as out2:
            for out in (out1, out2):
                cp = self.run_builder(out)
                self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            self.assertEqual(sorted(os.listdir(out1)), sorted(os.listdir(out2)))
            for name in ("rootfs.ext4", "scratch.ext4", "image.json"):
                self.assertEqual(
                    self.sha256(os.path.join(out1, name)),
                    self.sha256(os.path.join(out2, name)),
                    name)
            for path in ("/", "/sbin"):
                entries1, _ = self.debugfs_ls(os.path.join(out1, "rootfs.ext4"), path)
                entries2, _ = self.debugfs_ls(os.path.join(out2, "rootfs.ext4"), path)
                self.assertEqual(sorted(entries1), sorted(entries2))


if __name__ == "__main__":
    unittest.main()
