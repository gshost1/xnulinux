#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Linux stand-in for the same-moment guest helper: detached daemon, pipe conversation, timers and files."""

import ctypes
import hashlib
import json
import mmap
import os
import random
import select
import signal
import socket
import struct
import sys
import threading
import time

PR_SET_PDEATHSIG = 1
COUNTERS = struct.Struct("<QQQQ")
COUNTER = struct.Struct("<Q")
TAIL = struct.Struct("<QQQ")
RECORD = struct.Struct("<QQ")


def emit(reply, rc=None):
    sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    if rc is None:
        rc = 0 if reply.get("ok") else 1
    return rc


def parse(argv):
    if len(argv) < 3 or argv[1] != "--dir":
        raise ValueError("expected: command --dir DIR [options]")
    opts = {}
    i = 3
    while i < len(argv):
        if not argv[i].startswith("--") or i + 1 >= len(argv):
            raise ValueError("bad option list")
        opts[argv[i][2:]] = argv[i + 1]
        i += 2
    return argv[0], argv[2], opts


def btime():
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("btime "):
                return int(line.split()[1])
    raise ValueError("/proc/stat has no btime")


def proc_start_us(pid):
    with open(f"/proc/{pid}/stat") as f:
        text = f.read()
    rest = text[text.rindex(")") + 2:]
    start_ticks = int(rest.split()[19])
    ticks_per_s = os.sysconf("SC_CLK_TCK")
    return btime() * 1_000_000 + start_ticks * 1_000_000 // ticks_per_s


def boot_id():
    override = os.environ.get("SAMEMOMENT_BOOT_ID_FILE")
    path = override or "/proc/sys/kernel/random/boot_id"
    with open(path) as f:
        return f.read().strip()


def clocks():
    mono = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    cont_clock = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)
    return mono, time.clock_gettime_ns(cont_clock), time.clock_gettime_ns(time.CLOCK_REALTIME)


def request(d, cmd, opts, timeout=2):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(os.path.join(d, "sock"))
        s.sendall((json.dumps({"cmd": cmd, "opts": opts}, separators=(",", ":")) + "\n").encode())
        data = bytearray()
        while not data.endswith(b"\n"):
            part = s.recv(65536)
            if not part:
                raise OSError("daemon closed the socket")
            data.extend(part)
        return json.loads(data.decode())
    finally:
        s.close()


def derive(seed_hex, what, size):
    seed = bytes.fromhex(seed_hex)
    return hashlib.sha256(what + seed).digest()[:size]


def pdeathsig():
    ctypes.CDLL(None).prctl(PR_SET_PDEATHSIG, signal.SIGTERM, 0, 0, 0)
    if os.getppid() == 1:
        os._exit(0)


def send_record(pipe_fd, counters, seq, mono_ns):
    # Published before the record can be read, so a query never sees seq_last > seq_sent.
    COUNTER.pack_into(counters, 0, seq)
    blob = RECORD.pack(seq, mono_ns)
    off = 0
    while off < len(blob):
        off += os.write(pipe_fd, blob[off:])


def conversation(counters):
    last, gaps, repeats = TAIL.unpack_from(counters, 8)
    # seq_last before seq_sent: the writer publishes seq_sent first, so seq_sent >= seq_last.
    sent = COUNTER.unpack_from(counters, 0)[0]
    return sent, last, gaps, repeats


def writer(pipe_fd, counters, msg_us):
    pdeathsig()
    seq = 0
    period = msg_us * 1000
    deadline = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    while True:
        deadline += period
        now = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        send_record(pipe_fd, counters, seq, now)
        seq += 1
        remaining = (deadline - time.clock_gettime_ns(time.CLOCK_MONOTONIC)) / 1_000_000_000
        if remaining > 0:
            time.sleep(remaining)


def read_exact(fd, n):
    out = bytearray()
    while len(out) < n:
        part = os.read(fd, n - len(out))
        if not part:
            raise EOFError
        out.extend(part)
    return bytes(out)


def reader(pipe_fd, counters):
    pdeathsig()
    last = None
    while True:
        seq, mono = RECORD.unpack(read_exact(pipe_fd, 16))
        if last is not None:
            if seq > last + 1:
                gaps = COUNTER.unpack_from(counters, 16)[0] + 1
                COUNTER.pack_into(counters, 16, gaps)
            elif seq <= last:
                repeats = COUNTER.unpack_from(counters, 24)[0] + 1
                COUNTER.pack_into(counters, 24, repeats)
        if last is None or seq > last:
            COUNTER.pack_into(counters, 8, seq)
            last = seq


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def seed_content(seed_hex, name, size):
    seed = bytes.fromhex(seed_hex)
    out = bytearray()
    counter = 0
    while len(out) < size:
        out.extend(hashlib.sha256(seed + name.encode() + counter.to_bytes(8, "big")).digest())
        counter += 1
    return bytes(out[:size])


def write_seed_file(path, seed_hex, name, size, sync):
    with open(path, "wb") as f:
        f.write(seed_content(seed_hex, name, size))
        if sync:
            f.flush()
            os.fsync(f.fileno())


def files_write(root, which, seed):
    os.makedirs(root, exist_ok=True)
    if which == "pre":
        write_seed_file(os.path.join(root, "pre.bin"), seed, "pre.bin", 1 << 20, True)
        fsync_dir(root)
        return {"written": 1, "bytes": 1 << 20}
    if which == "dirty":
        write_seed_file(os.path.join(root, "dirty.bin"), seed, "dirty.bin", 64 << 10, False)
        return {"written": 1, "bytes": 64 << 10}
    if which == "post":
        write_seed_file(os.path.join(root, "post.bin"), seed, "post.bin", 64 << 10, True)
        fsync_dir(root)
        return {"written": 1, "bytes": 64 << 10}
    if which == "tree":
        tree = os.path.join(root, "tree")
        os.makedirs(tree, exist_ok=True)
        for i in range(200):
            name = f"f{i:03d}"
            write_seed_file(os.path.join(tree, name), seed, "tree/" + name, 1024, True)
        fsync_dir(tree)
        fsync_dir(root)
        return {"written": 200, "bytes": 200 * 1024}
    raise ValueError(f"unknown files-write kind {which}")


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            part = f.read(1 << 20)
            if not part:
                break
            h.update(part)
    return h.hexdigest()


def files_hash(root):
    files = {}
    for name in ("pre.bin", "dirty.bin", "post.bin"):
        path = os.path.join(root, name)
        if os.path.exists(path):
            files[name] = sha256_file(path)
    tree = os.path.join(root, "tree")
    lines = []
    count = 0
    if os.path.isdir(tree):
        for name in sorted(os.listdir(tree)):
            path = os.path.join(tree, name)
            if os.path.isfile(path):
                count += 1
                lines.append(name.encode() + b"\0" + sha256_file(path).encode() + b"\n")
    return {"files": files, "tree_count": count, "tree_sha256": hashlib.sha256(b"".join(lines)).hexdigest()}


def files_mutate(root):
    changed = []
    pre = os.path.join(root, "pre.bin")
    if os.path.exists(pre):
        with open(pre, "r+b") as f:
            f.write(b"\xff" * 4096)
            f.flush()
            os.fsync(f.fileno())
        changed.append("pre.bin")
    victim = os.path.join(root, "tree", "f007")
    if os.path.exists(victim):
        os.unlink(victim)
        fsync_dir(os.path.join(root, "tree"))
        changed.append("tree/f007")
    post = os.path.join(root, "post.bin")
    if not os.path.exists(post):
        write_seed_file(post, "00" * 32, "post.bin", 64 << 10, True)
        changed.append("post.bin")
    fsync_dir(root)
    return {"changed": changed}


def mlocked_secret_box():
    box = mmap.mmap(-1, 32)
    address = ctypes.addressof(ctypes.c_char.from_buffer(box))
    if ctypes.CDLL(None).mlock(ctypes.c_void_p(address), ctypes.c_size_t(32)) != 0:
        raise OSError("mlock of the secret failed")
    return box


class Daemon:
    def __init__(self, directory, seed, tick_ms, msg_us, arena_mib):
        self.directory = directory
        self.lock = threading.Lock()
        self.secret_box = mlocked_secret_box()
        if seed is None:
            self.set_secret(os.urandom(32))
            self.nonce = os.urandom(16)
        else:
            self.set_secret(derive(seed, b"same-moment secret", 32))
            self.nonce = derive(seed, b"same-moment nonce", 16)
        self.phase = "before"
        self.tick_ms = tick_ms
        self.tick_count = 0
        self.tick_max_gap_ns = 0
        self.timers = []
        self.next_timer_id = 1
        self.arena = bytearray(random.Random(0).randbytes(arena_mib << 20))
        self.arena_hash = hashlib.sha256(self.arena).hexdigest()
        self.counters = mmap.mmap(-1, 64)
        COUNTERS.pack_into(self.counters, 0, 0, 0, 0, 0)
        pipe_r, pipe_w = os.pipe()
        self.writer_pid = os.fork()
        if self.writer_pid == 0:
            os.close(pipe_r)
            writer(pipe_w, self.counters, msg_us)
            os._exit(0)
        os.close(pipe_w)
        self.reader_pid = os.fork()
        if self.reader_pid == 0:
            reader(pipe_r, self.counters)
            os._exit(0)
        os.close(pipe_r)
        self.last_tick_mono = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        self.tick_stop = False
        self.tick_thread = threading.Thread(target=self.tick_loop, daemon=True)
        self.tick_thread.start()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.path = os.path.join(directory, "sock")
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        self.sock.bind(self.path)
        self.sock.listen(16)

    def tick_loop(self):
        period = self.tick_ms * 1_000_000
        deadline = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        while not self.tick_stop:
            deadline += period
            remaining = (deadline - time.clock_gettime_ns(time.CLOCK_MONOTONIC)) / 1_000_000_000
            if remaining > 0:
                time.sleep(remaining)
            now = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
            with self.lock:
                gap = now - self.last_tick_mono
                self.last_tick_mono = now
                self.tick_count += 1
                self.tick_max_gap_ns = max(self.tick_max_gap_ns, gap)

    def timer_thread(self, timer):
        while True:
            remaining = (timer["due_mono_ns"] - time.clock_gettime_ns(time.CLOCK_MONOTONIC)) / 1_000_000_000
            if remaining <= 0:
                break
            time.sleep(remaining)
        now = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        with self.lock:
            timer["fired"] += 1
            timer["fired_mono_ns"] = now

    def set_secret(self, secret):
        self.secret_box.seek(0)
        self.secret_box.write(secret)

    def secret(self):
        return bytes(self.secret_box[:32])

    def start_reply(self):
        return {"pid": os.getpid(), "start_us": proc_start_us(os.getpid()),
                "writer_pid": self.writer_pid, "writer_start_us": proc_start_us(self.writer_pid),
                "reader_pid": self.reader_pid, "reader_start_us": proc_start_us(self.reader_pid),
                "secret_sha256": hashlib.sha256(self.secret()).hexdigest(), "nonce": self.nonce.hex()}

    def query(self):
        mono, cont, real = clocks()
        sent, last, gaps, repeats = conversation(self.counters)
        with self.lock:
            timers = [dict(t) for t in self.timers]
            answer = {"pid": os.getpid(), "start_us": proc_start_us(os.getpid()),
                      "writer_pid": self.writer_pid, "writer_start_us": proc_start_us(self.writer_pid),
                      "reader_pid": self.reader_pid, "reader_start_us": proc_start_us(self.reader_pid),
                      "phase": self.phase, "secret_sha256": hashlib.sha256(self.secret()).hexdigest(),
                      "nonce": self.nonce.hex(), "seq_sent": sent, "seq_last": last, "seq_gaps": gaps,
                      "seq_repeats": repeats, "tick_count": self.tick_count,
                      "tick_max_gap_ns": self.tick_max_gap_ns, "mono_ns": mono, "cont_ns": cont,
                      "real_ns": real, "boot_id": boot_id(), "boottime_us": btime() * 1_000_000,
                      "timers": timers, "arena_sha256": self.arena_hash}
        return answer

    def handle(self, cmd, opts):
        if cmd == "query":
            return self.query()
        if cmd == "reveal":
            return {"secret": self.secret().hex(), "pid": os.getpid(), "start_us": proc_start_us(os.getpid()),
                    "phase": self.phase}
        if cmd == "mutate":
            with self.lock:
                self.phase = "after"
                self.set_secret(os.urandom(32))
                return {"phase": self.phase, "secret_sha256": hashlib.sha256(self.secret()).hexdigest()}
        if cmd == "arm":
            now = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
            timer = {"id": self.next_timer_id, "armed_mono_ns": now,
                     "due_mono_ns": now + int(opts["ms"]) * 1_000_000, "fired": 0, "fired_mono_ns": 0}
            self.next_timer_id += 1
            with self.lock:
                self.timers.append(timer)
            threading.Thread(target=self.timer_thread, args=(timer,), daemon=True).start()
            return {"id": timer["id"], "armed_mono_ns": timer["armed_mono_ns"], "due_mono_ns": timer["due_mono_ns"]}
        if cmd == "mark":
            with self.lock:
                self.tick_max_gap_ns = 0
            return {"mono_ns": time.clock_gettime_ns(time.CLOCK_MONOTONIC)}
        if cmd == "poke":
            page = int(opts["page"])
            value = bytes.fromhex(opts["value"])
            start = page * 4096
            if start < 0 or start + len(value) > len(self.arena):
                raise ValueError("poke outside the arena")
            self.arena[start:start + len(value)] = value
            self.arena_hash = hashlib.sha256(self.arena).hexdigest()
            return {"arena_sha256": self.arena_hash}
        if cmd == "peek":
            page = int(opts["page"])
            length = int(opts["len"])
            start = page * 4096
            if start < 0 or start + length > len(self.arena):
                raise ValueError("peek outside the arena")
            return {"value": bytes(self.arena[start:start + length]).hex()}
        if cmd == "rand":
            return {"value": os.urandom(int(opts["bytes"])).hex()}
        raise ValueError(f"unknown command {cmd}")

    def cleanup(self):
        self.tick_stop = True
        for pid in (self.writer_pid, self.reader_pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for pid in (self.writer_pid, self.reader_pid):
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    def serve(self):
        while True:
            conn, _ = self.sock.accept()
            try:
                data = bytearray()
                while not data.endswith(b"\n") and len(data) < 1 << 20:
                    part = conn.recv(65536)
                    if not part:
                        break
                    data.extend(part)
                req = json.loads(data.decode())
                if req.get("cmd") == "stop":
                    self.cleanup()
                    conn.sendall((json.dumps({"ok": True}, separators=(",", ":")) + "\n").encode())
                    conn.close()
                    os._exit(0)
                try:
                    reply = {"ok": True, **self.handle(req.get("cmd"), req.get("opts", {}))}
                except Exception as e:
                    reply = {"ok": False, "error": str(e)}
                conn.sendall((json.dumps(reply, separators=(",", ":")) + "\n").encode())
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass


def redirect_fds(directory):
    devnull = os.open("/dev/null", os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)
    try:
        log = os.open(os.path.join(directory, "guestd.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.dup2(log, 2)
        os.close(log)
    except OSError:
        os.dup2(devnull, 2)
    os.close(devnull)


def start_daemon(directory, opts):
    os.makedirs(directory, exist_ok=True)
    try:
        reply = request(directory, "query", {}, timeout=0.2)
        if reply.get("ok"):
            return emit({"ok": False, "error": "daemon already running"}, 1)
    except (OSError, json.JSONDecodeError):
        pass
    ready_r, ready_w = os.pipe()
    first = os.fork()
    if first == 0:
        os.close(ready_r)
        try:
            os.setsid()
            second = os.fork()
            if second != 0:
                os._exit(0)
            redirect_fds(directory)
            daemon = Daemon(directory, opts.get("seed"), int(opts.get("tick-ms", 10)),
                            int(opts.get("msg-us", 1000)), int(opts.get("arena-mib", 16)))
            reply = {"ok": True, **daemon.start_reply()}
            os.write(ready_w, json.dumps(reply, separators=(",", ":")).encode())
            os.close(ready_w)
            daemon.serve()
        except BaseException as e:
            try:
                os.write(ready_w, json.dumps({"ok": False, "error": str(e)}).encode())
            except OSError:
                pass
            os._exit(1)
    os.close(ready_w)
    data = bytearray()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        ready, _, _ = select.select([ready_r], [], [], deadline - time.monotonic())
        if not ready:
            break
        part = os.read(ready_r, 65536)
        if not part:
            break
        data.extend(part)
        if data:
            break
    os.close(ready_r)
    if not data:
        return emit({"ok": False, "error": "daemon did not become ready"}, 1)
    reply = json.loads(data.decode())
    if not reply.get("ok"):
        return emit(reply, 1)
    try:
        request(directory, "query", {})
    except OSError:
        return emit({"ok": False, "error": "no daemon"}, 2)
    return emit(reply, 0)


def main(argv):
    try:
        cmd, directory, opts = parse(argv)
        if cmd == "start":
            return start_daemon(directory, opts)
        if cmd == "files-write":
            return emit({"ok": True, **files_write(opts["root"], opts["which"], opts["seed"])}, 0)
        if cmd == "files-mutate":
            return emit({"ok": True, **files_mutate(opts["root"])}, 0)
        if cmd == "files-hash":
            return emit({"ok": True, **files_hash(opts["root"])}, 0)
        try:
            reply = request(directory, cmd, opts)
        except (OSError, json.JSONDecodeError):
            return emit({"ok": False, "error": "no daemon"}, 2)
        return emit(reply, 0 if reply.get("ok") else 1)
    except Exception as e:
        return emit({"ok": False, "error": str(e)}, 1)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
