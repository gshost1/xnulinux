<!-- SPDX-License-Identifier: GPL-2.0-only -->
# Working on the same-moment test

`tools/samemoment/` is the host driver of the same-moment test: it checkpoints a guest, mutates it, restores it and
judges eight continuity assertions through the guest helper's contract. `tests/fork/` has the laptop tests.

- A control that passes is a broken test: controls exist to FAIL on their named assertions, never to be made green.
- No assertion may be weakened to make a backend pass. If an honest backend fails another row, report that row.
- The driver holds a recorded frozen interval (`--frozen-ms`, default 1000) between freeze and restore; A4 and A5
  judge the guest clock against it. Below 100 ms A4 and A5 are NOT EVALUATED, never PASS.
- `--a8-min-delta-ms` (`run(a8_min_delta_ns=)`, default 0) makes A8's p95 check also need that much absolute
  slowdown. Real backends keep 0. The stand-in tests do not use a floor: they fix the exec durations A8 judges
  (`fix_exec_durations` patches `_exec_samples` with a backend view), because their wall-clock exec times measure the
  laptop's scheduler, which they do not control.
- Control FAIL sets come from `Control.expected_fails()` and the backend's `restart_reboots`: a non-rebooting restart
  makes a and a2 fail A1, A2, A4 and A5; a rebooting restart adds A6; b always fails A1, A2, A4, A5 and A6; c fails
  A1, A3, A4 and A5.
- On `LocalBackend`, A6 can catch a replay only through the test boot-id file.
- In `--expect-fail` mode a NOT EVALUATED row is accepted only with a declared `reason` (`heartbeat-off`, `host-noisy`,
  `usability-hook-absent`, `frozen-interval-below-tolerance`, an enumerated field, never parsed from `detail`);
  NOT EVALUATED for missing data exits 1, because a control without data proves nothing.
- Run the tests with `python3 -m unittest discover -s tests/fork -v`.
- Backends declare `freeze_leaves_parent`; the driver resumes a paused parent before the mutation because without the
  mutation nothing is proven, and `gone` is therefore RUN BROKEN. The driver frees every snapshot it took.
- `restore` and `fork` return only when exec reaches the guest: the driver's ready probe relies on that boundary.
- The Firecracker backend configures rootfs and scratch by relative path because snapshot load cannot override drives
  and each Firecracker resolves them in its own cwd; the read-only `drives` of `image.json` are absolute paths, so every
  child opens the same file. It refuses an `image.json` with `guest`: that image needs `--backend firecracker-xnu`,
  so its inner system is not reported as tested; API and vsock paths must stay below the 100-byte Unix-socket limit.
  Its restart reboots, so controls a and a2 also fail A6. Laptop tests use `tests/fork/fake_firecracker.py`.
- `sm-agent --relay VPORT PATH` copies vsock port VPORT to the Unix socket PATH byte for byte (`--relay-unix
  LISTEN_PATH PATH` is the laptop-test form), because the host reaches a microVM only through Firecracker's vsock
  socket. Port 5002 is the xnu-exec-v1 broker relay, and `tests/fork/fake_firecracker.py` answers it with one
  `xnu_exec_client.MockBroker` per VM.
- `--backend firecracker-xnu` (`fc_xnu_backend.py`) tests the system behind the carrier Linux of such an image. Every
  helper call goes through the image's own `guest.exec` argv because only the image knows how its carrier reaches the
  guest. Ready means the guest answered `/usr/bin/true` after boot and `/bin/test -x <helper>` in a restored or
  forked child, because the helper exists only in the guest and a hop that ran its argument in the carrier would
  otherwise look ready; `usability` means the guest answered `/usr/bin/true`. Neither is the carrier's ping: the
  carrier answers while the guest is dead. rc 255 from the hop means the hop failed (ssh's convention), so it is RUN
  BROKEN, never a helper result; an agent timeout of the hop is RUN BROKEN too. The helper is compiled in the guest
  after every boot, restarts included, from the driver's `--guestd` source, so a run never judges a binary it did not
  build. `guest.timeout_scale` exists for emulated hosts, where one hop takes longer than the 5 s probe limit; it
  scales the backend's timeouts and that limit. Laptop tests use the `/fake/guest-*` commands of
  `tests/fork/fake_firecracker.py`.
- The tart backend freezes by suspend, clone and resume because resuming consumes `state.vzvmsave`: the clone is the
  snapshot, and restore clones it again. fork of more than one copy is NOT IMPLEMENTED because copies share the saved
  MAC and `tart run` regenerates a colliding MAC by deleting the saved state.
- The tart backend stops or deletes only VMs named `sm-<run id>-`; every other tart VM is foreign. Its restart reboots,
  so controls a and a2 also fail A6. Laptop tests use `tests/fork/fake_tart.py`.
- `--tart-exec agent` needs the Tart Guest Agent, which the `*-vanilla` images do not have: use `ssh` with them.
- On macOS A7 runs unpinned: the heartbeat CPUs are slots, not CPUs, so a beat can move off a stalled CPU and a
  single-CPU stall can go unseen.
- Virtualization.framework gives each VM private memory: there is no shared memory between copies.
- `tools/samemoment/tart_backend.py` runs on macOS; nothing Linux-only may enter that path, and it must import on
  Python 3.9 (macOS's `/usr/bin/python3`): keep `from __future__ import annotations` in it and in `backends.py`.
- The tart backend stops and deletes the parent and clones the snapshot in `hold`, after its own `freeze`, because the
  driver's child-ready clock starts at `restore`: that number is then `tart run` to the first exec answer, the part
  Apple's restore costs. `timings.jsonl` keeps the split (`discard_ns`, `clone_ns`, `run_spawn_ns`, `run_to_exec_ns`).
- The Firecracker backends' child-ready time includes the parent's teardown and the child's disk preparation, which tart
  does in `hold`; `timings.jsonl` in the work directory (and `backend.timings`, because `close` removes that directory)
  has the split, so compare `spawn_ns + load_ns + resume_ns + ready_ns` (the VMM's start to the first answer) with
  tart's `run_to_exec_ns` (which starts at `tart run` and already contains `run_spawn_ns`), not the two totals.
