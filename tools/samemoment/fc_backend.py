# SPDX-License-Identifier: GPL-2.0-only
"""Firecracker backend for the same-moment driver."""

import base64
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts")))

import backends
import fcvm
from backends import ExecResult, Guest, RunBroken, Snap


def _what(argv):
    return argv[1] if len(argv) > 1 else argv[0]


@dataclass
class _Vm:
    name: str
    dir: str
    proc: subprocess.Popen
    api: str
    vsock: str
    token_pending: str | None = None


_UConn = fcvm.UConn
sparse_copy = fcvm.sparse_copy


def _broken(op, e):
    return RunBroken(("timeout: " if e.timeout else "") + f"{op}: {e}")


class FirecrackerBackend(backends.Backend):
    name = "firecracker"
    restart_reboots = True
    freeze_leaves_parent = "paused"
    # A cold boot includes kernel decompression, init and the agent; two minutes means the boot is hung.
    BOOT_TIMEOUT_S = 120
    BOOT_ARGS = "console=ttyS0 reboot=k panic=1 pci=off root=/dev/vda ro rootfstype=ext4 init=/sbin/init quiet"

    def __init__(self, fc_bin, kernel, image, work, mem_mib=1024, vcpus=1, cpu_template=None):
        self.fc_bin = os.path.abspath(fc_bin)
        self.kernel = os.path.abspath(kernel)
        self.image = os.path.abspath(image)
        self.work = os.path.abspath(work)
        if not os.path.isfile(self.fc_bin) or not os.access(self.fc_bin, os.X_OK):
            raise ValueError(f"firecracker binary is missing or not executable: {fc_bin}")
        if not os.path.exists(self.kernel):
            raise ValueError(f"kernel not found: {kernel}")
        missing = [name for name in ("rootfs.ext4", "scratch.ext4", "image.json")
                   if not os.path.exists(os.path.join(self.image, name))]
        if missing:
            raise ValueError("image is missing " + ", ".join(missing))
        with open(os.path.join(self.image, "image.json")) as f:
            meta = json.load(f)
        self._check_image(meta)
        if meta.get("arch") != platform.machine():
            raise ValueError(f"image arch {meta.get('arch')!r} does not match host {platform.machine()!r}")
        if not isinstance(meta.get("agent_port"), int):
            raise ValueError("image.json agent_port is not an int")
        self.agent_port = meta["agent_port"]
        if "boot_args" in meta and not isinstance(meta["boot_args"], str):
            raise ValueError("image.json boot_args is not a string")
        self.boot_args = meta.get("boot_args", self.BOOT_ARGS)
        drives = meta.get("drives", [])
        if not isinstance(drives, list):
            raise ValueError("image.json drives is not a list")
        self.drives = []
        seen = set()
        for i, drive in enumerate(drives):
            if (not isinstance(drive, dict) or set(drive) != {"id", "path"}
                    or not isinstance(drive["id"], str) or not isinstance(drive["path"], str)):
                raise ValueError(f"image.json drives[{i}] must be an object with string id and path")
            drive_id, path = drive["id"], drive["path"]
            if not os.path.isabs(path):
                raise ValueError(f"image.json drives[{i}] path is not absolute: {path!r}")
            if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", drive_id):
                raise ValueError(f"image.json drives[{i}] id {drive_id!r} must match [A-Za-z0-9_]{{1,64}}")
            if drive_id in ("rootfs", "scratch"):
                raise ValueError(f"image.json drives[{i}] id {drive_id!r} is reserved")
            if drive_id in seen:
                raise ValueError(f"image.json drives[{i}] id {drive_id!r} is a duplicate")
            seen.add(drive_id)
            if not os.path.exists(path):
                raise ValueError(f"image.json drives[{i}] path does not exist: {path!r}")
            self.drives.append((drive_id, path))
        self.cpu_config = None
        if cpu_template is not None:
            path = os.path.abspath(cpu_template)
            try:
                with open(path) as f:
                    self.cpu_config = f.read()
                json.loads(self.cpu_config)
            except (OSError, json.JSONDecodeError) as e:
                raise ValueError(f"cpu template is not a readable JSON file: {e}") from e
        if mem_mib < 1:
            raise ValueError("--fc-mem-mib must be at least 1")
        if vcpus < 1:
            raise ValueError("--fc-vcpus must be at least 1")
        if len(self.work) + len("/g99999/api.sock") >= 100:
            raise ValueError("socket paths must stay under 100 bytes")
        if os.path.exists(self.work):
            if not os.path.isdir(self.work) or os.listdir(self.work):
                raise ValueError(f"work directory is not empty: {work}")
        else:
            os.makedirs(self.work)
        self.mem_mib = mem_mib
        self.vcpus = vcpus
        self.vms = {}
        self.started = []
        self.timings = []
        self._guests = 0
        self._snaps = 0

    def _check_image(self, meta):
        if "guest" in meta:
            raise ValueError("image.json has a 'guest' key: this image needs the backend made for it")

    def _log_tail(self, vm_dir):
        return fcvm.log_tail(vm_dir)

    def _spawn(self, directory, deadline, op):
        api = os.path.join(directory, "api.sock")
        if len(api) >= 100:
            raise RunBroken(f"socket paths must stay under 100 bytes: {api}")
        try:
            proc, api = fcvm.spawn(self.fc_bin, directory, deadline)
        except fcvm.FcError as e:
            raise _broken(op, e) from e
        self.started.append(proc)
        return proc, api

    def _api(self, vm, method, path, body, deadline, op):
        try:
            return fcvm.api(vm.api, method, path, body, deadline)
        except fcvm.FcError as e:
            raise _broken(op, e) from e

    def _request(self, vm, obj, timeout):
        try:
            sock = fcvm.connect_port(vm.vsock, self.agent_port, timeout)
        except fcvm.FcError as e:
            raise ConnectionError(str(e)) from e
        stream = None
        try:
            sock.sendall((json.dumps(obj, separators=(",", ":")) + "\n").encode())
            stream = sock.makefile("rb")
            line = stream.readline(12 << 20)   # the agent sends up to 2 x 4 MiB as base64 (11.2 MiB)
            if not line:
                raise ConnectionError("vsock closed without a reply")
            return json.loads(line)
        finally:
            if stream is not None:
                stream.close()
            sock.close()

    def _wait_agent(self, vm, deadline, op):
        total = deadline - time.monotonic()
        while True:
            if vm.proc.poll() is not None:
                raise RunBroken(f"{op}: firecracker exited: {self._log_tail(vm.dir)}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RunBroken(f"timeout: {op}: agent of {vm.name} did not answer ping within {total:.0f} s")
            try:
                reply = self._request(vm, {"ping": True}, min(remaining, 5))
                if reply.get("ok") is True:
                    return
            except (OSError, ValueError, ConnectionError):
                pass
            time.sleep(0.002)

    def _guest_dir(self):
        self._guests += 1
        return f"g{self._guests}", os.path.join(self.work, f"g{self._guests}")

    def _guest(self, vm):
        return Guest("/sbin/samemoment-guestd", "/run/sm", "/scratch/root", handle=vm)

    def _make_guest(self, name, directory, proc, api):
        vm = _Vm(name, directory, proc, api, os.path.join(directory, "v.sock"))
        self.vms[name] = vm
        return vm, self._guest(vm)

    def _ready(self, vm, deadline, op):
        self._wait_agent(vm, deadline, op)

    def _timing(self, record):
        self.timings.append(record)
        with open(os.path.join(self.work, "timings.jsonl"), "a") as f:
            f.write(json.dumps(record, separators=(",", ":")) + "\n")

    def start_parent(self):
        deadline = time.monotonic() + self.BOOT_TIMEOUT_S
        name, directory = self._guest_dir()
        os.mkdir(directory)
        sparse_copy(os.path.join(self.image, "rootfs.ext4"), os.path.join(directory, "rootfs.ext4"))
        sparse_copy(os.path.join(self.image, "scratch.ext4"), os.path.join(directory, "scratch.ext4"))
        proc, api = self._spawn(directory, deadline, "boot")
        vm, guest = self._make_guest(name, directory, proc, api)
        self._api(vm, "PUT", "/boot-source", {
            "kernel_image_path": self.kernel,
            "boot_args": self.boot_args,
        }, deadline, "boot")
        self._api(vm, "PUT", "/drives/rootfs", {"drive_id": "rootfs", "path_on_host": "rootfs.ext4",
                                                "is_root_device": True, "is_read_only": True}, deadline, "boot")
        self._api(vm, "PUT", "/drives/scratch", {"drive_id": "scratch", "path_on_host": "scratch.ext4",
                                                 "is_root_device": False, "is_read_only": False}, deadline, "boot")
        for drive_id, path in self.drives:
            self._api(vm, "PUT", f"/drives/{drive_id}", {"drive_id": drive_id, "path_on_host": path,
                                                         "is_root_device": False, "is_read_only": True}, deadline, "boot")
        self._api(vm, "PUT", "/machine-config", {"vcpu_count": self.vcpus, "mem_size_mib": self.mem_mib,
                                                 "smt": False}, deadline, "boot")
        if self.cpu_config is not None:
            self._api(vm, "PUT", "/cpu-config", self.cpu_config, deadline, "boot")
        self._api(vm, "PUT", "/vsock", {"guest_cid": 3, "uds_path": vm.vsock}, deadline, "boot")
        self._api(vm, "PUT", "/actions", {"action_type": "InstanceStart"}, deadline, "boot")
        self._ready(vm, deadline, "boot")
        return guest

    def _agent_run(self, vm, argv, stdin, timeout_s, env=None):
        request = {"argv": argv, "stdin_b64": base64.b64encode(stdin).decode(),
                   "timeout_ms": timeout_s * 1000}
        if env is not None:
            request["env"] = env
        try:
            reply = self._request(vm, request, timeout_s + 10)
        except (OSError, ValueError, ConnectionError) as e:
            raise RunBroken(f"exec {_what(argv)}: {e}") from e
        if "error" in reply:
            raise RunBroken(f"exec {_what(argv)}: {reply['error']}")
        try:
            out = base64.b64decode(reply["stdout_b64"])
            err = base64.b64decode(reply["stderr_b64"])
            rc = reply["rc"]
            timed_out = reply["timed_out"]
        except (KeyError, ValueError) as e:
            raise RunBroken(f"exec {_what(argv)}: malformed reply: {reply!r}") from e
        return rc, out, err, timed_out

    def _agent_exec(self, vm, argv, stdin, timeout_s, env=None):
        return self._agent_run(vm, argv, stdin, timeout_s, env)[:3]

    def exec(self, g, argv, stdin=b""):
        vm = g.handle
        if vm.proc.poll() is not None:
            raise RunBroken(f"exec {_what(argv)}: firecracker exited: {self._log_tail(vm.dir)}")
        env = {"SAMEMOMENT_TOKEN": vm.token_pending} if vm.token_pending is not None else None
        start = time.monotonic_ns()
        rc, out, err = self._agent_exec(vm, argv, stdin, self.EXEC_TIMEOUT_S, env)
        end = time.monotonic_ns()
        vm.token_pending = None
        return ExecResult(rc, out, err, start, end)

    def freeze(self, g):
        deadline = time.monotonic() + self.FREEZE_TIMEOUT_S
        vm = g.handle
        self._api(vm, "PATCH", "/vm", {"state": "Paused"}, deadline, "freeze")
        self._snaps += 1
        snap_dir = os.path.join(self.work, f"s{self._snaps}")
        os.mkdir(snap_dir)
        try:
            self._api(vm, "PUT", "/snapshot/create", {"snapshot_type": "Full",
                                                      "snapshot_path": os.path.join(snap_dir, "vmstate"),
                                                      "mem_file_path": os.path.join(snap_dir, "mem")}, deadline, "freeze")
            sparse_copy(os.path.join(vm.dir, "scratch.ext4"), os.path.join(snap_dir, "scratch.ext4"))
            os.link(os.path.join(vm.dir, "rootfs.ext4"), os.path.join(snap_dir, "rootfs.ext4"))
        except Exception:
            shutil.rmtree(snap_dir)
            try:   # a parent left paused makes the cleanup's stop wait for its exec timeout
                self._api(vm, "PATCH", "/vm", {"state": "Resumed"}, time.monotonic() + 5, "freeze")
            except Exception:
                pass
            raise
        return Snap(guest=g, host_ns=self.host_ns(), state={"dir": snap_dir})

    def resume_parent(self, g):
        deadline = time.monotonic() + self.RESTORE_TIMEOUT_S
        self._api(g.handle, "PATCH", "/vm", {"state": "Resumed"}, deadline, "resume_parent")

    def _children(self, snap, n, deadline, op, t0, discard_ns):
        snap_dir = snap.state["dir"]
        made = []
        split = {}
        try:
            # Each child's steps are its own; waiting for the others falls in ready_ns (the later children load and
            # resume, the earlier ones become ready) and in total_ns (all children are prepared before any loads).
            for _ in range(n):
                name, directory = self._guest_dir()
                a = self.host_ns()
                os.mkdir(directory)
                os.link(os.path.join(snap_dir, "rootfs.ext4"), os.path.join(directory, "rootfs.ext4"))
                sparse_copy(os.path.join(snap_dir, "scratch.ext4"), os.path.join(directory, "scratch.ext4"))
                b = self.host_ns()
                proc, api = self._spawn(directory, deadline, op)
                c = self.host_ns()
                vm, guest = self._make_guest(name, directory, proc, api)
                split[vm.name] = {"prepare_ns": b - a, "spawn_ns": c - b}
                token = uuid.uuid4().hex
                vm.token_pending = token
                guest.token = token
                made.append((vm, guest))
            for vm, guest in made:
                d = self.host_ns()
                self._api(vm, "PUT", "/snapshot/load",
                          fcvm.load_body(os.path.join(snap_dir, "vmstate"), os.path.join(snap_dir, "mem"), vm.vsock),
                          deadline, op)
                e = self.host_ns()
                self._api(vm, "PATCH", "/vm", {"state": "Resumed"}, deadline, op)
                f = self.host_ns()
                split[vm.name].update({"load_ns": e - d, "resume_ns": f - e, "resumed_end_ns": f})
                guest.resumed_ns = self.host_ns()
            for i, (vm, guest) in enumerate(made):
                self._ready(vm, deadline, op)
                g = self.host_ns()
                times = split[vm.name]
                self._timing({"op": op, "child": i, "guest": vm.name, "discard_ns": discard_ns,
                              "prepare_ns": times["prepare_ns"], "spawn_ns": times["spawn_ns"],
                              "load_ns": times["load_ns"], "resume_ns": times["resume_ns"],
                              "ready_ns": g - times["resumed_end_ns"], "total_ns": g - t0})
            return [guest for vm, guest in made]
        except Exception:
            for vm, guest in made:
                self.discard(guest)
            raise

    def restore(self, snap):
        t0 = self.host_ns()
        self.discard(snap.guest)
        discard_ns = self.host_ns() - t0
        return self._children(snap, 1, time.monotonic() + self.RESTORE_TIMEOUT_S, "restore", t0, discard_ns)[0]

    def fork(self, snap, n):
        t0 = self.host_ns()
        return self._children(snap, n, time.monotonic() + self.FORK_TIMEOUT_S, "fork", t0, 0)

    def discard(self, g):
        vm = g.handle
        try:
            fcvm.kill(vm.proc, self.DISCARD_TIMEOUT_S)
        except subprocess.TimeoutExpired as e:
            raise RunBroken(f"timeout: discard did not finish within {self.DISCARD_TIMEOUT_S} s") from e
        if os.path.exists(vm.dir):
            shutil.rmtree(vm.dir)
        if self.vms.get(vm.name) is vm:
            del self.vms[vm.name]

    def free(self, snap):
        shutil.rmtree(snap.state["dir"])
        snap.state = None

    def restart(self, g):
        if g is not None and isinstance(g.handle, _Vm) and self.vms.get(g.handle.name) is g.handle:
            self.discard(g)
        return self.start_parent()

    def new_boot(self, g):
        pass

    def mem_report(self, g):
        values = {}
        with open(f"/proc/{g.handle.proc.pid}/smaps_rollup") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[-1] == "kB":
                    values[parts[0].rstrip(":")] = int(parts[1])
        return {"rss_kb": values["Rss"], "private_dirty_kb": values["Private_Dirty"], "pss_kb": values["Pss"]}

    def host_cpus(self):
        # Firecracker is started without an affinity of its own, so its threads may run on exactly our CPUs.
        return sorted(os.sched_getaffinity(0))

    def usability(self, g):
        try:
            vm = g.handle
            deadline = time.monotonic() + 5
            data = self._api(vm, "GET", "/", None, deadline, "usability")
            state = json.loads(data).get("state")
            if state != "Running":
                return {"ok": False, "detail": f"vm state {state!r}"}
            reply = self._request(vm, {"ping": True}, max(0.001, deadline - time.monotonic()))
            if reply.get("ok") is not True:
                return {"ok": False, "detail": f"agent ping failed: {reply!r}"}
            return {"ok": True, "detail": "vm Running, agent answers ping"}
        except (RunBroken, OSError) as e:
            return {"ok": False, "detail": str(e)}

    def close(self):
        failures = []
        for name, vm in list(self.vms.items()):
            try:
                fcvm.kill(vm.proc)
                del self.vms[name]
            except Exception as e:
                failures.append(f"{name}: {e}")
        if os.path.exists(self.work):
            shutil.rmtree(self.work)
        if failures:
            raise RunBroken("processes did not die: " + "; ".join(failures))
