#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""tart stand-in for same-moment backend tests: VM state files, suspend/resume and guest exec."""

import sys

sys.dont_write_bytecode = True

import os
import socket

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.abspath(os.path.join(HERE, "..", "..", "tools", "samemoment")))

backends = None
fake_guestd = None
_jsonable = None
_unjsonable = None


def runtime_imports():
    global backends, fake_guestd, fcntl, json, signal, time, hashlib, uuid, _jsonable, _unjsonable
    if backends is None:
        import fcntl
        import json
        import signal
        import time
        import hashlib
        import uuid
        import backends as backends_mod
        import fake_firecracker
        import fake_guestd as fake_guestd_mod
        backends = backends_mod
        fake_guestd = fake_guestd_mod
        _jsonable = fake_firecracker._jsonable
        _unjsonable = fake_firecracker._unjsonable


def tart_home():
    home = os.environ.get("TART_HOME")
    if not home:
        print("TART_HOME is not set", file=sys.stderr)
        raise SystemExit(2)
    return home


def vms_dir(home=None):
    return os.path.join(home or tart_home(), "vms")


def vm_dir(name, home=None):
    return os.path.join(vms_dir(home), name)


def random_mac():
    return "02:" + ":".join(f"{b:02x}" for b in os.urandom(5))


def make_vm(home, name):
    import json
    path = vm_dir(name, home)
    os.makedirs(os.path.join(path, "disk"), exist_ok=True)
    with open(os.path.join(path, "config.json"), "w") as f:
        json.dump({"macAddress": random_mac()}, f)
    with open(os.path.join(path, "nvram.bin"), "wb") as f:
        f.write(b"nvram")
    with open(os.path.join(path, "disk.img"), "wb"):
        pass
    return path


def pid_alive(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_pid(path):
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


def running(name, home=None):
    path = vm_dir(name, home)
    pid = read_pid(os.path.join(path, "run.pid"))
    return pid if pid_alive(pid) else 0


def suspended(name, home=None):
    return os.path.exists(os.path.join(vm_dir(name, home), "state.vzvmsave"))


def state_of(name, home=None):
    if running(name, home):
        return "running"
    if suspended(name, home):
        return "suspended"
    return "stopped"


def config_path(path):
    return os.path.join(path, "config.json")


def read_config(path):
    import json
    with open(config_path(path)) as f:
        return json.load(f)


def write_config(path, config):
    import json
    with open(config_path(path), "w") as f:
        json.dump(config, f)


def mac_of(path):
    import json
    try:
        return read_config(path).get("macAddress", "")
    except (OSError, json.JSONDecodeError):
        return ""


def lock_file(path):
    os.makedirs(path, exist_ok=True)
    return open(os.path.join(path, "guest.lock"), "w")


def load_guest(path):
    with open(os.path.join(path, "guest.json")) as f:
        return _unjsonable(json.load(f))


def save_guest(path, guest):
    with open(os.path.join(path, "guest.json"), "w") as f:
        json.dump(_jsonable(guest), f, separators=(",", ":"))


def host_ns():
    return time.monotonic_ns()


def current_mono(guest):
    return guest["_clock_base_ns"] + (host_ns() - guest["_resumed_host_ns"])


def sync_guest(model, guest):
    before = guest["mono_ns"]
    now = current_mono(guest)
    delta = now - before
    if delta <= 0:
        return
    model._advance(guest, delta)
    daemon = guest.get("daemon")
    if daemon:
        for timer in daemon["timers"]:
            if timer["fired"] == 1 and before < timer["due_mono_ns"] <= now:
                timer["fired_mono_ns"] = timer["due_mono_ns"]


def new_guest():
    model = backends.FakeBackend()
    guest = model._new_state()
    now = host_ns()
    guest["mono_ns"] = now
    guest["cont_ns"] = now
    guest["real_ns"] = time.time_ns()
    guest["boot_id"] = str(uuid.uuid4())
    guest["boottime_us"] = time.time_ns() // 1000
    guest["arena_pages"] = {}
    guest["_clock_base_ns"] = now
    guest["_resumed_host_ns"] = now
    guest["_draws"] = 0
    guest["_muted"] = False
    return guest


def apply_clock_defect(guest, host_at_suspend):
    if os.environ.get("FAKE_TART_DEFECT") != "clock_ran_on":
        return
    jump = host_ns() - host_at_suspend
    if jump <= 0:
        return
    for key in ("mono_ns", "cont_ns", "real_ns"):
        guest[key] += jump
    daemon = guest.get("daemon")
    if daemon:
        daemon["tick_max_gap_ns"] = max(daemon["tick_max_gap_ns"], jump)
        for timer in daemon["timers"]:
            if timer["fired"] == 0 and timer["due_mono_ns"] <= guest["mono_ns"]:
                timer["fired"] = 1
                timer["fired_mono_ns"] = guest["mono_ns"]


def map_guest_path(path, guest_path):
    norm = os.path.normpath(guest_path)
    if not norm.startswith("/") or norm == "/.." or norm.startswith("/../"):
        raise ValueError(f"bad guest path {guest_path}")
    return os.path.join(path, "disk", norm.lstrip("/"))


def parse_mkdir(path, argv):
    paths = [x for x in argv[1:] if not x.startswith("-")]
    for guest_path in paths:
        os.makedirs(map_guest_path(path, guest_path), exist_ok=True)
    return 0, b""


def helper_exec(path, guest, argv):
    model = backends.FakeBackend()
    model._draws = int(guest.get("_draws", 0))
    sync_guest(model, guest)
    cmd = argv[1] if len(argv) > 1 else ""
    try:
        opts = model._opts(argv)
        if cmd in ("files-write", "files-mutate", "files-hash"):
            root = map_guest_path(path, opts["root"])
            if cmd == "files-write":
                reply = {"ok": True, **fake_guestd.files_write(root, opts["which"], opts["seed"])}
            elif cmd == "files-mutate":
                reply = {"ok": True, **fake_guestd.files_mutate(root)}
            else:
                reply = {"ok": True, **fake_guestd.files_hash(root)}
            rc = 0
            out = (json.dumps(reply, separators=(",", ":")) + "\n").encode()
        else:
            rc, out = model._command(guest, argv)
            if cmd == "start" and rc == 0 and "seed" in opts:
                daemon = guest["daemon"]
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
    guest["_draws"] = model._draws
    return rc, out


def exec_guest_local(path, argv):
    lock = lock_file(path)
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        try:
            guest = load_guest(path)
        except OSError:
            return 1, b"", b"VM is not running\n"
        if guest.get("_muted"):
            while True:
                time.sleep(1)
        if argv and argv[0] == "/usr/bin/env":
            i = 1
            while i < len(argv) and "=" in argv[i] and not argv[i].startswith("/"):
                key, value = argv[i].split("=", 1)
                if key == "SAMEMOMENT_TOKEN":
                    guest["samemoment_token"] = value
                    with open(os.path.join(path, "token"), "w") as f:
                        f.write(value)
                i += 1
            argv = argv[i:]
        err = b""
        if not argv:
            rc, out = 0, b""
        elif argv[0] == "/usr/bin/true":
            rc, out = 0, b""
        elif argv[0] == "/bin/mkdir":
            try:
                rc, out = parse_mkdir(path, argv)
            except Exception as e:
                rc, out, err = 1, b"", (str(e) + "\n").encode()
        elif argv[0] == "/usr/local/bin/samemoment-guestd":
            rc, out = helper_exec(path, guest, argv)
        else:
            rc, out, err = 127, b"", b"not found\n"
        if rc != 127:
            save_guest(path, guest)
        return rc, out, err
    finally:
        try:
            fcntl.flock(lock, fcntl.LOCK_UN)
        finally:
            lock.close()


def read_exact(conn, size):
    data = bytearray()
    while len(data) < size:
        part = conn.recv(size - len(data))
        if not part:
            raise ConnectionError("exec socket closed")
        data.extend(part)
    return bytes(data)


def answer_exec(conn, path):
    try:
        count = int.from_bytes(read_exact(conn, 4), "big")
        argv = []
        for _ in range(count):
            size = int.from_bytes(read_exact(conn, 4), "big")
            argv.append(os.fsdecode(read_exact(conn, size)))
        rc, out, err = exec_guest_local(path, argv)
        reply = (rc.to_bytes(4, "big", signed=True) + len(out).to_bytes(4, "big")
                 + len(err).to_bytes(4, "big") + out + err)
        conn.sendall(reply)
    except (OSError, ValueError, ConnectionError):
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass

def exec_server(path, listener):
    while True:
        try:
            conn, _ = listener.accept()
        except OSError:
            return
        threading.Thread(target=answer_exec, args=(conn, path), daemon=True).start()


def exec_guest(name, argv):
    home = tart_home()
    path = vm_dir(name, home)
    if not running(name, home):
        print("VM is not running", file=sys.stderr)
        return 1
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(os.path.join(path, "exec.sock"))
        request = bytearray(len(argv).to_bytes(4, "big"))
        for arg in argv:
            encoded = os.fsencode(arg)
            request.extend(len(encoded).to_bytes(4, "big"))
            request.extend(encoded)
        sock.sendall(request)
        head = read_exact(sock, 12)
        rc = int.from_bytes(head[:4], "big", signed=True)
        out_len = int.from_bytes(head[4:8], "big")
        err_len = int.from_bytes(head[8:12], "big")
        out = read_exact(sock, out_len)
        err = read_exact(sock, err_len)
        if out:
            sys.stdout.buffer.write(out)
            sys.stdout.buffer.flush()
        if err:
            sys.stderr.buffer.write(err)
            sys.stderr.buffer.flush()
        return rc
    except (OSError, ValueError, ConnectionError):
        print("VM is not running", file=sys.stderr)
        return 1
    finally:
        sock.close()

def vz_child():
    import time
    initial = os.getppid()
    memory = bytearray(8 << 20)
    while os.getppid() == initial:
        memory[0] = 1
        time.sleep(0.1)


def remove_pid_file(path, name):
    try:
        os.unlink(os.path.join(path, name))
    except FileNotFoundError:
        pass


def cmd_run(argv):
    global subprocess, threading
    import subprocess
    import threading
    runtime_imports()
    args = [x for x in argv if not x.startswith("--")]
    if len(args) != 1:
        print("usage: run [--no-graphics] [--suspendable] NAME", file=sys.stderr)
        return 2
    name = args[0]
    home = tart_home()
    path = vm_dir(name, home)
    if not os.path.isdir(path):
        print(f"VM not found: {name}", file=sys.stderr)
        return 1
    if running(name, home):
        print("VM is already running", file=sys.stderr)
        return 1
    config = read_config(path)
    mac = config.get("macAddress", "")
    for other in sorted(os.listdir(vms_dir(home))):
        other_path = vm_dir(other, home)
        if other != name and os.path.isdir(other_path) and running(other, home) and mac_of(other_path) == mac:
            print("There is already a running VM with the same MAC address!", flush=True)
            print("Resetting VM to assign a new MAC address...", flush=True)
            config["macAddress"] = random_mac()
            write_config(path, config)
            try:
                os.unlink(os.path.join(path, "state.vzvmsave"))
            except FileNotFoundError:
                pass
            break
    state_path = os.path.join(path, "state.vzvmsave")
    if os.path.exists(state_path):
        print("restoring VM state from a snapshot...", flush=True)
        with open(state_path) as f:
            saved = json.load(f)
        guest = _unjsonable(saved["guest"])
        apply_clock_defect(guest, saved["host_at_suspend_ns"])
        guest["_clock_base_ns"] = guest["mono_ns"]
        guest["_resumed_host_ns"] = host_ns()
        guest["_muted"] = (os.environ.get("FAKE_TART_DEFECT") == "mute_after_restore"
                           and saved.get("origin") != name)
        save_guest(path, guest)
        os.unlink(state_path)
        print("resuming VM...", flush=True)
    else:
        save_guest(path, new_guest())
    sock_path = os.path.join(path, "exec.sock")
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(sock_path)
    listener.listen(16)
    threading.Thread(target=exec_server, args=(path, listener), daemon=True).start()
    with open(os.path.join(path, "run.pid"), "w") as f:
        f.write(str(os.getpid()))
    child = subprocess.Popen([sys.executable, os.path.realpath(__file__), "_vz",
                              "com.apple.Virtualization.VirtualMachine"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with open(os.path.join(path, "vz.pid"), "w") as f:
        f.write(str(child.pid))
    with open(os.path.join(path, "ssh-refuse"), "w"):
        pass

    def stop_child():
        if child.poll() is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass

    def suspended_handler(signum, frame):
        lock = lock_file(path)
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            try:
                guest_now = load_guest(path)
                model = backends.FakeBackend()
                model._draws = int(guest_now.get("_draws", 0))
                sync_guest(model, guest_now)
                guest_now["_draws"] = model._draws
                saved = {"guest": _jsonable(guest_now), "host_at_suspend_ns": host_ns(), "origin": name}
                with open(state_path, "w") as f:
                    json.dump(saved, f, separators=(",", ":"))
                os.unlink(os.path.join(path, "guest.json"))
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                lock.close()
            print("snapshot created successfully! shutting down the VM...", flush=True)
        finally:
            stop_child()
            remove_pid_file(path, "run.pid")
        raise SystemExit(0)

    def terminated(signum, frame):
        stop_child()
        remove_pid_file(path, "run.pid")
        raise SystemExit(0)

    signal.signal(signal.SIGUSR1, suspended_handler)
    signal.signal(signal.SIGINT, terminated)
    signal.signal(signal.SIGTERM, terminated)
    while True:
        time.sleep(1)


def cmd_clone(argv):
    import shutil
    if len(argv) != 2:
        return 2
    src, dst = argv
    home = tart_home()
    src_path = vm_dir(src, home)
    dst_path = vm_dir(dst, home)
    if os.path.exists(dst_path):
        print("VM already exists", file=sys.stderr)
        return 1
    if not os.path.isdir(src_path):
        print("VM not found", file=sys.stderr)
        return 1
    drop_state = os.environ.get("FAKE_TART_DEFECT") == "clone_drops_state"
    ignored = {"guest.json", "guest.lock", "run.pid", "vz.pid", "token", "exec.sock", "ssh-refuse"}
    if drop_state:
        ignored.add("state.vzvmsave")
    shutil.copytree(src_path, dst_path, ignore=lambda d, names: ignored.intersection(names))
    src_suspended = suspended(src, home)
    src_mac = mac_of(src_path)
    collision = False
    if not src_suspended:
        for other in sorted(os.listdir(vms_dir(home))):
            other_path = vm_dir(other, home)
            if other not in (src, dst) and os.path.isdir(other_path) and mac_of(other_path) == src_mac:
                collision = True
                break
    if collision:
        config = read_config(dst_path)
        config["macAddress"] = random_mac()
        write_config(dst_path, config)
    return 0


def cmd_suspend(argv):
    import signal
    if len(argv) != 1:
        return 2
    pid = running(argv[0])
    if not pid:
        print("VM is not running", file=sys.stderr)
        return 1
    os.kill(pid, signal.SIGUSR1)
    return 0


def cmd_stop(argv):
    import signal
    import time
    timeout = 30
    names = []
    i = 0
    while i < len(argv):
        if argv[i] == "--timeout" and i + 1 < len(argv):
            timeout = int(argv[i + 1])
            i += 2
        else:
            names.append(argv[i])
            i += 1
    if len(names) != 1:
        return 2
    name = names[0]
    home = tart_home()
    path = vm_dir(name, home)
    if suspended(name, home) and not running(name, home):
        os.unlink(os.path.join(path, "state.vzvmsave"))
        return 0
    pid = running(name, home)
    if not pid:
        print("VM is not running", file=sys.stderr)
        return 1
    os.kill(pid, signal.SIGINT)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not os.path.exists(os.path.join(path, "run.pid")):
            return 0
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    remove_pid_file(path, "run.pid")
    return 0


def cmd_delete(argv):
    import shutil
    if len(argv) != 1:
        return 2
    name = argv[0]
    home = tart_home()
    path = vm_dir(name, home)
    if running(name, home):
        print("VM is running", file=sys.stderr)
        return 1
    if not os.path.isdir(path):
        print("VM not found", file=sys.stderr)
        return 1
    shutil.rmtree(path)
    return 0


def cmd_list(argv):
    import json
    home = tart_home()
    rows = []
    root = vms_dir(home)
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            path = vm_dir(name, home)
            if not os.path.isdir(path):
                continue
            rows.append({"Source": "local", "Name": name, "Disk": 0, "Size": 0, "Accessed": 0,
                         "Running": bool(running(name, home)), "State": state_of(name, home)})
    print(json.dumps(rows, separators=(",", ":")))
    return 0


def ip_for(name, home=None):
    mac = mac_of(vm_dir(name, home))
    try:
        last = int(mac.split(":")[-1], 16)
    except (ValueError, IndexError):
        last = 0
    return f"192.168.64.{last % 250 + 2}"


def cmd_ip(argv):
    names = [x for x in argv if not x.startswith("--") and x != "1"]
    if len(names) != 1 or not running(names[0]):
        return 1
    print(ip_for(names[0]))
    return 0


def cmd_exec(argv):
    i = 0
    while i < len(argv) and argv[i] in ("-i", "-t"):
        i += 1
    if i + 1 >= len(argv):
        return 2
    return exec_guest(argv[i], argv[i + 1:])


def cmd_ssh(argv):
    import shlex
    if "--" not in argv:
        return 255
    sep = argv.index("--")
    if sep + 1 >= len(argv):
        return 255
    dest = next((x for x in argv[:sep] if "@" in x), None)
    if dest is None:
        return 255
    ip = dest.split("@", 1)[1]
    home = tart_home()
    root = vms_dir(home)
    for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        if running(name, home) and ip_for(name, home) == ip:
            marker = os.path.join(vm_dir(name, home), "ssh-refuse")
            if os.path.exists(marker):
                os.unlink(marker)
                print("ssh: connect to host: Connection refused", file=sys.stderr)
                return 255
            try:
                command = shlex.split(argv[sep + 1])
            except ValueError:
                return 1
            return exec_guest(name, command)
    return 255


def cmd_lsof(argv):
    path = argv[-1] if argv else ""
    home = tart_home()
    root = vms_dir(home)
    for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        vmdir = vm_dir(name, home)
        if os.path.join(vmdir, "disk.img") == path and running(name, home):
            pid = read_pid(os.path.join(vmdir, "vz.pid"))
            if pid_alive(pid):
                print(pid)
                return 0
    return 1


def cmd_footprint(argv):
    import json
    try:
        out = argv[argv.index("-j") + 1]
        pid = int(argv[argv.index("-p") + 1])
    except (ValueError, IndexError):
        return 2
    footprint = (12 << 20) + (pid % 1024)
    with open(out, "w") as f:
        json.dump({"processes": [{"name": "com.apple.Virtualization.VirtualMachine", "pid": pid,
                                  "footprint": footprint}], "total footprint": footprint}, f)
    print("com.apple.Virtualization.VirtualMachine  footprint")
    return 0


def record_call(argv):
    path = os.environ.get("FAKE_TART_CALLS")
    if path:
        import json
        with open(path, "a") as f:
            f.write(json.dumps({"argv": argv, "TART_NO_AUTO_PRUNE": os.environ.get("TART_NO_AUTO_PRUNE")}) + "\n")


def tart_main(argv):
    record_call(argv)
    if not argv:
        return 2
    delay = os.environ.get(f"FAKE_TART_DELAY_{argv[0].upper()}_S")
    if delay:
        import time
        time.sleep(float(delay))
    cmd, rest = argv[0], argv[1:]
    if cmd == "clone":
        return cmd_clone(rest)
    if cmd == "run":
        return cmd_run(rest)
    if cmd == "suspend":
        return cmd_suspend(rest)
    if cmd == "stop":
        return cmd_stop(rest)
    if cmd == "delete":
        return cmd_delete(rest)
    if cmd == "list":
        return cmd_list(rest)
    if cmd == "ip":
        return cmd_ip(rest)
    if cmd == "exec":
        return cmd_exec(rest)
    if cmd == "--version":
        print("fake-tart 0")
        return 0
    return 2


def main():
    argv = sys.argv[1:]
    if argv and argv[0] == "_vz":
        vz_child()
        return 0
    base = os.path.basename(sys.argv[0])
    if base == "lsof":
        return cmd_lsof(argv)
    if base == "footprint":
        return cmd_footprint(argv)
    if base == "ssh":
        return cmd_ssh(argv)
    return tart_main(argv)


if __name__ == "__main__":
    sys.exit(main())
