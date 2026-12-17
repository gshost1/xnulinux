#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Regression tests for xnu-runnerd's control-socket and reflink probe path handling.

These tests use fresh private fixture directories only. The control socket under test is bound but
never listened on: the socket object's listen method is a test double and the accept loop exits at once.
"""

import importlib.machinery
import importlib.util
import os
import shutil
import socket
import stat
import sys
import tempfile
import types
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.realpath(__file__))
RUNNERD = os.path.join(HERE, "xnu-runnerd")
sys.dont_write_bytecode = True


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


rd = load("xnu_runnerd_paths", RUNNERD)
REAL_SOCKET = socket.socket
REAL_OS_OPEN = os.open


def tmpdir(tc, name="paths"):
    d = tempfile.mkdtemp(prefix=f"xnu-paths-{name}-")
    tc.addCleanup(shutil.rmtree, d, True)
    return d


class Pool:
    def touch(self):
        pass


class NonListeningUnixSocket:
    """A real bound AF_UNIX socket whose listen() is deliberately not performed."""

    def __init__(self, family, type_, proto):
        self.real = REAL_SOCKET(family, type_, proto)
        self.listen_called = False

    def bind(self, path):
        return self.real.bind(path)

    def listen(self, backlog):
        self.listen_called = True
        return None

    def settimeout(self, timeout):
        return self.real.settimeout(timeout)

    def close(self):
        return self.real.close()

    def fileno(self):
        return self.real.fileno()


class PathsTest(unittest.TestCase):
    def nonlistening(self):
        def factory(family=-1, type=-1, proto=-1, fileno=None):
            if fileno is None and family == socket.AF_UNIX:
                return NonListeningUnixSocket(family, type, proto)
            return REAL_SOCKET(family, type, proto, fileno=fileno)

        return unittest.mock.patch.object(rd.socket, "socket", factory)

    def server(self, path):
        srv = rd.CtlServer(path, Pool())
        srv.accept_loop = lambda *args: None
        return srv

    def start(self, path):
        srv = self.server(path)
        with self.nonlistening():
            srv.start()
        self.addCleanup(srv.close)
        return srv

    def assert_mode(self, path, mode):
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), mode)

    def test_reflink_probe_uses_anonymous_files_and_preserves_predictable_names(self):
        d = tmpdir(self, "reflink")
        victim_a = os.path.join(d, f".xnu-runnerd-reflink-{os.getpid()}-a")
        victim_b = victim_a[:-1] + "b"
        with open(victim_a, "wb") as f:
            f.write(b"keep-a")
        os.symlink("missing-target", victim_b)
        calls = []

        def fake_ioctl(fd, request, arg):
            calls.append((fd, request, arg))
            return 0

        with unittest.mock.patch.object(rd.fcntl, "ioctl", fake_ioctl):
            self.assertTrue(rd.reflink_supported(d))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], rd.FICLONE)
        with open(victim_a, "rb") as f:
            self.assertEqual(f.read(), b"keep-a")
        self.assertTrue(os.path.islink(victim_b))
        self.assertEqual(sorted(os.listdir(d)), sorted([os.path.basename(victim_a), os.path.basename(victim_b)]))

    def test_reflink_probe_ioctl_failure_leaves_no_entries(self):
        d = tmpdir(self, "reflink-ioctl")
        with unittest.mock.patch.object(rd.fcntl, "ioctl", side_effect=OSError("no clone")):
            self.assertFalse(rd.reflink_supported(d))
        self.assertEqual(os.listdir(d), [])

    def test_reflink_probe_second_create_failure_leaves_no_entries(self):
        d = tmpdir(self, "reflink-create")
        calls = []

        def sometimes_fails(path, flags, *args, **kwargs):
            if flags & rd.os.O_TMPFILE:
                calls.append(1)
                if len(calls) == 2:
                    raise OSError("second create failed")
            return REAL_OS_OPEN(path, flags, *args, **kwargs)

        with unittest.mock.patch.object(rd.os, "open", sometimes_fails), \
                unittest.mock.patch.object(rd.fcntl, "ioctl", return_value=0):
            self.assertFalse(rd.reflink_supported(d))
        self.assertEqual(calls, [1, 1])
        self.assertEqual(os.listdir(d), [])

    def test_control_socket_refuses_every_existing_leaf_type_and_preserves_it(self):
        for kind in ("regular", "symlink", "dangling", "directory", "fifo", "live-socket", "stale-socket"):
            with self.subTest(kind=kind):
                d = tmpdir(self, "exists")
                path = os.path.join(d, "ctl.sock")
                kept_open = None
                if kind == "regular":
                    with open(path, "wb") as f:
                        f.write(b"keep")
                elif kind == "symlink":
                    target = os.path.join(d, "target")
                    with open(target, "wb") as f:
                        f.write(b"target")
                    os.symlink(target, path)
                elif kind == "dangling":
                    os.symlink(os.path.join(d, "missing"), path)
                elif kind == "directory":
                    os.mkdir(path)
                elif kind == "fifo":
                    os.mkfifo(path)
                else:
                    kept_open = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    kept_open.bind(path)
                    if kind == "stale-socket":
                        kept_open.close()
                        kept_open = None
                before = os.lstat(path)
                srv = self.server(path)
                with self.nonlistening():
                    with self.assertRaises(Exception):
                        srv.start()
                srv.close()
                srv.close()
                after = os.lstat(path)
                self.assertEqual((after.st_dev, after.st_ino, stat.S_IFMT(after.st_mode)),
                                 (before.st_dev, before.st_ino, stat.S_IFMT(before.st_mode)))
                if kind == "regular":
                    with open(path, "rb") as f:
                        self.assertEqual(f.read(), b"keep")
                if kept_open is not None:
                    kept_open.close()

    def test_control_socket_restart_conflict_preserves_first_socket(self):
        d = tmpdir(self, "restart")
        path = os.path.join(d, "ctl.sock")
        first = self.start(path)
        first_id = os.lstat(path)
        second = self.server(path)
        with self.nonlistening():
            with self.assertRaises(Exception):
                second.start()
        second.close()
        after = os.lstat(path)
        self.assertEqual((after.st_dev, after.st_ino), (first_id.st_dev, first_id.st_ino))
        first.close()
        self.assertFalse(os.path.lexists(path))

    def test_control_socket_success_is_at_client_path_mode_0600_and_close_is_idempotent(self):
        d = tmpdir(self, "success")
        path = os.path.join(d, "ctl.sock")
        srv = self.start(path)
        st = os.lstat(path)
        self.assertTrue(stat.S_ISSOCK(st.st_mode))
        self.assert_mode(path, 0o600)
        srv.close()
        self.assertFalse(os.path.lexists(path))
        srv.close()

    def test_control_socket_missing_parent_is_created_privately(self):
        d = tmpdir(self, "mkparent")
        parent = os.path.join(d, "run")
        path = os.path.join(parent, "ctl.sock")
        srv = self.start(path)
        self.assertTrue(stat.S_ISDIR(os.lstat(parent).st_mode))
        self.assertFalse(stat.S_IMODE(os.lstat(parent).st_mode) & 0o027)
        self.assertTrue(stat.S_ISSOCK(os.lstat(path).st_mode))
        srv.close()

    def test_control_socket_owned_nonwritable_parent_is_accepted(self):
        d = tmpdir(self, "legit-parent")
        parent = os.path.join(d, "run")
        os.mkdir(parent, 0o755)
        os.chmod(parent, 0o755)
        path = os.path.join(parent, "ctl.sock")
        srv = self.start(path)
        self.assertTrue(stat.S_ISSOCK(os.lstat(path).st_mode))
        srv.close()
        self.assertFalse(os.path.lexists(path))


    def test_control_socket_rejects_symlink_parents_without_using_target(self):
        d = tmpdir(self, "symlink-parent")
        real = os.path.join(d, "real")
        os.mkdir(real)
        for name in ("final-link",):
            link = os.path.join(d, name)
            os.symlink(real, link)
            srv = self.server(os.path.join(link, "ctl.sock"))
            with self.nonlistening():
                with self.assertRaises(Exception):
                    srv.start()
            srv.close()
            self.assertFalse(os.path.exists(os.path.join(real, "ctl.sock")))

        base = os.path.join(d, "base")
        os.mkdir(base)
        middle = os.path.join(base, "middle")
        os.mkdir(middle)
        linked = os.path.join(base, "linked")
        os.symlink(middle, linked)
        srv = self.server(os.path.join(linked, "run", "ctl.sock"))
        with self.nonlistening():
            with self.assertRaises(Exception):
                srv.start()
        srv.close()
        self.assertFalse(os.path.exists(os.path.join(middle, "run")))

    def test_control_socket_rejects_group_or_world_writable_final_parent(self):
        for mode in (0o770, 0o777, 0o707):
            with self.subTest(mode=oct(mode)):
                d = tmpdir(self, "writable-parent")
                parent = os.path.join(d, "run")
                os.mkdir(parent, mode)
                os.chmod(parent, mode)
                path = os.path.join(parent, "ctl.sock")
                srv = self.server(path)
                with self.nonlistening():
                    with self.assertRaises(Exception):
                        srv.start()
                srv.close()
                self.assertFalse(os.path.lexists(path))

    def test_control_socket_sticky_world_writable_intermediate_rules(self):
        d = tmpdir(self, "sticky-rules")
        os.chmod(d, 0o1777)
        rd.CtlServer._trusted_dir(os.stat(d), "fixture", final=False)
        with self.assertRaises(rd.FatalError):
            rd.CtlServer._trusted_dir(os.stat(d), "fixture", final=True)
        os.chmod(d, 0o0777)
        with self.assertRaises(rd.FatalError):
            rd.CtlServer._trusted_dir(os.stat(d), "fixture", final=False)

    def test_control_socket_close_preserves_replacements(self):
        for kind in ("regular", "symlink", "other-socket"):
            with self.subTest(kind=kind):
                d = tmpdir(self, "replace")
                path = os.path.join(d, "ctl.sock")
                srv = self.start(path)
                original = os.lstat(path)
                os.unlink(path)
                replacement_socket = None
                if kind == "regular":
                    with open(path, "wb") as f:
                        f.write(b"replacement")
                elif kind == "symlink":
                    os.symlink(os.path.join(d, "elsewhere"), path)
                else:
                    replacement_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    replacement_socket.bind(path)
                replacement = os.lstat(path)
                self.assertNotEqual((replacement.st_dev, replacement.st_ino), (original.st_dev, original.st_ino))
                srv.close()
                srv.close()
                self.assertTrue(os.path.lexists(path))
                after = os.lstat(path)
                self.assertEqual((after.st_dev, after.st_ino), (replacement.st_dev, replacement.st_ino))
                if replacement_socket is not None:
                    replacement_socket.close()

    def test_control_socket_close_preserves_replacement_in_recreated_parent(self):
        root = tmpdir(self, "replaced-parent")
        parent = os.path.join(root, "run")
        os.mkdir(parent)
        os.chmod(parent, 0o750)
        path = os.path.join(parent, "ctl.sock")
        srv = self.start(path)
        os.rename(parent, os.path.join(root, "renamed"))
        os.mkdir(parent)
        with open(path, "wb") as f:
            f.write(b"replacement")
        replacement = os.lstat(path)
        srv.close()
        srv.close()
        self.assertTrue(os.path.lexists(path))
        after = os.lstat(path)
        self.assertEqual((after.st_dev, after.st_ino), (replacement.st_dev, replacement.st_ino))
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"replacement")

    def test_control_socket_close_does_not_remove_renamed_leaf(self):
        d = tmpdir(self, "renamed-leaf")
        path = os.path.join(d, "ctl.sock")
        renamed = os.path.join(d, "renamed.sock")
        srv = self.start(path)
        os.rename(path, renamed)
        srv.close()
        self.assertTrue(os.path.lexists(renamed))

    def test_control_socket_close_tolerates_missing_leaf(self):
        d = tmpdir(self, "missing-leaf")
        path = os.path.join(d, "ctl.sock")
        srv = self.start(path)
        os.unlink(path)
        srv.close()
        srv.close()
        self.assertFalse(os.path.lexists(path))

    def test_control_socket_listen_failure_cleans_only_the_socket_it_created(self):
        d = tmpdir(self, "partial")
        path = os.path.join(d, "ctl.sock")
        class FailingListen(NonListeningUnixSocket):
            def listen(self, backlog):
                raise OSError("listen failed")

        def factory(family=-1, type=-1, proto=-1, fileno=None):
            if fileno is None and family == socket.AF_UNIX:
                return FailingListen(family, type, proto)
            return REAL_SOCKET(family, type, proto, fileno=fileno)

        srv = self.server(path)
        with unittest.mock.patch.object(rd.socket, "socket", factory):
            with self.assertRaises(OSError):
                srv.start()
        srv.close()
        self.assertFalse(os.path.lexists(path))

    def test_control_socket_thread_start_failure_cleans_the_socket_it_created(self):
        d = tmpdir(self, "thread-partial")
        path = os.path.join(d, "ctl.sock")

        def no_thread(*args, **kwargs):
            raise RuntimeError("thread start failed")

        srv = self.server(path)
        with self.nonlistening(), unittest.mock.patch.object(rd.threading, "Thread", no_thread):
            with self.assertRaises(RuntimeError):
                srv.start()
        srv.close()
        self.assertFalse(os.path.lexists(path))

    def test_control_socket_close_before_start_and_after_failed_start_is_safe(self):
        d = tmpdir(self, "never-started")
        path = os.path.join(d, "ctl.sock")
        srv = self.server(path)
        srv.close()
        srv.close()
        with open(path, "wb") as f:
            f.write(b"keep")
        with self.nonlistening():
            with self.assertRaises(Exception):
                srv.start()
        srv.close()
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"keep")

    def test_control_socket_too_long_client_path_is_refused(self):
        d = tmpdir(self, "long")
        leaf = "s" * 120
        path = os.path.join(d, leaf)
        srv = self.server(path)
        with self.nonlistening():
            with self.assertRaises(Exception):
                srv.start()
        srv.close()
        self.assertFalse(os.path.lexists(path))

    def test_run_pool_control_socket_preflight_refusal_precedes_backend_setup(self):
        d = tmpdir(self, "runpool")
        golden = os.path.join(d, "golden")
        os.mkdir(golden)
        img = os.path.join(golden, "mac.img")
        with open(img, "wb") as f:
            f.write(b"img")
        os.chmod(img, 0o444)
        profile = types.SimpleNamespace(name="headless", golden=golden, golden_img=img, ram_mb=1024)
        calls = []

        class Backend:
            def __init__(self, a, specs, cow):
                calls.append("backend-init")

            def setup(self, profiles):
                calls.append("backend-setup")
            def shutdown(self, slots):
                calls.append("backend-shutdown")

        class Ctl:
            def __init__(self, path, pool):
                calls.append("ctl-init")

            def preflight(self):
                calls.append("ctl-preflight")
                raise rd.FatalError("unsafe control socket")

            def close(self):
                calls.append("ctl-close")

        class FakePool:
            def __init__(self, *args):
                calls.append("pool-init")
                self.slots = []

            def busy(self):
                return False

        spec = types.SimpleNamespace(id=0, cpuset="1-3")
        a = types.SimpleNamespace(host_ncpu=8, layout="1x3c", host_cpus=None, min_host_cpus=2, warm_spec={"headless": 1},
                                  carve_mb=None, carve_block_mb=32, run_dir=os.path.join(d, "run"), chan_template=None,
                                  dry_run=True, shm_dir=os.path.join(d, "shm"), cow_backend="auto", pool_backend="slot",
                                  cow_fallback_dir=os.path.join(d, "cow"), cow_budget=1, shm_reserve=0,
                                  allow_golden_secrets=True, allow_writable_golden=False, ctl_socket=os.path.join(d, "ctl.sock"),
                                  forensics_dir=os.path.join(d, "forensics"), stream_url_cmd=None, idle_poweroff_min=0,
                                  poweroff_cmd=None, allow_repo=[], allow_forks=False, allow_event=[], github_repo=None)
        with unittest.mock.patch.object(rd, "plan_slots", return_value=([spec], [0], 1)), \
                unittest.mock.patch.object(rd, "choose_cow_backend", return_value={"backend": "shm", "dir": d, "reason": "test"}), \
                unittest.mock.patch.object(rd, "scan_golden_dir", return_value=[]), \
                unittest.mock.patch.object(rd, "DryPoolBackend", Backend), \
                unittest.mock.patch.object(rd, "Pool", FakePool), \
                unittest.mock.patch.object(rd, "CtlServer", Ctl):
            with self.assertRaises(rd.FatalError):
                rd.run_pool(a, {"headless": profile})
        self.assertIn("ctl-preflight", calls)
        self.assertNotIn("backend-setup", calls)

    def test_run_pool_control_start_failure_after_backend_setup_shuts_backend_down(self):
        d = tmpdir(self, "runpool-cleanup")
        golden = os.path.join(d, "golden")
        os.mkdir(golden)
        img = os.path.join(golden, "mac.img")
        with open(img, "wb") as f:
            f.write(b"img")
        os.chmod(img, 0o444)
        profile = types.SimpleNamespace(name="headless", golden=golden, golden_img=img, ram_mb=1024)
        calls = []

        class Backend:
            def __init__(self, a, specs, cow):
                calls.append("backend-init")

            def setup(self, profiles):
                calls.append("backend-setup")
            def shutdown(self, slots):
                calls.append("backend-shutdown")

        class Ctl:
            def __init__(self, path, pool):
                calls.append("ctl-init")

            def preflight(self):
                calls.append("ctl-preflight")

            def start(self):
                calls.append("ctl-start")
                raise rd.FatalError("bind refused")

            def close(self):
                calls.append("ctl-close")

        class FakePool:
            def __init__(self, *args):
                calls.append("pool-init")
                self.slots = []

            def busy(self):
                return False

        spec = types.SimpleNamespace(id=0, cpuset="1-3")
        a = types.SimpleNamespace(host_ncpu=8, layout="1x3c", host_cpus=None, min_host_cpus=2, warm_spec={"headless": 1},
                                  carve_mb=None, carve_block_mb=32, run_dir=os.path.join(d, "run"), chan_template=None,
                                  dry_run=True, shm_dir=os.path.join(d, "shm"), cow_backend="auto", pool_backend="slot",
                                  cow_fallback_dir=os.path.join(d, "cow"), cow_budget=1, shm_reserve=0,
                                  allow_golden_secrets=True, allow_writable_golden=False, ctl_socket=os.path.join(d, "ctl.sock"),
                                  forensics_dir=os.path.join(d, "forensics"), stream_url_cmd=None, idle_poweroff_min=0,
                                  poweroff_cmd=None, allow_repo=[], allow_forks=False, allow_event=[], github_repo=None)
        with unittest.mock.patch.object(rd, "plan_slots", return_value=([spec], [0], 1)), \
                unittest.mock.patch.object(rd, "choose_cow_backend", return_value={"backend": "shm", "dir": d, "reason": "test"}), \
                unittest.mock.patch.object(rd, "scan_golden_dir", return_value=[]), \
                unittest.mock.patch.object(rd, "DryPoolBackend", Backend), \
                unittest.mock.patch.object(rd, "Pool", FakePool), \
                unittest.mock.patch.object(rd, "CtlServer", Ctl):
            with self.assertRaises(rd.FatalError):
                rd.run_pool(a, {"headless": profile})
        self.assertEqual(calls, ["backend-init", "pool-init", "ctl-init", "ctl-preflight", "backend-setup",
                                 "ctl-start", "ctl-close", "backend-shutdown"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
