# SPDX-License-Identifier: GPL-2.0-only
"""A pool backend whose slot guest is a forked child c<N> of one parent microVM, restored from the parent's snapshot."""

import logging
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid

import fcvm
import xnu_exec_client as xe

log = logging.getLogger("xnu-runnerd")


class ForkStopError(RuntimeError):
    """Both cleanup operations needed for one forked child stop failed."""

    def __init__(self, n, errors):
        self.errors = tuple(errors)
        detail = "; ".join(f"{what}: {error}" for what, error in self.errors)
        super().__init__(f"slot {n}: stop cleanup failed: {detail}")


BROKER_PORT = 5002
HELPER_TIMEOUT_S = 30
VSOCK_CONNECT_S = 10
SETUP_TIMEOUT_S = 120
FORK_HOST_IP = "192.168.77.1"

_BACKENDS = {}


def _lease_labels(n, child_id):
    return {"XNU_CHILD_ID": child_id, "XNU_HOST_IP": FORK_HOST_IP, "XNU_CI_SLOT": str(n)}


class Relay:
    """A Unix broker socket relayed to the child microVM's broker over its vsock Unix socket."""

    def __init__(self, listen_path, vsock_path):
        self.listen_path = listen_path
        self.vsock_path = vsock_path
        self.lock = threading.Lock()
        self.closed = False
        self.listener = None
        self.accept_thread = None
        self.sockets = set()
        self.threads = set()

    def start(self):
        try:
            os.unlink(self.listen_path)
        except FileNotFoundError:
            pass
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(self.listen_path)
            os.chmod(self.listen_path, 0o600)
            listener.listen(16)
        except BaseException:
            listener.close()
            raise
        self.listener = listener
        self.accept_thread = threading.Thread(target=self._accept, args=(listener,), daemon=True)
        self.accept_thread.start()
        return self

    def _thread(self, target, *args):
        thread = threading.Thread(target=self._run, args=(target, args), daemon=True)
        self.threads.add(thread)
        thread.start()

    def _run(self, target, args):
        try:
            target(*args)
        finally:
            with self.lock:
                self.threads.discard(threading.current_thread())

    def _accept(self, listener):
        while True:
            try:
                conn, _ = listener.accept()
            except OSError as e:
                with self.lock:
                    closed = self.closed
                if not closed:
                    log.warning("fork relay %s: accept: %s", self.listen_path, e)
                return
            with self.lock:
                if self.closed:
                    conn.close()
                    return
                self.sockets.add(conn)
                self._thread(self._connect, conn)

    def _connect(self, conn):
        try:
            up = fcvm.connect_port(self.vsock_path, BROKER_PORT, VSOCK_CONNECT_S)
            up.settimeout(None)
        except (fcvm.FcError, OSError) as e:
            log.warning("fork relay %s: vsock: %s", self.listen_path, e)
            conn.close()
            with self.lock:
                self.sockets.discard(conn)
            return
        pair = {"done": 0}
        with self.lock:
            if self.closed:
                up.close()
                conn.close()
                self.sockets.discard(conn)
                return
            self.sockets.add(up)
            self._thread(self._copy, up, conn, conn, up, pair)
        self._copy(conn, up, conn, up, pair)

    def _copy(self, src, dst, conn, up, pair):
        try:
            while True:
                try:
                    data = src.recv(65536)
                except OSError:
                    break
                if not data:
                    break
                try:
                    dst.sendall(data)
                except OSError:
                    break
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            self._pair_done(pair, conn, up)

    def _pair_done(self, pair, conn, up):
        with self.lock:
            pair["done"] += 1
            both = pair["done"] == 2
            if both:
                self.sockets.discard(conn)
                self.sockets.discard(up)
        if both:
            conn.close()
            up.close()

    def close(self):
        with self.lock:
            self.closed = True
            listener = self.listener
            socks = list(self.sockets)
            accept_thread = self.accept_thread
            threads = list(self.threads)
        if listener is not None:
            try:
                listener.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            listener.close()
        for sock in socks:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if accept_thread is not None and accept_thread is not threading.current_thread():
            accept_thread.join()
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join()
        try:
            os.unlink(self.listen_path)
        except FileNotFoundError:
            pass


def backend_class(base):
    """The fork backend as a subclass of the daemon's pool backend class."""
    if base in _BACKENDS:
        return _BACKENDS[base]
    prefix = base.slot_dir.__globals__["SHM_PREFIX"]
    BootFailed = base.slot_dir.__globals__["BootFailed"]

    class ForkPoolBackend(base):
        name = "fork"
        has_workspace = False

        def __init__(self, a, specs, cow):
            super().__init__(a, specs, cow)
            self.dry = bool(getattr(a, "dry_run", False))
            self.lock = threading.Lock()
            self.kids = {}
            self.slot_locks = {}
            self.parent_dir = os.path.join(a.shm_dir, prefix + "parent")
            self.birth = None

        def _slot_lock(self, n):
            with self.lock:
                return self.slot_locks.setdefault(n, threading.Lock())

        def _sock_ok(self, path):
            if len(path) >= 100:
                raise BootFailed(f"Unix socket path {path} must stay under 100 bytes")

        def _answer(self, sock_path, env, deadline, what):
            t = xe.BrokerTransport(sock_path, base_env=env)
            while True:
                end = min(time.monotonic() + 0.5, deadline)   # short steps: a stop is seen
                if t.ready(max(0.1, end - time.monotonic())):
                    break
                self.stopping.wait(max(0.0, end - time.monotonic()))
                if self.stopping.is_set() or time.monotonic() >= deadline:
                    raise BootFailed(f"{what}: " + ("pool stopping" if self.stopping.is_set() else "no broker HELLO"))
            rc, why = t.run("/usr/bin/true", timeout=max(0.1, deadline - time.monotonic()))
            if rc:
                raise BootFailed(f"{what}: /usr/bin/true rc={rc} {why or ''}")
            return t

        def _keep(self, n, key, made, undo):
            """Record what a boot just made for child n. If the child was discarded meanwhile or the pool is stopping
            (shutdown stops and destroys from another thread), nothing later would find it: undo it here."""
            with self._slot_lock(n):
                self._keep_locked(n, key, made, undo)

        def _keep_locked(self, n, key, made, undo):
            with self.lock:
                stopping = self.stopping.is_set()
                entry = self.kids.get(n)
                if entry is not None and not stopping and not entry.get("stopping"):
                    entry[key] = made
                    return
            try:
                undo(made)
            except BaseException:
                # Shutdown can remove the slot while spawn is still returning.
                # Keep the late handle for stop_guest, never as a usable lease.
                with self.lock:
                    pending = self.kids.setdefault(n, {"relay": None, "proc": None, "child_id": None})
                    pending["stopping"] = True
                    if pending[key] is None:
                        pending[key] = made
                raise
            raise BootFailed(f"slot {n}: " + ("pool stopping" if stopping else "discarded while booting"))

        def _helper(self, *args):
            return subprocess.run([self.a.fork_helper, *map(str, args)], capture_output=True, text=True,
                                  timeout=HELPER_TIMEOUT_S)

        def _step(self, what, fn):
            try:
                return fn()
            except BootFailed:
                raise
            except Exception as e:
                raise BootFailed(f"fork parent: {what}: {e}") from e

        def setup(self, profiles):
            if not os.path.isfile(self.a.fc_bin) or not os.access(self.a.fc_bin, os.X_OK):
                raise BootFailed(f"fork parent: fc_bin {self.a.fc_bin}: not an executable file")
            if not os.path.isfile(self.a.fork_helper) or not os.access(self.a.fork_helper, os.X_OK):
                raise BootFailed(f"fork parent: fork_helper {self.a.fork_helper}: not an executable file")
            if not os.path.isdir(self.a.fork_image):
                raise BootFailed(f"fork parent: fork_image {self.a.fork_image}: not a directory")
            if os.path.exists(self.parent_dir):
                shutil.rmtree(self.parent_dir)
            os.makedirs(self.parent_dir, mode=0o700)
            os.chmod(self.parent_dir, 0o700)
            scratch = os.path.abspath(os.path.join(self.parent_dir, "scratch.ext4"))
            open(scratch, "wb").close()
            for name in ("api.sock", "v.sock", "agent.sock"):
                self._sock_ok(os.path.join(self.parent_dir, name))
            deadline = time.monotonic() + SETUP_TIMEOUT_S
            proc = None
            relay = None
            try:
                self.birth = time.monotonic()
                proc, api = self._step("spawn", lambda: fcvm.spawn(self.a.fc_bin, self.parent_dir, deadline))

                def boot():
                    fcvm.api(api, "PUT", "/boot-source", {"kernel_image_path": "/dev/null"}, deadline)
                    fcvm.api(api, "PUT", "/drives/scratch", {"drive_id": "scratch", "path_on_host": scratch,
                                                             "is_root_device": False, "is_read_only": True}, deadline)
                    fcvm.api(api, "PUT", "/vsock", {"guest_cid": 3, "uds_path": "v.sock"}, deadline)
                    fcvm.api(api, "PUT", "/actions", {"action_type": "InstanceStart"}, deadline)

                self._step("boot", boot)

                def ready():
                    nonlocal relay
                    relay = Relay(os.path.join(self.parent_dir, "agent.sock"),
                                  os.path.join(self.parent_dir, "v.sock")).start()
                    self._answer(relay.listen_path, xe.guest_env(self.a.guest_user), deadline, "fork parent: ready")

                self._step("ready", ready)
                self._step("pause", lambda: fcvm.api(api, "PATCH", "/vm", {"state": "Paused"}, deadline))
                self._step("snapshot", lambda: fcvm.api(api, "PUT", "/snapshot/create", {
                    "snapshot_type": "Full", "snapshot_path": os.path.join(self.parent_dir, "vmstate"),
                    "mem_file_path": os.path.join(self.parent_dir, "mem")}, deadline))
            finally:
                if relay is not None:
                    relay.close()
                if proc is not None:
                    fcvm.kill(proc)

        def create_disk(self, slot):
            n = slot.spec.id
            d = self.slot_dir(slot)
            for name in ("api.sock", "v.sock", "agent.sock"):
                self._sock_ok(os.path.join(d, name))
            with self._slot_lock(n):
                with self.lock:
                    old = self.kids.get(n)
                    if old is not None and (old["relay"] is not None or old["proc"] is not None):
                        raise BootFailed(f"slot {n}: the previous child is not stopped")
                os.makedirs(d, exist_ok=True)
                os.chmod(d, 0o700)
                child_id = f"c{n}-{uuid.uuid4().hex}"
                with self.lock:
                    self.kids[n] = {"proc": None, "relay": None, "child_id": child_id, "stopping": False}
                r = self._helper("net-up", n)
                if r.returncode != 0:
                    raise BootFailed(f"slot {n}: net-up: {r.stderr.strip()}")

        def start_guest(self, slot):
            n = slot.spec.id
            d = self.slot_dir(slot)
            deadline = time.monotonic() + slot.profile.ready_timeout
            try:
                proc, api = fcvm.spawn(self.a.fc_bin, d, deadline,
                                       argv_prefix=[self.a.fork_helper, "spawn", str(n), d])
            except fcvm.FcError as e:
                raise BootFailed(f"slot {n}: spawn: {e}") from e
            self._keep(n, "proc", proc, fcvm.kill)
            try:
                fcvm.api(api, "PUT", "/snapshot/load", fcvm.load_body(
                    os.path.join(self.parent_dir, "vmstate"), os.path.join(self.parent_dir, "mem"),
                    os.path.join(d, "v.sock")), deadline)
            except fcvm.FcError as e:
                raise BootFailed(f"slot {n}: load: {e}") from e
            try:
                fcvm.api(api, "PATCH", "/vm", {"state": "Resumed"}, deadline)
            except fcvm.FcError as e:
                raise BootFailed(f"slot {n}: resume: {e}") from e

        def wait_ready(self, slot, deadline):
            n = slot.spec.id
            d = self.slot_dir(slot)
            relay = Relay(os.path.join(d, "agent.sock"), os.path.join(d, "v.sock")).start()
            self._keep(n, "relay", relay, Relay.close)
            return self._answer(relay.listen_path, self.guest_env(slot), deadline, f"slot {n}: ready")

        def agent_transport(self, slot, wait):
            n = slot.spec.id
            with self.lock:
                entry = self.kids.get(n)
                relay = entry and entry["relay"]
                child_id = entry and entry.get("child_id")
            if relay is None:
                return None
            if child_id is None:
                raise RuntimeError(f"slot {n}: no forked child is present")
            env = super().guest_env(slot)
            env.update(_lease_labels(n, child_id))
            t = xe.BrokerTransport(relay.listen_path, base_env=env)
            return t if t.ready(wait) else None

        def lease_env(self, slot):
            n = slot.spec.id
            with self.lock:
                entry = self.kids.get(n)
                child_id = entry and entry.get("child_id")
            if child_id is None:
                raise RuntimeError(f"slot {n}: no forked child is present")
            return _lease_labels(n, child_id)

        def guest_env(self, slot):
            env = super().guest_env(slot)
            env.update(self.lease_env(slot))
            return env

        def stop_guest(self, slot):
            n = slot.spec.id
            with self._slot_lock(n):
                with self.lock:
                    entry = self.kids.get(n)
                    if entry is None:
                        return "stopped"
                    entry["stopping"] = True
                    relay, proc = entry["relay"], entry["proc"]
                errors = []
                if relay is not None:
                    try:
                        relay.close()
                    except BaseException as e:
                        errors.append(("relay", e))
                    else:
                        with self.lock:
                            entry["relay"] = None
                if proc is not None:
                    try:
                        fcvm.kill(proc)
                    except BaseException as e:
                        errors.append(("process", e))
                    else:
                        with self.lock:
                            entry["proc"] = None
                if len(errors) == 1:
                    raise errors[0][1]
                if errors:
                    for _what, error in errors:
                        if not isinstance(error, Exception):
                            raise error
                    raise ForkStopError(n, errors)
            return "stopped"

        def destroy_disk(self, slot):
            n = slot.spec.id
            with self._slot_lock(n):
                with self.lock:
                    entry = self.kids.get(n)
                    pending = entry is not None and (entry["relay"] is not None or entry["proc"] is not None)
                if pending:
                    log.error("slot %d: stop cleanup is still pending: disk kept", n)
                    return False
                r = self._helper("net-down", n)
                try:
                    shutil.rmtree(self.slot_dir(slot))
                except FileNotFoundError:
                    pass
                with self.lock:
                    self.kids.pop(n, None)
                if r.returncode != 0:
                    log.error("slot %d: net-down: %s", n, r.stderr.strip())
                    return False
                return True

        def born_at(self, slot):
            return self.birth

        def alive(self, slot):
            with self.lock:
                entry = self.kids.get(slot.spec.id)
                proc = entry and entry["proc"]
            return proc is not None and proc.poll() is None

    _BACKENDS[base] = ForkPoolBackend
    return ForkPoolBackend
