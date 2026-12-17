<!-- SPDX-License-Identifier: GPL-2.0-only -->
# Working on tools/agent

`xnu-broker` (the Linux host) and `xnu-agentd` (the hosted system) run the host's commands in the hosted system over
the byte channel, in the frames of xnu-exec-v1. The protocol is written down once, at the top of `xnu_exec.h`; what the
two ends share of it is `xnu_exec.c`. `docs/agent.md` is the manual.

- **The host is anybody's.** The broker's socket is the whole interface to whatever runs the host: nothing here names
  or assumes a platform, an orchestrator or a control plane, and a frame carries nothing that only one of them would
  set. A host's own client of the socket lives in that host's project. The parts another project compiles against
  (`xnu_exec.h`, `xnu_exec.c`, `chan_dev.c`) are MIT for that reason; the programs are GPL-2.0-only.
- **A change to a frame is a change to the protocol.** Both ends refuse a HELLO of another `XE_VERSION`, and a frame
  that breaks the rules ends the stream it came on, so a new type, flag or field needs a new version, and the comment
  in `xnu_exec.h` and `docs/agent.md` changed with it.
- **Nothing blocks.** Each program is one thread around one wait (`xe_ev_*`: epoll on Linux, select elsewhere; the
  hosted system's channel device does not work with poll). A descriptor is read or written only when the wait said it
  is ready: the channel's device answers a write with EPIPE, not EAGAIN, while its other end is not there. What must
  take time is a child's to do: the workspace's helper is one that is waited for like a command, and a command's own
  way to its directory and its program (a file server may not answer) is its child's after the fork, reported on a
  pipe the wait watches. A forked child lets go of everything of the agent's before anything that can wait: the
  channel's device has one opener, and a child that still had it would keep the agent from opening it again.
- **A command's child is waited for at its session's end, not when it ends.** `reap` only sees that it has ended
  (`waitid` with `WNOWAIT`); the wait is `sess_exit`'s or `sess_free`'s. Until then the kernel gives its number to no
  other process, and that number is the process group the session's signals go to, also for what the command left
  running. A `waitpid(-1)` anywhere in the agent would let a later signal of the session reach a stranger's group.
- **A receiver always has room.** Every stream of every session has a window of `XE_WINDOW` bytes on each hop, and
  credit goes back only for bytes that were passed on. Keep it that way when adding a stream or a hop: it is what lets
  one command's output wait without holding the channel, and what keeps a control frame at most one DATA frame away.
- **The channel's end is closed and opened again.** An end that reads the end of the stream, cannot write, or reads
  what is no frame closes its device and opens it again; every session it had is over. The HELLO's epochs then tell
  each end that the other one is new. Do not try to carry a session across.
- **`xnu-mount-workspace` takes nothing from its caller**: no argument, no environment, no path. It is the one thing
  the hosted system's user may run as root, so every input it has is a file only root can write, and it is checked
  before it is used.
- **Tests** (`test/run.sh`, on Linux and on a Mac, both with the sanitizers): the programs are built as they are except
  for `xe_chan_open`, which `test/chan_sock.c` replaces at link time with a connection to a socket of the test's, and
  for what the tests cannot use or bring about as it is, which they stand in for at compile time
  (`test/agentd_test.h`, `test/mount_test.h`: fixed paths, an exec that waits, what is mounted and its unmount).
  The programs have no option, variable or code path that exists for a test, and a new one is not the way to make
  something testable: put the seam where the test can replace a function or a path, as there. The checks that time a
  control frame (under 100 ms next to a flood) are the protocol's promise; if one fails on a loaded machine, find what
  held the frame, do not raise the number.
