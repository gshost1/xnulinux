# SPDX-License-Identifier: GPL-2.0-only
"""tart backend for the same-moment driver."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass

import backends
import heartbeat
from backends import ExecResult, Guest, RunBroken, Snap


def _now_ns():
    # Python 3.9's time.monotonic_ns on macOS is mach_absolute_time minus the value at the first call in each
    # process, so it starts near 0 in every process; the heartbeat children and the driver need one clock.
    if hasattr(time, "CLOCK_UPTIME_RAW"):
        return time.clock_gettime_ns(time.CLOCK_UPTIME_RAW)
    return time.monotonic_ns()


@dataclass
class _Vm:
    name: str
    proc: subprocess.Popen | None
    log: str
    token_pending: str | None = None
    ip: str | None = None


class UnpinnedHeartbeat(heartbeat.Heartbeat):
    """Heartbeat slots without CPU pinning; macOS has no sched_setaffinity."""

    def start(self):
        self.started_ns = _now_ns()
        try:
            for cpu in self.cpus:
                out = f"{self.path}.{cpu}"
                with open(out, "w"):
                    pass
                self.procs.append(subprocess.Popen(
                    [sys.executable, os.path.abspath(__file__), "--cpu", str(cpu), "--out", out,
                     "--ready-after-ms", str(self.baseline_ms)],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
        except Exception:
            self.stop()
            raise
        return self

    def wait_ready(self, timeout_s):
        super().wait_ready(timeout_s)
        self.ready_ns = _now_ns()
        return self.ready_ns


class TartBackend(backends.Backend):
    name = "tart"
    restart_reboots = True
    freeze_leaves_parent = "running"
    # A macOS cold boot with the guest agent takes about a minute; unmeasured here, five minutes means hung.
    BOOT_TIMEOUT_S = 300
    # Unmeasured; the save of all guest memory is read back.
    RESTORE_TIMEOUT_S = 120
    VZ_PROCESS = "com.apple.Virtualization.VirtualMachine"

    def __init__(self, tart_bin, base, work, exec_mode="agent", guestd="/usr/local/bin/samemoment-guestd",
                 ssh_key=None, ssh_user=None):
        if os.sep in tart_bin:
            resolved = tart_bin
        else:
            resolved = shutil.which(tart_bin)
            if resolved is None:
                raise ValueError(f"tart binary is missing: {tart_bin}")
        if not os.path.isfile(resolved) or not os.access(resolved, os.X_OK):
            raise ValueError(f"tart binary is missing or not executable: {tart_bin}")
        if exec_mode not in ("agent", "ssh"):
            raise ValueError("exec_mode must be agent or ssh")
        if exec_mode == "ssh" and (not ssh_key or not ssh_user):
            raise ValueError("ssh exec mode needs ssh_key and ssh_user")
        self.tart_bin = os.path.abspath(resolved)
        self.base = base
        self.work = os.path.abspath(work)
        self.exec_mode = exec_mode
        self.guestd = guestd
        self.ssh_key = ssh_key
        self.ssh_user = ssh_user
        if os.path.exists(self.work):
            if not os.path.isdir(self.work) or os.listdir(self.work):
                raise ValueError(f"work directory is not empty: {work}")
        else:
            os.makedirs(self.work)
        self.run_id = uuid.uuid4().hex[:8]
        self.prefix = f"sm-{self.run_id}-"
        self.vms = {}
        self.started = []
        self._counter = 0
        self._snapshots = []
        self._footprints = 0
        self._to_prepare = None

    def _new_name(self):
        self._counter += 1
        return f"{self.prefix}{self._counter}"

    def _own(self, name):
        if not name.startswith(self.prefix):
            raise RunBroken(f"refusing to touch a VM outside this run: {name}")

    def _tart_env(self):
        # tart clone and pull otherwise prune the OCI/IPSW cache, which is not this run's (Prune.reclaimIfNeeded).
        return {**os.environ, "TART_NO_AUTO_PRUNE": "1"}

    def _tart(self, args, timeout, op):
        try:
            p = subprocess.run([self.tart_bin, *args], capture_output=True, stdin=subprocess.DEVNULL,
                               timeout=timeout, env=self._tart_env())
        except subprocess.TimeoutExpired as e:
            raise RunBroken(f"timeout: {op}: tart {args[0]}") from e
        if p.returncode != 0:
            err = p.stderr.decode(errors="replace")[-1000:]
            raise RunBroken(f"{op}: tart {args[0]} rc {p.returncode}: {err}")
        return p

    def _list(self):
        p = self._tart(["list", "--format", "json"], 10, "list")
        try:
            rows = json.loads(p.stdout)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise RunBroken(f"list: tart list did not return JSON: {p.stdout[:200]!r}") from e
        return {row["Name"]: row for row in rows if row.get("Source") == "local"}

    def _log_tail(self, log):
        try:
            with open(log, errors="replace") as f:
                return f.read()[-2000:]
        except OSError:
            return ""

    def _log_text(self, log):
        try:
            with open(log, errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def _run(self, name):
        self._own(name)
        log = os.path.join(self.work, f"{name}.run.log")
        handle = open(log, "wb")
        try:
            proc = subprocess.Popen([self.tart_bin, "run", "--no-graphics", "--suspendable", "--no-audio",
                                     "--no-clipboard", name],
                                    stdout=handle, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    start_new_session=True, env=self._tart_env())
        finally:
            handle.close()
        self.started.append(proc)
        vm = self.vms.get(name)
        if vm is None:
            vm = _Vm(name, proc, log)
            self.vms[name] = vm
        else:
            vm.proc = proc
            vm.log = log
        return vm

    def _ssh_ip(self, vm, timeout=10):
        if vm.ip is not None:
            return vm.ip
        p = self._tart(["ip", vm.name, "--wait", "1"], timeout, "ip")
        ip = p.stdout.decode(errors="replace").strip().splitlines()
        if not ip:
            raise RunBroken(f"ip: tart ip {vm.name} returned no address")
        vm.ip = ip[-1].strip()
        return vm.ip

    def _exec(self, vm, argv, stdin, timeout_s, hand_token=True, probe=False):
        use_argv = list(argv)
        if hand_token and vm.token_pending is not None:
            use_argv = ["/usr/bin/env", f"SAMEMOMENT_TOKEN={vm.token_pending}", *use_argv]
        if self.exec_mode == "agent":
            cmd = [self.tart_bin, "exec", *( ["-i"] if stdin else [] ), vm.name, *use_argv]
        else:
            ip = self._ssh_ip(vm)
            # ssh hands the remote side one shell string; shlex.join quotes every argument — the only place a command string exists.
            cmd = ["ssh", "-i", self.ssh_key, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
                   "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=5", "-o", "LogLevel=ERROR",
                   f"{self.ssh_user}@{ip}", "--", shlex.join(use_argv)]
        start = _now_ns()
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, env=self._tart_env())
        try:
            out, err = proc.communicate(input=stdin, timeout=timeout_s)
        except subprocess.TimeoutExpired as e:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
            raise RunBroken(f"timeout: exec {argv[1] if len(argv) > 1 else argv[0]}") from e
        end = _now_ns()
        if self.exec_mode == "ssh" and proc.returncode == 255 and not probe:
            raise RunBroken(f"exec {use_argv[1] if len(use_argv) > 1 else use_argv[0]}: ssh failed: "
                            f"{err.decode(errors='replace')[-500:]}")
        if hand_token:
            vm.token_pending = None
        return ExecResult(proc.returncode, out, err, start, end)

    def _wait_exec(self, vm, deadline, op):
        total = max(0, int(deadline - time.monotonic()))
        while True:
            if vm.proc is not None and vm.proc.poll() is not None:
                raise RunBroken(f"{op}: tart run exited: {self._log_tail(vm.log)}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RunBroken(f"timeout: {op}: exec did not reach {vm.name} within {total} s")
            try:
                if self.exec_mode == "ssh":
                    vm.ip = None
                    try:
                        self._ssh_ip(vm, timeout=min(remaining, 5))
                    except RunBroken as e:
                        if not str(e).startswith(("ip:", "timeout: ip:")):
                            raise
                        time.sleep(0.05)
                        continue
                r = self._exec(vm, ["/usr/bin/true"], b"", min(remaining, 5), hand_token=False, probe=True)
                if r.rc == 0:
                    return
            except RunBroken as e:
                if not str(e).startswith("timeout: exec "):
                    raise
            time.sleep(0.05)

    def _guest(self, vm):
        return Guest(self.guestd, dir="/private/var/tmp/samemoment/dir",
                     root="/private/var/tmp/samemoment/root", handle=vm)

    def start_parent(self):
        base_state = self._list().get(self.base, {}).get("State", "stopped")
        if base_state != "stopped":
            raise RunBroken(f"boot: base VM {self.base} is {base_state}; a clone of it would not boot fresh")
        name = self._new_name()
        deadline = time.monotonic() + self.BOOT_TIMEOUT_S
        self._tart(["clone", self.base, name], self.BOOT_TIMEOUT_S, "boot")
        try:
            vm = self._run(name)
            self._wait_exec(vm, deadline, "boot")
            r = self.exec(self._guest(vm), ["/bin/mkdir", "-p", "/private/var/tmp/samemoment/dir",
                                            "/private/var/tmp/samemoment/root"])
            if r.rc != 0:
                raise RunBroken(f"boot: mkdir in the guest rc {r.rc}: {r.err.decode(errors='replace')[-500:]}")
            return self._guest(vm)
        except Exception:
            try:
                self._discard_name(name)
            except Exception as cleanup_error:
                print(f"cleanup after boot: {type(cleanup_error).__name__}: {cleanup_error}", file=sys.stderr)
            raise

    def exec(self, g, argv, stdin=b""):
        if not isinstance(argv, list):
            raise ValueError("argv must be a list")
        return self._exec(g.handle, argv, stdin, self.EXEC_TIMEOUT_S)

    def freeze(self, g):
        vm = g.handle
        parent = vm.name
        deadline = time.monotonic() + self.FREEZE_TIMEOUT_S
        t0 = self.host_ns()
        self._own(parent)
        self._tart(["suspend", parent], 10, "freeze")   # tart only signals and returns
        while vm.proc.poll() is None:
            if time.monotonic() >= deadline:
                raise RunBroken(f"timeout: freeze: tart run did not exit within {self.FREEZE_TIMEOUT_S} s")
            time.sleep(0.01)
        if vm.proc.returncode != 0:
            raise RunBroken(f"freeze: tart run exited rc {vm.proc.returncode}: {self._log_tail(vm.log)}")
        rows = self._list()
        if parent not in rows or rows[parent].get("State") != "suspended":
            raise RunBroken(f"freeze: {parent} is not suspended")
        t1 = self.host_ns()
        snap_name = self._new_name()
        remaining = max(0.001, deadline - time.monotonic())
        self._tart(["clone", parent, snap_name], remaining, "freeze")
        rows = self._list()
        if rows.get(snap_name, {}).get("State") != "suspended":
            raise NotImplementedError("NOT IMPLEMENTED: freeze: tart clone of a suspended VM did not carry its saved state")
        t2 = self.host_ns()
        vm = self._run(parent)
        g.handle = vm
        self._wait_exec(vm, time.monotonic() + self.RESTORE_TIMEOUT_S, "freeze")
        if "restoring VM state from a snapshot" not in self._log_text(vm.log):
            raise RunBroken("freeze: tart run cold-booted the parent after suspend")
        t3 = self.host_ns()
        self._snapshots.append(snap_name)
        self._timing({"op": "freeze", "suspend_ns": t1 - t0, "clone_ns": t2 - t1, "resume_ns": t3 - t2})
        snap = Snap(guest=g, host_ns=self.host_ns(), state={"vm": snap_name})
        self._to_prepare = snap
        return snap

    def _timing(self, record):
        with open(os.path.join(self.work, "timings.jsonl"), "a") as f:
            f.write(json.dumps(record, separators=(",", ":")) + "\n")

    def hold(self, g, ns):
        # The driver's child-ready clock starts at restore(): the parent's teardown and the clone run here, inside
        # the frozen interval, so that number is tart run -> first exec answer, the part the Mac measured (4.26 s).
        deadline = self.host_ns() + ns
        snap, self._to_prepare = self._to_prepare, None
        if snap is not None and snap.guest is g and snap.state is not None:
            self._prepare_restore(snap)
        super().hold(g, max(0, deadline - self.host_ns()))

    def resume_parent(self, g):
        pass

    def _discard_name(self, name):
        vm = self.vms.get(name)
        rows = self._list()
        running = rows.get(name, {}).get("State") == "running" or (vm is not None and vm.proc is not None and vm.proc.poll() is None)
        if running and name in rows:
            self._tart(["stop", name, "--timeout", "0"], self.DISCARD_TIMEOUT_S, "discard")
        if vm is not None and vm.proc is not None:
            try:
                vm.proc.wait(timeout=self.DISCARD_TIMEOUT_S)
            except subprocess.TimeoutExpired as e:
                raise RunBroken(f"timeout: discard did not finish within {self.DISCARD_TIMEOUT_S} s") from e
        if name in rows:
            self._tart(["delete", name], self.DISCARD_TIMEOUT_S, "discard")
        if name in self._list():
            raise RunBroken(f"discard: {name} still exists")
        if vm is not None and self.vms.get(name) is vm:
            del self.vms[name]

    def _cleanup_copy(self, name, op):
        try:
            if name in self._list() or name in self.vms:
                self._discard_name(name)
        except Exception as cleanup_error:
            print(f"cleanup after {op}: {type(cleanup_error).__name__}: {cleanup_error}", file=sys.stderr)

    def _clone_copy(self, snap, timeout_s, op):
        snap_vm = snap.state["vm"]
        self._own(snap_vm)
        name = self._new_name()
        try:
            self._tart(["clone", snap_vm, name], timeout_s, op)
            if self._list().get(name, {}).get("State") != "suspended":
                raise NotImplementedError(f"NOT IMPLEMENTED: {op}: the clone of the snapshot has no saved state, tart cannot resume it")
            return name
        except Exception:
            self._cleanup_copy(name, op)
            raise

    def _run_copy(self, name, timeout_s, op):
        """Resume a prepared clone; returns the guest and its split from the tart run command start."""
        try:
            t0 = self.host_ns()
            deadline = time.monotonic() + timeout_s
            vm = self._run(name)
            t1 = self.host_ns()
            token = uuid.uuid4().hex
            vm.token_pending = token
            guest = self._guest(vm)
            guest.token = token
            self._wait_exec(vm, deadline, op)
            t2 = self.host_ns()
            text = self._log_text(vm.log)
            if "There is already a running VM with the same MAC address" in text:
                raise NotImplementedError(f"NOT IMPLEMENTED: {op}: a running VM has the snapshot's MAC address; tart run regenerates the MAC and deletes the saved state (Run.swift, VMDirectory.regenerateMACAddress), so the copy cold-booted")
            if "restoring VM state from a snapshot" not in text:
                raise RunBroken(f"{op}: tart run cold-booted the copy")
            return guest, {"run_spawn_ns": t1 - t0, "run_to_exec_ns": t2 - t0}
        except Exception:
            self._cleanup_copy(name, op)
            raise

    def _prepare_restore(self, snap):
        t0 = self.host_ns()
        old = snap.guest.handle
        if old is not None and old.name in self._list():
            self.discard(snap.guest)
        t1 = self.host_ns()
        snap.state["child"] = self._clone_copy(snap, self.RESTORE_TIMEOUT_S, "restore")
        t2 = self.host_ns()
        snap.state["split"] = {"discard_ns": t1 - t0, "clone_ns": t2 - t1, "clone_end_host_ns": t2}

    def restore(self, snap):
        self._to_prepare = None
        if "child" not in snap.state:
            self._prepare_restore(snap)
        name, split = snap.state.pop("child"), snap.state.pop("split")
        guest, run = self._run_copy(name, self.RESTORE_TIMEOUT_S, "restore")
        self._timing({"op": "restore", **split, **run})
        return guest

    def fork(self, snap, n):
        if n > 1:
            raise NotImplementedError("NOT IMPLEMENTED: fork: copies of one saved state share its MAC address; tart run regenerates the MAC of a VM whose MAC a running VM uses and deletes its saved state (Sources/tart/Commands/Run.swift, VMDirectory.regenerateMACAddress), and Virtualization.framework runs at most two macOS VMs per host")
        t0 = self.host_ns()
        name = self._clone_copy(snap, self.FORK_TIMEOUT_S, "fork")
        clone_ns = self.host_ns() - t0
        guest, run = self._run_copy(name, self.FORK_TIMEOUT_S, "fork")
        self._timing({"op": "fork", "child": 0, "clone_ns": clone_ns, **run})
        return [guest]

    def discard(self, g):
        vm = g.handle
        self._own(vm.name)
        self._discard_name(vm.name)

    def free(self, snap):
        name = snap.state["vm"]
        self._own(name)
        self._tart(["delete", name], self.DISCARD_TIMEOUT_S, "free")
        snap.state = None
        if name in self._snapshots:
            self._snapshots.remove(name)
        self.vms.pop(name, None)

    def restart(self, g):
        if g is not None and isinstance(g.handle, _Vm) and g.handle.name in self._list():
            self.discard(g)
        return self.start_parent()

    def new_boot(self, g):
        pass

    def _capture(self, argv, timeout, op):
        try:
            return subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            raise RunBroken(f"timeout: {op}") from e

    def mem_report(self, g):
        name = g.handle.name
        home = os.environ.get("TART_HOME") or os.path.expanduser("~/.tart")
        disk = os.path.join(home, "vms", name, "disk.img")
        p = self._capture(["lsof", "-t", "--", disk], 10, "mem_report lsof")
        text = p.stdout.decode(errors="replace")
        if p.returncode == 1 and not text.strip():
            pids = []
        elif p.returncode != 0:
            raise RunBroken(f"mem_report: lsof rc {p.returncode}: {p.stderr.decode(errors='replace')[-500:]}")
        else:
            pids = [int(x) for x in text.split()]
        found = []
        for pid in pids:
            q = self._capture(["ps", "-o", "command=", "-p", str(pid)], 10, "mem_report ps")
            command = q.stdout.decode(errors="replace")
            if any(os.path.basename(part) == self.VZ_PROCESS for part in command.split()):
                found.append(pid)
        if len(found) != 1:
            raise RunBroken(f"mem_report: expected one {self.VZ_PROCESS} pid for {name}, found {found or pids}")
        pid = found[0]
        q = self._capture(["ps", "-o", "rss=", "-p", str(pid)], 10, "mem_report rss")
        try:
            rss_kb = int(q.stdout.decode().strip())
        except ValueError as e:
            raise RunBroken(f"mem_report: ps rss did not return an integer: {q.stdout!r}") from e
        self._footprints += 1
        foot_json = os.path.join(self.work, f"footprint-{self._footprints}.json")
        fp = self._capture(["footprint", "-f", "bytes", "-j", foot_json, "-p", str(pid)], 30, "mem_report footprint")
        if fp.returncode != 0:
            raise RunBroken(f"mem_report: footprint rc {fp.returncode}: {fp.stderr.decode(errors='replace')[-500:]}")
        with open(foot_json) as f:
            foot = json.load(f)
        footprint_kb = None
        for proc in foot.get("processes", []):
            if int(proc.get("pid", -1)) == pid:
                footprint_kb = int(proc["footprint"]) // 1024
                break
        if footprint_kb is None:
            raise RunBroken(f"mem_report: footprint output has no pid {pid}")
        state_kb = None
        rows = self._list()
        for snap_name in reversed(self._snapshots):
            if snap_name not in rows:
                continue
            path = os.path.join(home, "vms", snap_name, "state.vzvmsave")
            if os.path.exists(path):
                state_kb = os.stat(path).st_blocks * 512 // 1024
                break
        return {"rss_kb": rss_kb, "footprint_kb": footprint_kb, "state_kb": state_kb}

    def usability(self, g):
        try:
            row = self._list().get(g.handle.name)
            if row is None or row.get("State") != "running":
                return {"ok": False, "detail": f"vm state {row.get('State') if row else 'missing'!r}"}
            r = self.exec(g, ["/usr/bin/true"])
            if r.rc == 0:
                return {"ok": True, "detail": "vm running, exec answers"}
            return {"ok": False, "detail": f"exec rc {r.rc}: {r.err.decode(errors='replace')[-200:]}"}
        except (RunBroken, OSError) as e:
            return {"ok": False, "detail": str(e)}

    def host_ns(self):
        # mach_absolute_time (CLOCK_UPTIME_RAW): one clock in every process; stops while the host sleeps.
        return _now_ns()

    def host_cpus(self):
        # Slots, not CPUs: macOS cannot pin the heartbeat to a CPU.
        return list(range(os.cpu_count()))

    def make_heartbeat(self, path):
        from samemoment import HEARTBEAT_BASELINE_MS
        return UnpinnedHeartbeat(self.host_cpus(), path, HEARTBEAT_BASELINE_MS)

    def close(self):
        failures = []
        try:
            rows = self._list()
        except Exception as e:
            rows = {}
            failures.append(f"list: {e}")
        names = sorted(name for name in rows if name.startswith(self.prefix))
        for name, vm in list(self.vms.items()):
            if name not in names and name.startswith(self.prefix):
                names.append(name)
        for name in names:
            try:
                self._own(name)
                vm = self.vms.get(name)
                running = rows.get(name, {}).get("State") == "running" or (
                    vm is not None and vm.proc is not None and vm.proc.poll() is None)
                if running and name in rows:
                    try:
                        self._tart(["stop", name, "--timeout", "0"], self.DISCARD_TIMEOUT_S, "close")
                    except RunBroken as e:
                        failures.append(f"{name}: {e}")
                if vm is not None and vm.proc is not None:
                    try:
                        vm.proc.wait(timeout=self.DISCARD_TIMEOUT_S)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(vm.proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        vm.proc.wait()
                if name in rows:
                    self._tart(["delete", name], self.DISCARD_TIMEOUT_S, "close")
                self.vms.pop(name, None)
            except Exception as e:
                failures.append(f"{name}: {e}")
        for proc in self.started:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    failures.append(f"pid {proc.pid}: did not die")
        try:
            left = sorted(name for name in self._list() if name.startswith(self.prefix))
        except Exception as e:
            left = []
            failures.append(f"final list: {e}")
        if left:
            failures.append("VMs left: " + ",".join(left))
        if failures:
            raise RunBroken("; ".join(failures))


def _beat(argv):
    cpu = int(argv[argv.index("--cpu") + 1])
    out = argv[argv.index("--out") + 1]
    ready_after_ms = int(argv[argv.index("--ready-after-ms") + 1])

    def term(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, term)
    start = _now_ns()
    deadline = (start // 10_000_000) * 10_000_000
    ready = False
    with open(out, "a", buffering=1) as log:
        while True:
            deadline += 10_000_000
            remaining = (deadline - _now_ns()) / 1_000_000_000
            if remaining > 0:
                time.sleep(remaining)
            t = _now_ns()
            log.write(json.dumps({"cpu": cpu, "t_ns": t, "deadline_ns": deadline, "late_ns": t - deadline},
                                 separators=(",", ":")) + "\n")
            log.flush()
            if not ready and t >= start + ready_after_ms * 1_000_000:
                print("ready", flush=True)
                ready = True


def main(argv):
    _beat(argv)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
