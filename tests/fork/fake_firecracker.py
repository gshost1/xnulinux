#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Firecracker stand-in for same-moment backend tests: API socket, snapshot state and vsock exec protocol."""

import sys

sys.dont_write_bytecode = True

import base64
import hashlib
import io
import json
import os
import platform
import shlex
import shutil
import socket
import tarfile
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "tools", "samemoment")))
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "scripts")))

import backends
import fake_guestd
import xnu_exec_client

SCRATCH_SIZE = 64 << 20
AGENT_PORT = 5000
BROKER_PORT = 5002
INNER_HELPER = "/private/var/tmp/samemoment/samemoment-guestd"


def fresh_inner():
    return {"up": False, "helper_sha256": None, "starts": 0}


def make_image(directory, **extra):
    os.makedirs(directory, exist_ok=True)
    rootfs = os.path.join(directory, "rootfs.ext4")
    scratch = os.path.join(directory, "scratch.ext4")
    with open(rootfs, "wb") as f:
        f.truncate(1 << 20)
    with open(scratch, "wb") as f:
        f.truncate(SCRATCH_SIZE)
    h = hashlib.sha256()
    zero = b"\0" * (1 << 20)
    for _ in range(SCRATCH_SIZE // len(zero)):
        h.update(zero)
    meta = {
        "arch": platform.machine(),
        "rootfs_sha256": hashlib.sha256(zero).hexdigest(),
        "scratch_sha256": h.hexdigest(),
        "agent_port": AGENT_PORT,
    }
    meta.update(extra)
    with open(os.path.join(directory, "image.json"), "w") as f:
        json.dump(meta, f, indent=2)
        f.write("\n")


def _jsonable(obj):
    if isinstance(obj, (bytes, bytearray)):
        return {"__bytes__": obj.hex()}
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_jsonable(v) for v in obj]
    return obj


def _unjsonable(obj):
    if isinstance(obj, dict):
        if set(obj) == {"__bytes__"}:
            return bytes.fromhex(obj["__bytes__"])
        return {k: _unjsonable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_unjsonable(v) for v in obj]
    return obj


def _readline(conn, limit=1 << 20):
    data = bytearray()
    while not data.endswith(b"\n"):
        part = conn.recv(65536)
        if not part:
            raise ConnectionError("eof")
        data.extend(part)
        if len(data) > limit:
            raise ValueError("line too long")
    return bytes(data)


class Machine:
    def __init__(self):
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.state = "Not started"
        self.drives = {}
        self.machine_config = {}
        self.cpu_config = None
        self.vsock = {}
        self.boot_source = {}
        self.guest = None
        self.inner = fresh_inner()
        self.model = backends.FakeBackend()
        self.clock_base_ns = 0
        self.resumed_host_ns = 0
        self.host_at_pause_ns = 0
        self.vsock_listener = None
        self.vsock_path = None
        self.mute = False
        self.archive_len = 0
        self.hop_local = False
        self.broker = None

    def broker_path(self):
        with self.lock:
            if self.broker is None:
                self.broker = xnu_exec_client.MockBroker(os.path.join(os.getcwd(), "broker.sock")).start()
            return self.broker.path

    def host_ns(self):
        return time.clock_gettime_ns(time.CLOCK_MONOTONIC)

    def current_mono_ns(self):
        if self.state == "Running":
            return self.clock_base_ns + (self.host_ns() - self.resumed_host_ns)
        return self.clock_base_ns

    def sync_clock(self):
        if self.guest is None:
            return
        before = self.guest["mono_ns"]
        now = self.current_mono_ns()
        delta = now - before
        if delta > 0:
            self.model._advance(self.guest, delta)
            daemon = self.guest.get("daemon")
            if daemon:
                for timer in daemon["timers"]:
                    if timer["fired"] == 1 and before < timer["due_mono_ns"] <= now:
                        timer["fired_mono_ns"] = timer["due_mono_ns"]

    def scratch_path(self):
        path = self.drives.get("scratch", {}).get("path_on_host", "scratch.ext4")
        return path if os.path.isabs(path) else os.path.join(os.getcwd(), path)

    def scratch_tree(self):
        return os.path.join(os.getcwd(), "fake-scratch")

    def extract_scratch(self):
        tree = self.scratch_tree()
        if os.path.exists(tree):
            shutil.rmtree(tree)
        os.makedirs(tree)
        self.archive_len = 0
        with open(self.scratch_path(), "rb") as f:
            first = f.read(512)
            if not first or not any(first):
                return
            f.seek(0)
            with tarfile.open(fileobj=f, mode="r:") as tar:
                tar.extractall(tree)

    def write_scratch(self):
        tree = self.scratch_tree()
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:") as tar:
            for root, dirs, files in os.walk(tree):
                for name in dirs + files:
                    path = os.path.join(root, name)
                    arcname = os.path.relpath(path, tree)
                    tar.add(path, arcname=arcname, recursive=False)
        blob = data.getvalue()
        if len(blob) > SCRATCH_SIZE:
            raise ValueError("fake-scratch does not fit the scratch drive")
        with open(self.scratch_path(), "r+b") as f:
            f.seek(0)
            f.write(blob)
            if self.archive_len > len(blob):
                rest = self.archive_len - len(blob)
                zeros = b"\0" * min(rest, 1 << 20)
                while rest:
                    part = zeros[:min(rest, len(zeros))]
                    f.write(part)
                    rest -= len(part)
            f.flush()
            os.fsync(f.fileno())
        self.archive_len = len(blob)

    def new_guest(self):
        self.guest = self.model._new_state()
        self.guest["mono_ns"] = self.host_ns()
        self.guest["cont_ns"] = self.guest["mono_ns"]
        self.guest["real_ns"] = time.time_ns()
        self.guest["boot_id"] = str(uuid.uuid4())
        self.guest["boottime_us"] = time.time_ns() // 1000
        self.guest["arena_pages"] = {}
        self.clock_base_ns = self.guest["mono_ns"]
        self.resumed_host_ns = self.host_ns()
        self.extract_scratch()

    def record_config(self):
        with open(os.path.join(os.getcwd(), "fake-config.json"), "w") as f:
            json.dump({"boot_source": self.boot_source, "drives": self.drives, "inner_guest": self.inner}, f)

    def start(self):
        with self.cond:
            if self.state != "Not started":
                raise ValueError("instance already started")
            self.new_guest()
            self.inner = fresh_inner()
            self.listen_vsock(self.vsock.get("uds_path", "v.sock"))
            self.state = "Running"
            self.record_config()
            self.cond.notify_all()

    def listen_vsock(self, path):
        if not os.path.isabs(path):
            path = os.path.join(os.getcwd(), path)
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        listener.listen(16)
        self.vsock_listener = listener
        self.vsock_path = path
        threading.Thread(target=self.vsock_accept, args=(listener,), daemon=True).start()

    def pause(self):
        with self.cond:
            if self.state != "Running":
                raise ValueError("vm is not running")
            self.sync_clock()
            self.clock_base_ns = self.guest["mono_ns"]
            self.host_at_pause_ns = self.host_ns()
            self.state = "Paused"
            self.cond.notify_all()

    def resume(self):
        with self.cond:
            if self.state != "Paused":
                raise ValueError("vm is not paused")
            self.clock_base_ns = self.guest["mono_ns"]
            self.resumed_host_ns = self.host_ns()
            self.state = "Running"
            self.cond.notify_all()

    def snapshot_create(self, body):
        with self.cond:
            if self.state != "Paused":
                raise ValueError("snapshot requires a paused vm")
            mem = {
                "guest": _jsonable(self.guest),
                "inner": dict(self.inner),
                "host_at_pause_ns": self.host_at_pause_ns,
            }
            with open(body["mem_file_path"], "w") as f:
                json.dump(mem, f, separators=(",", ":"))
            snap = {
                "drives": self.drives,
                "machine_config": self.machine_config,
                "cpu_config": self.cpu_config,
                "vsock": self.vsock,
                "boot_source": self.boot_source,
            }
            with open(body["snapshot_path"], "w") as f:
                json.dump(snap, f, separators=(",", ":"))

    def apply_clock_defect(self, host_at_pause):
        if os.environ.get("FAKE_FIRECRACKER_DEFECT") != "clock_ran_on":
            return
        jump = self.host_ns() - host_at_pause
        if jump <= 0:
            return
        for key in ("mono_ns", "cont_ns", "real_ns"):
            self.guest[key] += jump
        daemon = self.guest.get("daemon")
        if daemon:
            daemon["tick_max_gap_ns"] = max(daemon["tick_max_gap_ns"], jump)
            for timer in daemon["timers"]:
                if timer["fired"] == 0 and timer["due_mono_ns"] <= self.guest["mono_ns"]:
                    timer["fired"] = 1
                    timer["fired_mono_ns"] = self.guest["mono_ns"]

    def snapshot_load(self, body):
        with self.cond:
            if self.state != "Not started":
                raise ValueError("snapshot load requires a fresh vm")
            with open(body["mem_backend"]["backend_path"]) as f:
                mem = json.load(f)
            with open(body["snapshot_path"]) as f:
                snap = json.load(f)
            self.guest = _unjsonable(mem["guest"])
            self.inner = mem.get("inner", fresh_inner())
            if os.environ.get("FAKE_FIRECRACKER_DEFECT") == "guest_down_after_load":
                self.inner["up"] = False
            if os.environ.get("FAKE_FIRECRACKER_DEFECT") == "hop_local_after_load":
                self.hop_local = True
            self.drives = snap["drives"]
            self.machine_config = snap["machine_config"]
            self.cpu_config = snap.get("cpu_config")
            self.vsock = snap["vsock"]
            self.boot_source = snap["boot_source"]
            self.extract_scratch()
            self.apply_clock_defect(mem["host_at_pause_ns"])
            self.clock_base_ns = self.guest["mono_ns"]
            self.host_at_pause_ns = mem["host_at_pause_ns"]
            self.listen_vsock(body["vsock_override"]["uds_path"])
            self.mute = os.environ.get("FAKE_FIRECRACKER_DEFECT") == "mute_after_load"
            if body.get("resume_vm"):
                self.resumed_host_ns = self.host_ns()
                self.state = "Running"
            else:
                self.state = "Paused"
            self.record_config()
            self.cond.notify_all()

    def map_root(self, root):
        if root.startswith("/scratch/"):
            return os.path.join(self.scratch_tree(), root[len("/scratch/"):])
        prefix = "/private/var/tmp/samemoment/"
        if root.startswith(prefix):
            return os.path.join(self.scratch_tree(), "inner", root[len(prefix):])
        raise ValueError("files root is not under a known root")

    def files_command(self, cmd, opts):
        root = self.map_root(opts["root"])
        if cmd == "files-write":
            reply = fake_guestd.files_write(root, opts["which"], opts["seed"])
            self.write_scratch()
            return reply
        if cmd == "files-mutate":
            reply = fake_guestd.files_mutate(root)
            self.write_scratch()
            return reply
        return fake_guestd.files_hash(root)

    def arena_command(self, cmd, opts):
        pages = self.guest["arena_pages"]
        start = int(opts["page"]) * 4096
        if start < 0 or start >= 16 << 20:
            raise ValueError(f"{cmd} outside the arena")
        if cmd == "poke":
            value = bytes.fromhex(opts["value"])
            if start + len(value) > 16 << 20:
                raise ValueError("poke outside the arena")
            done = 0
            while done < len(value):
                at = start + done
                page, off = divmod(at, 4096)
                part = value[done:done + 4096 - off]
                stored = pages.get(str(page))
                if stored is None:
                    stored = bytearray(4096)
                elif isinstance(stored, bytes):
                    stored = bytearray(stored)
                pages[str(page)] = stored
                stored[off:off + len(part)] = part
                done += len(part)
            daemon = self.guest["daemon"]
            daemon["arena_sha256"] = hashlib.sha256((daemon["arena_sha256"] + opts.get("value", "")).encode()).hexdigest()
            return {"arena_sha256": daemon["arena_sha256"]}
        length = int(opts["len"])
        if start + length > 16 << 20:
            raise ValueError("peek outside the arena")
        out = bytearray()
        while len(out) < length:
            at = start + len(out)
            page, off = divmod(at, 4096)
            stored = pages.get(str(page), bytes(4096))
            take = min(length - len(out), 4096 - off)
            out.extend(stored[off:off + take])
        return {"value": bytes(out).hex()}

    def reply_command(self, rc, out=b"", err=b"", timed_out=False):
        return {"rc": rc, "stdout_b64": base64.b64encode(out).decode(),
                "stderr_b64": base64.b64encode(err).decode(), "timed_out": timed_out}

    def guest_start_command(self):
        if os.environ.get("FAKE_FIRECRACKER_DEFECT") == "guest_start_lies":
            return self.reply_command(0)
        if os.environ.get("FAKE_FIRECRACKER_DEFECT") == "guest_start_fails":
            return self.reply_command(1, err=b"guest-start: the guest did not come up\n")
        with self.cond:
            self.inner["up"] = True
            self.inner["starts"] += 1
            self.record_config()
            self.cond.notify_all()
        return self.reply_command(0)

    def guest_stop_command(self):
        with self.cond:
            self.inner["up"] = False
            self.record_config()
            self.cond.notify_all()
        return self.reply_command(0)

    def guest_exec_command(self, argv, stdin):
        if len(argv) != 2:
            return self.reply_command(127, err=b"not found")
        if self.hop_local:
            try:
                words = shlex.split(argv[1])
            except ValueError:
                words = []
            if words == ["/usr/bin/true"]:
                return self.reply_command(0)
            if words and words[0] == "/bin/test":
                return self.reply_command(1)
            return self.reply_command(127, err=b"not found")
        with self.cond:
            up = self.inner["up"]
        if not up:
            return self.reply_command(255, err=b"ssh: connect to host guest port 22: Connection refused\n")
        try:
            words = shlex.split(argv[1])
        except ValueError:
            return self.reply_command(127, err=b"not found")
        env = {}
        if words and words[0] == "/usr/bin/env":
            words = words[1:]
            while words and "=" in words[0] and words[0].split("=", 1)[0]:
                name, value = words[0].split("=", 1)
                env[name] = value
                words = words[1:]
        if not words:
            return self.reply_command(127, err=b"not found")
        if words == ["/usr/bin/true"]:
            return self.reply_command(0)
        if words == ["/bin/test", "-x", INNER_HELPER]:
            with self.cond:
                installed = self.inner["helper_sha256"] is not None
            return self.reply_command(0 if installed else 1)
        if words[0] == "/bin/test":
            return self.reply_command(1)
        if words[:2] == ["/bin/sh", "-c"] and len(words) == 3:
            try:
                script = shlex.split(words[2])
            except ValueError:
                script = []
            source_name = INNER_HELPER + ".c"
            output_at = script.index("-o") + 1 if "-o" in script else len(script)
            redirected = any(part == ">" and i + 1 < len(script) and script[i + 1] == source_name
                             for i, part in enumerate(script))
            if "clang" in script:
                if (output_at < len(script) and script[output_at] == INNER_HELPER and redirected
                        and script[-1:] == [source_name]):
                    with self.cond:
                        self.inner["helper_sha256"] = hashlib.sha256(stdin).hexdigest()
                        self.record_config()
                        self.cond.notify_all()
                    return self.reply_command(0)
                err = b"clang: the helper is not compiled to " + INNER_HELPER.encode() + b"\n"
                return self.reply_command(1, err=err)
            return self.reply_command(127, err=b"not found")
        if words[0] == INNER_HELPER:
            with self.cond:
                installed = self.inner["helper_sha256"] is not None
            if not installed:
                return self.reply_command(127, err=b"not found")
            if os.environ.get("FAKE_FIRECRACKER_DEFECT") == "guest_exec_times_out":
                return self.reply_command(124, timed_out=True)
            return self.guestd_command(words, env)
        return self.reply_command(127, err=b"not found")

    def exec_command(self, request):
        argv = request.get("argv")
        if not isinstance(argv, list) or not argv:
            return {"error": "argv must be a non-empty list"}
        stdin = base64.b64decode(request.get("stdin_b64", ""))
        if argv[0] == "/sbin/samemoment-guestd":
            return self.guestd_command(argv, request.get("env") or {})
        if argv[0] == "/fake/guest-start":
            return self.guest_start_command()
        if argv[0] == "/fake/guest-stop":
            return self.guest_stop_command()
        if argv[0] == "/fake/guest-exec":
            return self.guest_exec_command(argv, stdin)
        return self.reply_command(127, err=b"not found")

    def guestd_command(self, argv, env):
        token = env.get("SAMEMOMENT_TOKEN")
        with self.cond:
            self.sync_clock()
            if token is not None:
                self.guest["samemoment_token"] = token
                with open(os.path.join(os.getcwd(), "token"), "w") as f:
                    f.write(token)
            try:
                cmd = argv[1] if len(argv) > 1 else ""
                opts = self.model._opts(argv)
                if cmd in ("files-write", "files-mutate", "files-hash"):
                    reply = {"ok": True, **self.files_command(cmd, opts)}
                    rc = 0
                    out = (json.dumps(reply, separators=(",", ":")) + "\n").encode()
                elif cmd in ("poke", "peek") and self.guest.get("daemon") is not None:
                    reply = {"ok": True, **self.arena_command(cmd, opts)}
                    rc = 0
                    out = (json.dumps(reply, separators=(",", ":")) + "\n").encode()
                elif cmd == "rand" and self.guest.get("daemon") is not None:
                    reply = {"ok": True, "value": os.urandom(int(opts["bytes"])).hex()}
                    rc = 0
                    out = (json.dumps(reply, separators=(",", ":")) + "\n").encode()
                else:
                    rc, out = self.model._command(self.guest, argv)
                    if cmd == "start" and rc == 0 and "seed" in opts:
                        daemon = self.guest["daemon"]
                        daemon["secret"] = fake_guestd.derive(opts["seed"], b"same-moment secret", 32)
                        nonce = fake_guestd.derive(opts["seed"], b"same-moment nonce", 16)
                        daemon["nonce"] = nonce.hex()
                        reply = json.loads(out)
                        reply["secret_sha256"] = hashlib.sha256(daemon["secret"]).hexdigest()
                        reply["nonce"] = daemon["nonce"]
                        out = (json.dumps(reply, separators=(",", ":")) + "\n").encode()
            except Exception as e:
                rc = 1
                out = (json.dumps({"ok": False, "error": str(e)}, separators=(",", ":")) + "\n").encode()
        return {"rc": rc, "stdout_b64": base64.b64encode(out).decode(), "stderr_b64": "", "timed_out": False}

    def answer_vsock(self, conn):
        try:
            line = _readline(conn, 4096)
            try:
                port = int(line.split()[1])
            except (IndexError, ValueError):
                return
            if port not in (AGENT_PORT, BROKER_PORT):
                return
            with self.cond:
                while self.state == "Paused":
                    self.cond.wait()
                if self.state != "Running" or self.mute:
                    while self.mute:
                        self.cond.wait()
                    if self.state != "Running":
                        return
            if port == BROKER_PORT:
                broker = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    broker.connect(self.broker_path())
                    conn.sendall(b"OK 1073741824\n")

                    def splice(src, dst):
                        try:
                            while True:
                                part = src.recv(65536)
                                if not part:
                                    break
                                dst.sendall(part)
                            dst.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass

                    thread = threading.Thread(target=splice, args=(conn, broker), daemon=True)
                    thread.start()
                    splice(broker, conn)
                    thread.join()
                finally:
                    try:
                        broker.close()
                    except OSError:
                        pass
                return
            conn.sendall(b"OK 1073741824\n")
            line = _readline(conn)
            try:
                request = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                reply = {"error": f"invalid JSON: {e}"}
            else:
                if request.get("ping") is True:
                    with self.cond:
                        self.sync_clock()
                        reply = {"ok": True, "pid": 1, "boot_id": self.guest["boot_id"],
                                 "mono_ns": self.guest["mono_ns"]}
                elif isinstance(request, dict) and "argv" in request:
                    reply = self.exec_command(request)
                else:
                    reply = {"error": "malformed request"}
            conn.sendall((json.dumps(reply, separators=(",", ":")) + "\n").encode())
        except (OSError, ValueError, ConnectionError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def vsock_accept(self, listener):
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=self.answer_vsock, args=(conn,), daemon=True).start()

    def api_handle(self, method, path, body):
        try:
            obj = json.loads(body) if body else {}
            if method == "GET" and path == "/":
                with self.lock:
                    return 200, {"state": self.state, "app_name": "Firecracker", "app_version": "fake"}
            if method == "PUT" and path == "/boot-source":
                self.boot_source = obj
                return 204, None
            if method == "PUT" and path.startswith("/drives/"):
                self.drives[path.rsplit("/", 1)[1]] = obj
                return 204, None
            if method == "PUT" and path == "/machine-config":
                self.machine_config = obj
                return 204, None
            if method == "PUT" and path == "/cpu-config":
                self.cpu_config = obj
                return 204, None
            if method == "PUT" and path == "/vsock":
                self.vsock = obj
                return 204, None
            if method == "PUT" and path == "/actions" and obj.get("action_type") == "InstanceStart":
                self.start()
                return 204, None
            if method == "PATCH" and path == "/vm":
                if obj.get("state") == "Paused":
                    self.pause()
                elif obj.get("state") == "Resumed":
                    self.resume()
                else:
                    raise ValueError("unknown vm state")
                return 204, None
            if method == "PUT" and path == "/snapshot/create":
                self.snapshot_create(obj)
                return 204, None
            if method == "PUT" and path == "/snapshot/load":
                self.snapshot_load(obj)
                return 204, None
            return 400, {"fault_message": f"unknown endpoint {method} {path}"}
        except (ValueError, OSError, KeyError, json.JSONDecodeError) as e:
            return 400, {"fault_message": str(e)}


def serve_api(machine, listener):
    while True:
        conn, _ = listener.accept()
        threading.Thread(target=api_connection, args=(machine, conn), daemon=True).start()


def api_connection(machine, conn):
    try:
        data = bytearray()
        while b"\r\n\r\n" not in data:
            part = conn.recv(65536)
            if not part:
                return
            data.extend(part)
        head, rest = bytes(data).split(b"\r\n\r\n", 1)
        lines = head.split(b"\r\n")
        method, path, _ = lines[0].decode().split(" ", 2)
        length = 0
        for line in lines[1:]:
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        while len(rest) < length:
            part = conn.recv(length - len(rest))
            if not part:
                return
            rest += part
        status, obj = machine.api_handle(method, path, rest[:length])
        body = b"" if obj is None else json.dumps(obj, separators=(",", ":")).encode()
        reason = {200: "OK", 204: "No Content", 400: "Bad Request"}[status]
        response = f"HTTP/1.1 {status} {reason}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
        conn.sendall(response)
    except (OSError, ValueError):
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def run_firecracker(argv):
    parser = __import__("argparse").ArgumentParser()
    parser.add_argument("--api-sock", required=True)
    parser.add_argument("--level")
    args, _ = parser.parse_known_args(argv)
    try:
        os.unlink(args.api_sock)
    except FileNotFoundError:
        pass
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(args.api_sock)
    listener.listen(16)
    serve_api(Machine(), listener)


def main(argv):
    if len(argv) >= 2 and argv[0] == "--make-image":
        make_image(argv[1])
        return 0
    run_firecracker(argv)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
