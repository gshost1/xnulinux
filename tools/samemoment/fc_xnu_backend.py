# SPDX-License-Identifier: GPL-2.0-only
"""Firecracker backend for a same-moment guest system behind a guest exec hop."""

import math
import os
import shlex
import time

from backends import ExecResult, Guest, RunBroken
from fc_backend import FirecrackerBackend, _what


class FirecrackerXnuBackend(FirecrackerBackend):
    name = "firecracker-xnu"
    # The guest system boots after the carrier (about half a minute on bare metal, measured) and the helper is compiled in it.
    BOOT_TIMEOUT_S = 600
    HELPER = "/private/var/tmp/samemoment/samemoment-guestd"
    DIR = "/private/var/tmp/samemoment/dir"
    ROOT = "/private/var/tmp/samemoment/root"

    def __init__(self, *args, guestd_src=None, **kwargs):
        if guestd_src is None:
            guestd_src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guest", "samemoment-guestd.c")
        self.guestd_src = guestd_src
        if not os.path.isfile(self.guestd_src):
            raise ValueError(f"helper source not found: {self.guestd_src}")
        super().__init__(*args, **kwargs)
        for name in ("BOOT_TIMEOUT_S", "EXEC_TIMEOUT_S", "FREEZE_TIMEOUT_S", "RESTORE_TIMEOUT_S",
                     "FORK_TIMEOUT_S", "DISCARD_TIMEOUT_S"):
            setattr(self, name, math.ceil(getattr(type(self), name) * self.timeout_scale))

    def _check_image(self, meta):
        if "guest" not in meta:
            raise ValueError("image.json has no 'guest' key: this backend tests the guest system behind the carrier")
        guest = meta["guest"]
        if not isinstance(guest, dict):
            raise ValueError("image.json guest is not an object")
        for key in guest:
            if key not in ("start", "exec", "timeout_scale"):
                raise ValueError(f"image.json guest has unknown key {key!r}")
        for key in ("start", "exec"):
            value = guest.get(key)
            if (not isinstance(value, list) or not value
                    or any(not isinstance(part, str) for part in value)):
                raise ValueError(f"image.json guest.{key} must be a non-empty list of strings")
        scale = guest.get("timeout_scale", 1)
        if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not scale >= 1:
            raise ValueError("image.json guest.timeout_scale must be a number at least 1")
        self.guest_start = list(guest["start"])
        self.guest_exec = list(guest["exec"])
        self.timeout_scale = scale

    def _guest(self, vm):
        return Guest(self.HELPER, self.DIR, self.ROOT, handle=vm)

    def _left(self, deadline):
        return max(1, math.ceil(deadline - time.monotonic()))

    def _guest_exec(self, vm, argv, stdin, timeout_s):
        return self._agent_run(vm, [*self.guest_exec, shlex.join(argv)], stdin, timeout_s)

    def _ready(self, vm, deadline, op):
        total = deadline - time.monotonic()
        super()._ready(vm, deadline, op)
        if op == "boot":
            rc, out, err = self._agent_exec(vm, self.guest_start, b"", self._left(deadline))
            if rc != 0:
                raise RunBroken(f"{op}: guest start {shlex.join(self.guest_start)} rc {rc}: "
                                f"{err.decode(errors='replace')[-500:]}")
        probe = ["/usr/bin/true"] if op == "boot" else ["/bin/test", "-x", self.HELPER]
        last = ""
        while True:
            if vm.proc.poll() is not None:
                raise RunBroken(f"{op}: firecracker exited: {self._log_tail(vm.dir)}")
            if deadline - time.monotonic() <= 0:
                raise RunBroken(f"timeout: {op}: guest of {vm.name} did not answer {shlex.join(probe)} within "
                                f"{total:.0f} s: {last}")
            probe_limit = min(math.ceil(5 * self.timeout_scale), self._left(deadline))
            rc, _, err, _ = self._guest_exec(vm, probe, b"", probe_limit)
            if rc == 0:
                break
            last = err.decode(errors="replace")[-500:]
            time.sleep(0.01)
        if op == "boot":
            self._install(vm, deadline)

    def _install(self, vm, deadline):
        with open(self.guestd_src, "rb") as f:
            source = f.read()
        qhelper = shlex.quote(self.HELPER)
        script = (f"mkdir -p {shlex.quote(self.DIR)} {shlex.quote(self.ROOT)} && "
                  f"cat > {qhelper}.c && clang -O2 -o {qhelper} {qhelper}.c")
        rc, out, err, _ = self._guest_exec(vm, ["/bin/sh", "-c", script], source, self._left(deadline))
        if rc != 0:
            raise RunBroken(f"installing the helper: rc {rc}: {err.decode(errors='replace')[-500:]}")

    def usability(self, g):
        base = super().usability(g)
        if not base["ok"]:
            return base
        try:
            rc, _, err, _ = self._guest_exec(g.handle, ["/usr/bin/true"], b"", math.ceil(5 * self.timeout_scale))
        except (RunBroken, OSError) as e:
            return {"ok": False, "detail": str(e)}
        if rc == 0:
            return {"ok": True, "detail": base["detail"] + ", guest answers /usr/bin/true"}
        return {"ok": False, "detail": f"guest /usr/bin/true rc {rc}: {err.decode(errors='replace')[-500:]}"}

    def exec(self, g, argv, stdin=b""):
        vm = g.handle
        if vm.proc.poll() is not None:
            raise RunBroken(f"exec {_what(argv)}: firecracker exited: {self._log_tail(vm.dir)}")
        use = argv
        if vm.token_pending is not None:
            use = ["/usr/bin/env", f"SAMEMOMENT_TOKEN={vm.token_pending}", *argv]
        start = time.monotonic_ns()
        rc, out, err, timed_out = self._guest_exec(vm, use, stdin, self.EXEC_TIMEOUT_S)
        end = time.monotonic_ns()
        if timed_out:
            raise RunBroken(f"timeout: exec {_what(argv)}: guest hop did not answer within {self.EXEC_TIMEOUT_S} s")
        # From the hop, 126/127 mean its command is missing or not executable in the carrier, but by number they
        # cannot be told from the guest command's own 126/127, so they reach the driver as the helper's rc.
        if rc == 255:
            raise RunBroken(f"exec {_what(argv)}: guest hop failed: "
                            f"{err.decode(errors='replace')[-500:]}")
        vm.token_pending = None
        return ExecResult(rc, out, err, start, end)
