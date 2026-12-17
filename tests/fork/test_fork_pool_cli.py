# SPDX-License-Identifier: GPL-2.0-only
"""End-to-end warm-pool tests of --pool-backend fork against the fake Firecracker stand-ins."""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


v4 = load("xnu_runnerd_v4_test", os.path.join(SCRIPTS, "xnu-runnerd-v4-test.py"))
PoolProc = v4.PoolProc
run_ci = v4.run_ci
ci = v4.ci
tmpdir = v4.tmpdir
RUNNERD = os.path.join(SCRIPTS, "xnu-runnerd")
FAKE = os.path.join(HERE, "fake_firecracker.py")
HELPER = os.path.join(HERE, "fake_fork_helper.sh")


class ForkPoolProc(PoolProc):
    def __init__(self, tc, *args, profile_env=None, **kw):
        self.fx = tempfile.mkdtemp(prefix="smfx", dir="/tmp")
        tc.addCleanup(shutil.rmtree, self.fx, True)
        self.helper_dir = os.path.join(self.fx, "helper")
        self.image_dir = os.path.join(self.fx, "image")
        self.home = os.path.join(self.fx, "home")
        for path in (self.helper_dir, self.image_dir, self.home):
            os.makedirs(path)
        self.shm_dir = tempfile.mkdtemp(prefix="smfc", dir="/tmp")
        tc.addCleanup(shutil.rmtree, self.shm_dir, True)
        profile_file = os.path.join(self.fx, "profiles.json")
        with open(profile_file, "w") as f:
            json.dump({"profiles": {"headless": {"env": {"HOME": self.home, **(profile_env or {})}}}}, f)
        env = dict(kw.pop("env", {}) or {})
        env["FAKE_HELPER_STATE"] = self.helper_dir
        super().__init__(tc, *args, "--profile-file", profile_file,
                         "--pool-backend", "fork", "--fc-bin", FAKE, "--fork-helper", HELPER,
                         "--fork-image", self.image_dir, "--shm-dir", self.shm_dir, env=env, **kw)

    def marker(self, n=0):
        return os.path.join(self.helper_dir, f"net-{n}")

    def slot_dir(self, n=0):
        return os.path.join(self.shm_dir, f"xnu-runnerd-g{n}")


def set_depth(sock, profile, n):
    c = ci.Ctl(sock)
    try:
        c.call({"op": "depth", "profile": profile, "n": n})
    finally:
        c.close()


def fake_firecrackers_in(shm_dir):
    out = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(os.path.join("/proc", name, "cmdline"), "rb") as f:
                cmdline = f.read().decode(errors="replace")
        except (PermissionError, FileNotFoundError, ProcessLookupError):
            continue
        if FAKE in cmdline and shm_dir in cmdline:
            out.append(int(name))
    return out


class ForkPoolCli(unittest.TestCase):
    def assert_stopped_cleanly(self, pp):
        self.assertEqual(pp.stop(), 0, pp.log()[-2000:])
        self.assertEqual(fake_firecrackers_in(pp.shm_dir), [])

    def assert_child_id(self, child, slot):
        self.assertRegex(child, rf"\Ac{slot}-[0-9a-f]{{32}}\Z")

    def exec_labels(self, ctl, env=None):
        rc, out, err = ctl.capture('printf "%s|%s|%s\\n" "$XNU_CHILD_ID" "$XNU_HOST_IP" "$XNU_CI_SLOT"', env=env)
        self.assertEqual(rc, 0, err)
        return out.decode().strip().split("|")

    def lease_labels(self, lease):
        env = lease["env"]
        return [env["XNU_CHILD_ID"], env["XNU_HOST_IP"], env["XNU_CI_SLOT"]]

    def refusal(self, *extra, cwd=None, paths=None):
        d = tmpdir(self, "refuse")
        fx = tempfile.mkdtemp(prefix="smfx", dir="/tmp")
        self.addCleanup(shutil.rmtree, fx, True)
        helper = os.path.join(fx, "helper")
        image = os.path.join(fx, "image")
        os.makedirs(helper)
        os.makedirs(image)
        shm = tempfile.mkdtemp(prefix="smfc", dir="/tmp")
        self.addCleanup(shutil.rmtree, shm, True)
        cmd = [sys.executable, RUNNERD, "--mode", "pool", "--dry-run", "--golden", v4.golden(d), "--shm-dir", shm,
               "--log-dir", os.path.join(d, "logs"), "--telemetry-log", os.path.join(d, "t.jsonl"),
               "--cow-fallback-dir", os.path.join(d, "cowfb"), "--host-ncpu", "16", "--idle-poweroff-min", "0",
               "--layout", "1x3c", "--warm", "headless=1", "--pool-backend", "fork", "--fc-bin", FAKE,
               "--fork-helper", HELPER, "--fork-image", image, *extra]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=dict(v4.BASE_ENV,
                           FAKE_HELPER_STATE=helper), timeout=30, cwd=cwd)
        text = r.stdout.decode(errors="replace")
        self.assertEqual(r.returncode, 2, text)
        if paths is not None:
            paths.update(helper=helper, shm=shm)
        return text

    def test_fork_backend_is_refused_outside_pool_before_later_validation(self):
        d = tmpdir(self, "nonpool")
        job = os.path.join(d, "job.sh")
        with open(job, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(job, 0o755)
        lock = os.path.join(d, "lock")
        cmd = [sys.executable, RUNNERD, "--mode", "mock-queue", "--dry-run", "--job-script", job,
               "--golden", v4.golden(d), "--shm-dir", os.path.join(d, "shm"), "--log-dir", os.path.join(d, "logs"),
               "--telemetry-log", os.path.join(d, "t.jsonl"), "--lock-file", lock, "--pool-backend", "fork",
               "--guest-max-age", "10", "--guest-min-left", "10"]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=v4.BASE_ENV, timeout=30)
        text = r.stdout.decode(errors="replace")
        self.assertEqual(r.returncode, 2, text)
        self.assertIn("--pool-backend fork is only valid with --mode pool", text)
        self.assertNotIn("--guest-min-left 10 must be smaller", text)
        self.assertFalse(os.path.exists(lock))

    def test_reap_stale_is_refused_before_the_slot_reaper(self):
        d = tmpdir(self, "reap-lock")
        lock = os.path.join(d, "lock")
        text = self.refusal("--reap-stale", "--lock-file", lock)
        self.assertIn("--pool-backend fork: --reap-stale is not supported", text)
        self.assertIn("fork-specific cleanup is not implemented", text)
        self.assertFalse(os.path.exists(lock))

    def test_dry_run_fork_refuses_foreign_executables(self):
        d = tmpdir(self, "foreign")
        for flag, name in (("--fc-bin", "fake_firecracker.py"), ("--fork-helper", "fake_fork_helper.sh")):
            foreign = os.path.join(d, name)
            with open(foreign, "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(foreign, 0o755)
            with self.subTest(flag=flag):
                text = self.refusal(flag, foreign, "--recycle-after", "2")
                self.assertIn("must be the trusted test double", text)
                self.assertIn(os.path.join("tests", "fork", name), text)

    def test_dry_run_fork_refuses_symlinked_executables(self):
        d = tmpdir(self, "exec-link")
        for flag, target, name in (("--fc-bin", FAKE, "fc-link"), ("--fork-helper", HELPER, "helper-link")):
            link = os.path.join(d, name)
            os.symlink(target, link)
            with self.subTest(flag=flag):
                text = self.refusal(flag, link, "--recycle-after", "2")
                self.assertIn("must be the trusted test double", text)

    def test_trusted_fork_executables_do_not_depend_on_cwd(self):
        text = self.refusal("--recycle-after", "2", cwd=tmpdir(self, "cwd"))
        self.assertIn("--recycle-after", text)
        self.assertNotIn("must be the trusted test double", text)

    def test_recycle_after_refused(self):
        self.assertIn("--recycle-after", self.refusal("--recycle-after", "2"))

    def test_ram_scratch_refused(self):
        self.assertIn("--ram-scratch-mb", self.refusal("--ram-scratch-mb", "512"))

    def test_cache_options_refused_before_their_paths_are_read(self):
        d = tmpdir(self, "cache-refuse")
        lock = os.path.join(d, "lock")
        for flag in ("--cache-env", "--cache-mount-script"):
            with self.subTest(flag=flag):
                paths = {}
                missing = os.path.join(d, flag.lstrip("-") + ".missing")
                text = self.refusal(flag, missing, "--lock-file", lock, paths=paths)
                self.assertIn(f"--pool-backend fork: {flag} is not supported", text)
                self.assertNotIn("not readable", text)
                self.assertFalse(os.path.exists(lock))
                self.assertEqual(os.listdir(paths["shm"]), [])
                self.assertEqual(os.listdir(paths["helper"]), [])

    def test_cache_acquire_is_refused_before_consuming_a_slot(self):
        pp = ForkPoolProc(self, "--layout", "1x3c", "--warm", "headless=1", wait_warm=1)
        before = pp.status()
        c = pp.ctl()
        with self.assertRaises(ci.CtlError) as cm:
            c.acquire("headless", 30, cache=True)
        self.assertIn("cache is not available for forked children", str(cm.exception))
        st = pp.status()
        self.assertEqual(st["counts"].get("leases", 0), before["counts"].get("leases", 0))
        self.assertEqual([(s["state"], s["uses"]) for s in st["slots"]],
                         [(s["state"], s["uses"]) for s in before["slots"]])
        lease = c.acquire("headless", 30)
        self.assertEqual(lease["slot"], 0)
        c.release("ok")
        self.assert_stopped_cleanly(pp)

    def test_release_destroys_the_child_and_depth_one_boots_it_again(self):
        pp = ForkPoolProc(self, "--layout", "1x3c", "--warm", "headless=1", wait_warm=1)
        st = pp.status()
        self.assertEqual(st["backend"], "fork")
        boots = st["slots"][0]["boots"]
        resets = st["counts"].get("resets", 0)
        set_depth(pp.sock, "headless", 0)
        rc, out, err = run_ci(pp.sock, "run", "--", "sh", "-c", "echo $XNU_CHILD_ID; exit 7")
        self.assertEqual(rc, 7, err)
        first = out.strip()
        self.assert_child_id(first, 0)
        pp.wait_for(lambda s: s["counts"].get("resets", 0) > resets, timeout=10, what="the released child destroyed")
        self.assertFalse(os.path.exists(pp.slot_dir()))
        self.assertFalse(os.path.exists(pp.marker()))
        set_depth(pp.sock, "headless", 1)
        st = pp.wait_for(lambda s: s["slots"][0]["boots"] == boots + 1 and s["slots"][0]["state"] == "warm", timeout=10,
                         what="the slot booted again")
        self.assertEqual(st["backend"], "fork")
        rc, out, err = run_ci(pp.sock, "run", "--", "sh", "-c", "echo $XNU_CHILD_ID")
        self.assertEqual(rc, 0, err)
        second = out.strip()
        self.assert_child_id(second, 0)
        self.assertNotEqual(first, second)
        self.assert_stopped_cleanly(pp)

    def test_lease_env_and_every_exec_keep_the_same_child_labels(self):
        pp = ForkPoolProc(self, "--layout", "1x3c", "--warm", "headless=1", wait_warm=1)
        c = pp.ctl()
        lease = c.acquire("headless", 30)
        expected = self.lease_labels(lease)
        self.assertEqual(lease["slot"], 0)
        self.assert_child_id(expected[0], 0)
        self.assertEqual(expected[1:], ["192.168.77.1", "0"])
        self.assertEqual(self.exec_labels(c), expected)
        self.assertEqual(self.exec_labels(c), expected)
        c.release("ok")
        self.assert_stopped_cleanly(pp)

    def test_two_slots_have_distinct_child_ids_and_the_fork_host_address(self):
        pp = ForkPoolProc(self, "--layout", "2x3c", "--warm", "headless=2", wait_warm=2)
        ctls = [pp.ctl(), pp.ctl()]
        leases = [c.acquire("headless", 30) for c in ctls]
        self.assertEqual({lease["slot"] for lease in leases}, {0, 1})
        children = []
        for c, lease in zip(ctls, leases):
            slot = lease["slot"]
            expected = self.lease_labels(lease)
            self.assert_child_id(expected[0], slot)
            self.assertEqual(expected[1:], ["192.168.77.1", str(slot)])
            self.assertEqual(self.exec_labels(c), expected)
            children.append(expected[0])
        self.assertEqual(len(set(children)), 2)
        for c in ctls:
            c.release("ok")
        self.assert_stopped_cleanly(pp)

    def test_profile_and_exec_env_cannot_replace_the_lease_labels(self):
        profile_bad = {"XNU_CHILD_ID": "profile-child", "XNU_HOST_IP": "203.0.113.10", "XNU_CI_SLOT": "99"}
        pp = ForkPoolProc(self, "--layout", "1x3c", "--warm", "headless=1", wait_warm=1,
                          profile_env=profile_bad)
        c = pp.ctl()
        lease = c.acquire("headless", 30)
        expected = self.lease_labels(lease)
        exec_bad = {"XNU_CHILD_ID": "exec-child", "XNU_HOST_IP": "198.51.100.10", "XNU_CI_SLOT": "98"}
        self.assertEqual(self.exec_labels(c, env=exec_bad), expected)
        self.assertEqual(self.exec_labels(c), expected)
        c.release("ok")
        self.assert_stopped_cleanly(pp)

    def test_two_leases_get_different_child_processes_and_no_files(self):
        pp = ForkPoolProc(self, "--layout", "1x3c", "--warm", "headless=1", wait_warm=1)
        first = 'printf "%s\\n" "$PPID"; echo x > "/proc/$PPID/cwd/lease-marker"'
        rc, out, err = run_ci(pp.sock, "run", "--", "sh", "-c", first)
        self.assertEqual(rc, 0, err)
        first_pid = int(out.strip())
        second = 'test ! -e "/proc/$PPID/cwd/lease-marker" && printf "%s\\n" "$PPID"'
        rc, out, err = run_ci(pp.sock, "run", "--", "sh", "-c", second)
        self.assertEqual(rc, 0, err)
        second_pid = int(out.strip())
        self.assertNotEqual(first_pid, second_pid)
        self.assert_stopped_cleanly(pp)

    def test_workspace_is_refused_without_breaking_the_lease(self):
        pp = ForkPoolProc(self, "--layout", "1x3c", "--warm", "headless=1", wait_warm=1)
        rc, out, err = run_ci(pp.sock, "run", "--workspace", "--", "true")
        self.assertEqual(rc, 3, (rc, out, err))
        self.assertIn("workspace is not available for forked children", err)
        c = pp.ctl()
        c.acquire("headless", 30)
        with self.assertRaises(ci.CtlError) as cm:
            c.exec("true", workspace=True)
        self.assertIn("workspace is not available for forked children", str(cm.exception))
        rc, why, _ = c.exec("true")
        self.assertEqual((rc, why), (0, None))
        c.release("ok")
        self.assert_stopped_cleanly(pp)


if __name__ == "__main__":
    unittest.main()
