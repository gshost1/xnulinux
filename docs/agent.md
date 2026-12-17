<!-- SPDX-License-Identifier: GPL-2.0-only -->
# Running commands in the hosted system

A process on the Linux host runs commands in the hosted system through two programs, one on each side of the byte
channel (`/dev/xnu-chan1` on the host, `/dev/xnuchan1` in the hosted system):

```
 a client ── /run/xnulinux/agent.sock ── xnu-broker ── /dev/xnu-chan1 ═ /dev/xnuchan1 ── xnu-agentd ── the command
            (one connection, one command)   (root, Linux)                               (uid 501, in its launchd session)
```

- `xnu-agentd` (`tools/agent/xnu-agentd.c`) is a launchd job of the hosted system's user. It runs each command as its
  own child, in a process group of its own, with pipes or a terminal, and says how it ended. A command does not
  outlive what asked for it: the agent ends its commands when the host's end of the channel goes away, and when it is
  itself told to end.
- `xnu-broker` (`tools/agent/xnu-broker.c`) has the host's end of the channel and gives it to the host's processes
  through a socket only its user can open (mode 0600). Many clients' commands share the channel.
- They speak xnu-exec-v1. The frames, and every rule of the protocol, are at the top of `tools/agent/xnu_exec.h`; a
  client of the socket speaks the same frames with session number 0.

Nothing here depends on what runs the host: the socket is the interface, and a host's own client of it (one that gives
commands to remote users, say) belongs to that host's project.

## On the host

```
make -C tools/agent                       # xnu-broker
sudo tools/agent/xnu-broker &             # any time after fki is loaded; it waits for the hosted system's agent
sudo tools/agent/xnu-broker --wait-ready  # returns when the agent has said HELLO: the hosted system takes commands
```

With several hosted systems (`scripts/xnulinux-boot.sh --slot N`, fki's guest slots), slot N's channel is
`/dev/xnu-gN-chan1` (slot 0's has both names) and each has a broker of its own: `xnu-broker --chan /dev/xnu-gN-chan1
--socket PATH`. `scripts/xnu-runnerd --mode pool` starts and stops them with its slots.

A client connects, waits for the broker's HELLO, and sends one START: the arguments (argv[0] is the program's path),
the whole environment, a working directory, optionally a terminal and its size, a time limit, and whether the
workspace is to be mounted first. It sends the command's stdin as DATA and gets its stdout and stderr as DATA, each
stream in frames of 16 KiB at most and within a window of 64 KiB that the receiver reopens with CREDIT as it passes
the bytes on; it can send SIGNAL and WINCH at any time. Integers are little-endian. The session's last frame is EXIT,
with one of five ends:

| EXIT | value | |
|---|---|---|
| Exited | the exit status | the command ran and exited |
| Signaled | the signal, as the hosted system numbers it | a signal ended it |
| SpawnErrno | the hosted system's errno | it was not started: the program or the directory (ENOENT, EACCES, ENOTDIR ...), or the workspace could not be mounted (the helper's exit status) |
| TimedOut | 0 | its time limit passed: its process group was killed |
| InstanceLost | 0 | the hosted system's agent went away while it ran, or is not there |

A stream nobody reads holds up only its own command: a command whose output is not taken waits in its own pipe, while
other commands run and this one's signals arrive. Control frames go before DATA wherever a frame can start, so a
SIGNAL is at most one DATA frame (16 KiB) behind, whatever is flowing.

When the hosted system halts, is stopped or its agent dies, the broker ends every session with InstanceLost, opens
its device again and waits for the next agent; clients that connect meanwhile get their HELLO when it is there. A
client that disconnects ends its command (SIGKILL to its process group), whether or not it had a time limit. A
session's signals, and its end, reach the command's whole process group, also what the command left running after it
exited with the session's output still open. A session that still waits for the workspace keeps a signal for its
command's start, except SIGKILL: that ends it there (Signaled, 9), and no command is started for it.

`xnu-broker` is started and stopped by whoever wants it; `scripts/xnulinux-boot.sh` does neither. It holds
`/dev/xnu-chan1` open, and with it the fki module: stop it before fki is unloaded or loaded anew (a start of the
hosted system loads a changed `fki.ko` again, and cannot while the broker has the device).

## In the hosted system

`make -C tools/agent hosted` (on a Mac) builds `xnu-agentd` and `xnu-mount-workspace`. `xnu-agentd [--gui] [DEVICE]`
is to be a launchd job of the user the commands run as, in the session they are to run in: every command is its
child and has its Mach bootstrap and audit session. With `--gui` it opens its device only once the desktop is up (the
session is on the console, logged in and not locked, and the Dock has a window on the screen), so the broker's HELLO
then means a command reaches the window server. Started as root, it becomes the channel device's owner (uid 501)
before anything else.

A command is started without waiting for it: its way to its directory and its program, which can take as long as a
file server does, holds up that command and no other, and its signals and its time limit work meanwhile.

`scripts/mk-macvm-disk.sh` with `PREBUILT=1` builds the two programs and installs, all root's:

| | |
|---|---|
| `/usr/local/libexec/xnu-agentd` | the agent (signed ad hoc where it is installed, as the helper is) |
| `/usr/local/libexec/xnulinux-session`, `/Library/LaunchDaemons/org.xnulinux.session.plist` | the job that makes each boot's session (below) |
| `/Library/LaunchAgents/org.xnulinux.agentd.gui.plist` | the agent's job in a login session (`xnu-agentd --gui`, Aqua) |
| `/usr/local/share/xnulinux/org.xnulinux.agentd.tui.plist` | the agent's job in a boot without a display |
| `/usr/local/libexec/xnu-mount-workspace`, `/etc/sudoers.d/xnulinux-workspace`, `/etc/synthetic.conf` | the workspace's helper, the rule that lets the user run it, and its mount point `/workspace` |

`scripts/mk-puredarwin-disk.sh` with `AGENTD=<an xnu-agentd built on a Mac>` installs the agent and a daemon's job for
it (`/System/Library/LaunchDaemons/org.xnulinux.agentd.plist`, beside the network's): PureDarwin's launchd has no
per-user domains, so the agent starts as root there and becomes the channel device's owner (uid 501) before anything
else. That disk has no workspace helper and no sudoers rule.

### One disk, two kinds of boot

A `PREBUILT=1` disk has WindowServer and loginwindow disabled and a user without a password. Whether a boot has a
display is the host's choice when it loads `xnu.ko` (`fb_width`, `fb_height`; in a boot bundle, `display`), and
`xnulinux-session` (`tools/hosted/xnulinux-session`) follows it at each boot:

- **No display.** WindowServer and loginwindow are disabled, and what a boot with a display left on the same disk is
  taken back: the two are taken out of launchd, and `/etc/kcpassword` and the automatic login are removed. The agent
  is started in the user's launchd domain (`launchctl bootstrap user/501`), where commands have the user's Mach
  bootstrap without a login. For builds and anything that needs no window.
- **A display.** The user gets a random password made at this boot, known only to automatic login; developer mode and
  UI automation are allowed; WindowServer and loginwindow are enabled and started, and the user is logged in. launchd
  starts the agent in that login session, and the agent says HELLO only once the desktop is up (the session is on the
  console, logged in and not locked, and the Dock has a window on the screen). A command then reaches the window server.
  The password is made once for each instance of the disk and kept on its copy-on-write layer; the disk itself has
  none. A boot without a display in between removes it, and the next boot with one makes another, and removes the
  user's login keychain and local items: they were the old password's, and the login makes new ones. A keychain the
  user made beside them, with a password of its own, stays.

## The workspace

A START can ask for the workspace: the agent then runs `sudo -n /usr/local/libexec/xnu-mount-workspace` first, once
for all the commands that wait for it. The helper takes no argument. It reads root's
`/etc/xnulinux/workspace.conf`:

```
server=192.168.77.1
export=/workspace
generation=7
```

and mounts `server:export` at `/workspace` with `vers=4.0,tcp,port=2049,noacl,nosuid,nodev`. The server must be on a
network the hosted system is directly on (the host's end of its link), and the generation, the number of the lease
this workspace belongs to, must not be lower than the highest one mounted before (kept in
`/var/db/xnulinux/workspace.generation`): an old configuration put back mounts nothing. A higher one takes the place
of the workspace mounted before it, which is unmounted by force. The helper takes for the workspace, and unmounts,
only what it has mounted itself: when `mount_nfs` has succeeded it writes `server:export` to
`/var/db/xnulinux/workspace.mounted`, and what is at `/workspace` must be that. Anything else mounted there, another
NFS mount too, is left alone (EBUSY) and nothing is mounted over it. One call does this at a time, a `mount_nfs` that
is still on its way included.

The host writes `/etc/xnulinux/workspace.conf`, as root, when it gives the hosted system to somebody, and before it
lets that somebody's commands in: the file is root's and only root's to write, and the helper takes it as true.
`/usr/local/libexec/xnu-mount-workspace` and the rule that lets uid 501 run it with no argument
(`tools/agent/sudoers.d/xnulinux-workspace`, as `/etc/sudoers.d/xnulinux-workspace`) are root's too.

## A boot bundle

`scripts/xnulinux-boot.sh --bundle BOOT.json --disk DISK` boots a system that a `boot.json` describes, instead of one
configured in `/etc/xnulinux.conf` (`scripts/boot-bundle.py` has the format):

```json
{
  "schema_version": 1,
  "image": "xnu/kc.bin",
  "trustcache": "xnu/trustcache.bin",
  "root_uuid": "…", "boot_uuid": "…", "preboot_uuid": "…",
  "cpus": 4,
  "ram_mb": 7900,
  "bootargs": "amfi_get_out_of_my_way=1 lp-sip0=2050 bt-transport-override=10",
  "display": null
}
```

`"display": null` boots without a display (`fb_width=0 fb_height=0`); `{"width": 1280, "height": 800, "hz": 30}` boots
with one of that size and refresh rate. `image` and `trustcache` are names under the host's firmware path. The bundle
holds everything of a boot that belongs to the system and nothing of the host, so one bundle and one disk boot alike
on every host that has `fki`; what is the host's own (the GPU bridge, the keystore file) stays in the environment.
An optional `golden_verity` member (`root_hash`, `salt`, `data_blocks`) describes the disk's dm-verity tree for
whoever sets that device up; the boot script checks its form and does not use it.
