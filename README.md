<!-- SPDX-License-Identifier: GPL-2.0-only -->
<!-- Modified by gshost1 for the xnulinux simulator fork on 2026-12-17. -->
# xnulinux · Headless iOS Simulator and macOS CI on ARM Linux

**One 96-core ARM Linux server restored 128 macOS VMs in 19.98 seconds.** Each VM started
from the same snapshot with an iOS Simulator already booted. All 128 stayed up together.
In four groups of 32, each simulator opened TrailBlaze, tapped Maps and returned a screenshot
showing the Maps tab selected.

[![Replay showing all 128 TrailBlaze simulators on Maps, with one screen enlarged](docs/images/wall-128-maps.png)](docs/images/wall-128-maps-4x.mp4)

[Watch the 43-second replay (4× speed, MP4)](docs/images/wall-128-maps-4x.mp4) · [Measurements and limits](#measurements-and-limits)

The replay starts after restore. WebDriverAgent drove the app and `simctl` captured the Home
and Maps screens. The grid replays each simulator’s screenshots and tap using recorded timestamps,
holding the last frame between captures.

This research fork of [AFK-surf/xnulinux](https://github.com/AFK-surf/xnulinux) lets iOS tests share
a prepared environment. Each test starts from the same screen and makes its own changes.
A separate Swift experiment ran 48 builds concurrently.

**Source only.** Bring your own Xcode, runtime and system inputs. This tree includes the fork backend,
CPU rendering changes, workload code and tests. It excludes prepared images, memory snapshots, private
input archives, infrastructure automation and Apple binaries. The original run environment cannot be
recreated from this archive alone. Use disposable test systems and trusted workloads. See the
[security limitations](docs/production.md) before running the hosted system.

## Try the restore checks on Linux

From the repository root, with Python 3, run the driver against its built-in test double. No Mac,
KVM, credentials or privileged commands are needed for this example.

```sh
out=$(mktemp -d)
python3 tools/samemoment/samemoment.py run --backend fake --out "$out/trial"
python3 tools/samemoment/samemoment.py report "$out/trial"
```

Expect eight passing assertions covering process state, a live conversation, file rollback, timers,
clock continuity, kernel identity, host responsiveness and usability. These are synthetic results.
See [the assertions](tools/samemoment/assertions.py) and [the live adapter](tools/samemoment/fc_xnu_backend.py).

## Two simulators, one runtime

For a smaller experiment, use one prepared **macOS** environment with Xcode selected, first launch
complete, and the iOS 27.0 runtime installed once. The reference setup used Xcode 27.0 (27A266a),
iOS build 24A434 and the iPhone 17e device type. Run these commands as the simulator user in macOS.

```sh
xcodebuild -version
xcrun simctl list runtimes
python3 tools/simulator/pair.py
python3 tools/simulator/pair.py --apply
```

The first Python command previews the plan. The second creates missing devices named
`xnulinux-A` and `xnulinux-B`, waits for each to boot and prints their separate UDIDs.
Both use one runtime installation. Target a device by UDID when running tests. Repeating the
command reuses matching devices and preserves their data. A conflicting name or runtime build
stops setup. To stop either device, use `xcrun simctl shutdown <UDID>` with its printed ID.

This example shares a macOS session. The benchmark below used one simulator **per restored VM**.
The [pair helper](tools/simulator/pair.py) has mocked command tests. Its live two-device run is
still unverified. The [runtime manifest](tools/cloud/host/sim-runtime.lock) identifies the reference
runtime. The two Git bundles listed in [the original input manifest](tools/cloud/host/inputs.lock)
are WebDriverAgent and evaluation code, separate from the runtime.

## What gets copied?

In the base project, Linux hosts XNU through two modules. For the fork experiment, that Linux
kernel runs inside a Firecracker microVM. Restoring the whole VM preserves the guest physical
addresses in XNU’s page tables. KVM maps those addresses to host pages for each VM.

```text
ARM Linux host + KVM
    shared snapshot of Linux + xnulinux + a booted iOS Simulator
        ├─ Firecracker A   private writes + independent disk changes
        ├─ Firecracker B   private writes + independent disk changes
        └─ …               shared pages until a child writes
```

The host needs ARM64 KVM access for this path. The guest Linux kernel needs the CPU features
in [Requirements](#requirements). The base xnulinux path can also run without Firecracker.

| Where to look | What it does |
| --- | --- |
| [Firecracker API](scripts/fcvm.py) and [pool backend](scripts/xnu_fork_backend.py) | Restore, talk to and retire children |
| [Runner](scripts/xnu-runnerd) and [client](scripts/xnu-ci) | Run CI jobs and manage warm slots |
| [Pool CLI tests](tests/fork/test_fork_pool_cli.py) | Exercise `--mode pool --pool-backend fork` with stand-ins |
| [CPU Metal plugin](gpu/xnu-cpu-metal/src/xnu-cpu-metal-bundle/XnuCpuMetalPlugin.mm) | Render the simulator without a physical Apple GPU |
| [Guest UI task](tools/bench/wda.py) | Drive a prepared TrailBlaze installation with WebDriverAgent |
| [Swift analysis](tools/bench/swift.py) | Compare paired build times and reject incomplete samples |
| [Kernel trace patch](xnu-patches/0032-linux64-xpd-records.patch) | Record lock and CPU events for panic analysis |
| [Disk builder](tools/cloud/vm/build-disk-linux.sh) | Build the system disk on Linux from locally supplied and fetched inputs |

The live measurements used a separate experiment harness. The full runner-to-client path with
real forked simulator guests still needs end-to-end validation. The runner requires a compatible
parent image, Firecracker executable and spawn helper. A regular macOS disk alone is insufficient.

## Measurements and limits

### Simulator demo

| Simulators on one host | Restore time | Maps screenshots verified |
| ---: | ---: | ---: |
| 32 | 3.8 s | 32/32 |
| 64 | 10.27 s | 64/64 |
| 128 | 19.98 s | 128/128 |
| 256 (stress test) | 39.72 s | 228/256 |

The 32-guest restore and Maps checks were separate runs. We timed from the first launch
until the last guest answered a shell command at 32, or finished reseeding its random
number generator at 64, 128 and 256. The 128-guest time includes six planned three-second
pauses between batches of up to 20 VMs. All timings exclude cold boot, snapshot
preparation and the app test.

When all 128 ran the app test together, 72 returned a screenshot within 15 seconds of
the Maps tap. For the replay we staggered the work in four groups of 32. All 128 met
the same deadline, with the slowest screenshot arriving after 9.35 seconds.

### Stress test at 256

All 256 guests restored with four vCPUs each. During the app test, with at most 24 tasks
running at once, 28 guests panicked on ticket spinlock timeouts. The other 228 showed Maps.
The panic logs alone do not establish the cause of the timeouts.

With two vCPUs per guest, neither of two runs had a panic. All 256 tap commands succeeded
in both runs, but only 72 screenshots showed Maps with a four-second wait before capture
and 78 with an eight-second wait. A successful tap response alone cannot confirm the UI changed.

### Repeated tests at 32

Across six runs, median restore time was **3.77 seconds** (3.73–3.84 s), including a
three-second pause between batches of 20 and 12. Across 32 trials of 32 concurrent
UI tasks, all 1,024 finished without a guest panic.

The UI workload opened TrailBlaze, read its accessibility tree, tapped Maps and captured a screenshot.
A lock timeout during concurrent restores led us to use 4 KiB snapshot backing and resume at most
20 children at once. All 32 could then run together. We changed both settings for the repeat trials.

| Measurement | First boot | Fresh boot |
| --- | ---: | ---: |
| Completed UI tasks, three waves of 32 | 96/96 | 96/96 |
| Peak sampled whole-host memory | 117.91 GB | 117.50 GB |
| Median restored child ready | 315.4 ms | 306.6 ms |
| Median private dirty memory after 60 s idle | 154.9 MiB | 155.8 MiB |
| Median idle discard | 180.1 ms | 182.1 ms |
| Worst idle discard | 197.2 ms | 268.7 ms |
| Median discard after UI work | 308.7 ms | 306.4 ms |

These two follow-up sessions measured the whole host once per second after stopping the parent
and removing its redundant snapshot. The server had 742 GiB installed. The children ran under
a 128 GB cgroup limit with swap disabled. A sample can miss a transient peak. The idle figures
come from another 96 children per boot. **191/192** met the 250 ms idle discard limit, so the
every-child target was missed. Ready times exclude preparing the snapshot.

The Swift workload used clean debug builds of `swift-argument-parser` without simulators.
Two 48-child batches completed in 45.39 s and 44.32 s. The latter works out to 3,899 builds/hour
during the build phase only. Its median child build took 41.1 s against 31.61 s for the parent.
The group used about 112 GB while the whole host reached 185 GB.

For that build experiment, apply [the overlay](tools/bench/firecracker/fc-zero-overlay.patch)
then [the guard](tools/bench/firecracker/fc-zero-guard.patch) to Firecracker v1.18.0
(`eaf83bb718a559d324613d566eaf776b31a62340`). [zero_ranges.py](tools/bench/zero_ranges.py)
computes ranges for a specific immutable memory file. Regenerate them after copying the file.
Use both patches together. The simulator experiment used the ordinary file-backed restore.

## Local checks

Run on Linux with Python 3, Bash, a C compiler and the usual Linux development tools.
Hardware-dependent tests can skip on other hosts.

```sh
python3 -m unittest discover -s tools/simulator
python3 -m unittest discover -s tools/bench
python3 -m unittest discover -s tests/fork
python3 -m unittest discover -s tests/tools
python3 scripts/xnu-runnerd-v4-test.py
bash scripts/xnu-runnerd-mock-test.sh
bash tests/scripts/run.sh
bash xnu-ko/test/run.sh
bash tools/agent/test/run.sh
```

## Base xnulinux project

The remaining setup instructions and screenshots describe the upstream hosted system.
Build from this fork for the experimental paths above.

xnulinux builds XNU, the open-source kernel of macOS, from Apple's published sources and runs it as a loadable kernel
module (`xnu.ko`) inside an unmodified arm64 Linux kernel. The hosted XNU drives the CPU and MMU directly, so macOS
processes run natively next to Linux processes on the same CPUs, with no hypervisor between them. Linux lends XNU its
memory, timers, files, network and GPU through a small interface module (`fki.ko`).

With a stock Ubuntu kernel, `insmod xnu.ko` boots a macOS 27 system disk made by Apple's own installer to the
desktop: loginwindow, WindowServer, Dock, Finder, Safari and Chrome.

![macOS and Linux userspace side by side](docs/images/macos-and-linux.jpg)

*One system, two userspaces. Left: a Terminal in the hosted macOS 27.2.1 (`sw_vers`, the Darwin kernel, launchd,
WindowServer, Dock and Finder running). Right: from that macOS, an SSH session into the Linux it runs inside (Ubuntu,
Linux 7.0, the `xnu` and `fki` modules loaded, and the `insmod xnu.ko` process the macOS kernel runs in).
Straight from the hosted framebuffer, 1280×800.*

![The hosted macOS desktop](docs/images/desktop.jpg)

*The hosted desktop at the end of a 30-minute stress run, rendered on the CPU (no GPU bridge).*

| | |
|---|---|
| ![Safari on Wikipedia's XNU article](docs/images/safari-xnu.jpg) | ![Safari on kernel.org](docs/images/safari-kernel-org.jpg) |
| ![Safari on GitHub](docs/images/safari-github.jpg) | |

*Safari in the hosted macOS: Wikipedia's article on XNU, kernel.org and the Linux repository on GitHub, over the
hosted system's network link through Linux, with the GPU bridge on (`GPU=auto`).*

![Hosted macOS running on bare-metal NVIDIA DGX Spark](docs/images/dgx-spark.jpg)

*Bare-metal NVIDIA DGX Spark (Ubuntu 24.04.5 LTS aarch64, Linux `7.0.0-1025-nvidia`): hosted macOS 27 running with
4 CPUs and 8 GiB of RAM (CPU rendering), shown over macOS Screen Sharing alongside an SSH session from the DGX Spark
host into the hosted Darwin userspace.*

![About This Mac and sysctl on bare-metal NVIDIA DGX Spark](docs/images/dgx-spark-about.jpg)

*Inside the hosted macOS on DGX Spark: About This Mac (`Chip: Unknown`, `7.80 GB` memory, `macOS Golden Gate 27.2`)
alongside `sysctl machdep.cpu` (`ARM processor`, `hw.cpufamily: 0`, `hw.ncpu: 4`) and `hw.optional.arm`.*

When the boot script has no host CPU model to pass to `xnu.ko`, `machdep.cpu.brand_string` defaults to
`Apple Virtual`. This lets tools such as Playwright recognize arm64 through Node.js's CPU model. Set `SOC_NAME`
in the boot configuration to provide a custom brand string.

## How it works

```
 macOS processes (launchd, WindowServer, Safari...)    Linux processes (systemd, sshd, xnudrmd...)
 ──────────────────────────────────────────────────    ────────────────────────────────────────────
 XNU (source-built, LINUX64 machine layer, kexts)  │
   ↕ linux64 host calls (xnu-patches/include/linux64_abi.h)
 xnu.ko   (APSL side: loads and runs the kernel collection)
   ↕ FKI, the foreign kernel interface (fki_*)
 fki.ko   (GPL side: CPUs, memory, faults, IPIs, files, network, host calls)
 Linux kernel (stock distro kernel, 4K pages (16K: the 16K XNU build), PAC)
```

- **CPUs**: each hosted CPU is a Linux kernel thread pinned to a Linux CPU. XNU runs on it until it calls the host
  (idle, I/O, a timer); Linux keeps its own exception vectors, and `fki.ko` forwards the faults and user exceptions of
  XNU code to XNU's handlers.
- **Memory**: XNU gets one physically contiguous block from Linux (CMA) and manages it with its own pmap; XNU and Linux
  share the user half of the address space layout (4K pages).
- **Devices**: kexts in `kexts/` give macOS a disk (a file on the Linux side), a display (a framebuffer Linux reads), a
  keyboard and pointer, an Ethernet link (a Linux network interface), a keystore and a GPU bridge.
- **Channels**: two streams of bytes between the hosted system and Linux processes, each a character device on the
  Linux side (`fki-ko/fki_chan.c`). What is written to `/dev/xnu-chan0` is typed into the hosted console.
  `/dev/xnu-chan1` is the other end of the hosted system's `/dev/xnuchan1` (`kexts/XnuChan`), for one process on
  each side: a ring of bytes each way, and nothing polls either end (the side that waits is woken by the other).
- **GPU**: Metal in the hosted macOS runs on `gpu/xnu-cpu-metal` (metal2vulkan over Vulkan). Vulkan reaches the Linux
  host's GPU through the DRM bridge (`kexts/XnuDrm` → host call → `gpu/xnu-drm/xnudrmd` → the Linux render node), using
  Mesa's Venus driver; without a supported DRM bridge backend it falls back to Mesa lavapipe on the CPU.

## Status

Working on two arm64 Linux setups:

- **Apple Silicon Mac in an arm64 Linux VM (`krunkit`, 1 to 6 hosted CPUs)**:
  - macOS 27.2.1 boots to the desktop with auto-login in 31–48 s (an Apple Virtualization macOS VM on the same Mac:
    49 s).
  - Apps open and quit, Spotlight and the file system work; a 30-minute stress run (40 rounds of Safari, Notes,
    Calculator, TextEdit, System Settings, Spotlight and a disk walk) finishes with no panic and no crash report.
  - Runs as a systemd service: started at boot, stopped cleanly with the VM, restarted after a hosted-kernel panic, each
    run's log kept in `/var/log/xnulinux/`.
  - The GPU bridge gives hosted apps the host GPU (`Virtio-GPU Venus (Apple M5 Max)`) and is enabled by default
    (`GPU=auto`) when a virtio-gpu render node is present, falling back to CPU rendering (`GPU=off`) otherwise.
- **Bare-metal NVIDIA DGX Spark (Ubuntu 24.04.5 LTS aarch64, Linux `7.0.0-1025-nvidia`)**:
  - Boots to the full macOS desktop (Screen Sharing and SSH working) directly on bare-metal arm64 Linux with `CPUS=4`
    and 8 GiB of RAM reserved for XNU.
  - Renders on the GB10 (`Virtio-GPU Venus (NVIDIA GB10)`, `GPU=auto`) through `xnudrmd`'s virglrenderer backend for a
    render node that is not virtio-gpu (`gpu/xnu-drm/xnudrmd_virgl.c`, virglrenderer: `tools/dgx-spark/README.md`),
    or on the CPU (Mesa lavapipe, `GPU=off`).

Shipping it as a hosted service (what is distributed, what a user installs to run Apple's macOS) is in
[`docs/hosted-service.md`](docs/hosted-service.md).

What is still a stopgap is listed in [`docs/production.md`](docs/production.md). Notably: the OS cryptex is merged into
the system volume, AMFI is patched and SIP relaxed, and memory access is slower than a native VM (4K pages vs 16K).

## Requirements

- An arm64 Linux host with PAC (`FEAT_PAuth`), 4K pages (or 16K, with `scripts/vm-xnu-rebuild.sh` building the 16K XNU), and at least 16 GB of RAM (8 GB reserved for the hosted
  kernel). Tested on:
  - **NVIDIA DGX Spark** (bare-metal Ubuntu 24.04.5 LTS aarch64, Linux `7.0.0-1025-nvidia`; CPU rendering for now).
  - **Apple Silicon Mac (M1 or later)** running an arm64 Linux VM (`krunkit` for GPU access via virtio-gpu Venus, or
    `tart`).
- A Mac with Xcode to make the system disk and build the GPU parts.
- A macOS 27 installation (an Apple Virtualization VM disk) of your own. **No Apple binaries are in this repository or
  distributed by it**: the kexts Apple ships, the macOS system disk and its trust cache come from your own installation.

## Building and running

1. `scripts/vm-xnu-build.sh` (on the arm64 Linux host, once): sets up the macOS-DroidVM Linux toolchain and builds XNU
   (`xnu-12377.121.6`) natively on arm64. It installs nothing: the host's packages are installed first with
   `sudo bash tools/cloud/host/host-llvm-repo.sh && sudo bash tools/cloud/host/host-packages.sh` (the first adds
   apt.llvm.org's repository where the release's archive has no llvm 21, as on Ubuntu 24.04).
2. `scripts/vm-xnu-rebuild.sh`: applies `xnu-patches/`, builds the kernel and `kexts/`, and links the kernel collection
   (`/lib/firmware/xnu/kc.bin`) with Apple's kexts from macOS 27.2's kernelcache (`scripts/kclink`), when that is at
   `~/w/dvm/out/kc/kc27.bin`; without it no collection is linked. It comes from Apple's IPSW:
   `python3 scripts/apple-kc/im4p.py URL ~/w/dvm/out/kc/kc27.bin`, the URL in `~/w/dvm/configs/macos-27.2-26B123.json`.
   To link that collection without building anything, `scripts/apple-kc/link.sh`, on the machine that runs `xnu.ko`,
   takes a kit of the built kernel and kexts and macOS 27.2's kernelcache, read from Apple's IPSW
   ([docs/free-kc.md](docs/free-kc.md)).
3. `scripts/mk-macvm-disk.sh` (on the Mac): turns a macOS VM disk made by Apple's installer into the hosted system's disk
   and copies it into the Linux VM.
4. `scripts/vm-install-fki-service.sh` (on the arm64 Linux host, once, then reboot): Linux's `mem=`, and `fki.ko` loaded
   at boot with the carve-out that is the hosted kernel's DRAM (without it the boot stops: `fki: carve-out ... overlaps
   IORESOURCE_SYSTEM_RAM`). Then
   `scripts/xnulinux-boot.sh` (on the arm64 Linux host): builds `fki.ko` and `xnu.ko` against the running kernel, brings
   up the network (and the GPU bridge when there is a render node) and boots the hosted system. Its console is
   `scripts/xnu-console.sh`, its screen `tools/hosted/fb2png.py`, input `tools/hosted/xnu-input.py`, and live WebRTC
   stream `tools/hosted/xnu-stream.py`. On a bare-metal
   host (such as a DGX Spark), set the carve-out (`mem=`, `carve_base=`, `carve_mb=`) to fit the machine's physical
   memory layout; its GPU needs virglrenderer installed before `xnudrmd` is built (`tools/dgx-spark/README.md`), or
   `GPU=off`.
5. `scripts/install-service.sh` (on the arm64 Linux host): runs it as `xnulinux.service`, configured in
   `/etc/xnulinux.conf` (CPUs, memory, disk, GPU). On the Mac, `scripts/install-krun-agent.sh` keeps the VM itself
   running.
6. GPU (optional, on the Mac): `gpu/venus/build-darwin.sh` builds the hosted Vulkan driver, `gpu/xnu-cpu-metal/` the
   Metal plugin (see its README).

## Upstream release downloads

Upstream version tags publish `apple-kc-kit.tar.gz`, `XnuCpuMetal.bundle.tar.gz` and `SHA256SUMS` on
[GitHub Releases](https://github.com/AFK-surf/xnulinux/releases). Verify the two archives with
`sha256sum -c SHA256SUMS` (or `shasum -a 256 -c SHA256SUMS` on macOS). See
[the hosted service guide](docs/hosted-service.md#22-the-kernel-kit) for setup and the kit layout.

In this fork, pushing a branch or tag does not publish binaries. The Metal CI job still checks the
build on its configured branch. Binary artifacts are uploaded only for manual runs. The manual
`release` workflow defaults to packaging only. Publishing requires explicitly selecting an existing
version tag beginning with `v` and enabling `publish`.

## Repository layout and licenses

The Linux side and the XNU side are kept apart by license and meet only at FKI. Every source file carries an
`SPDX-License-Identifier`; the license texts are in [`LICENSES/`](LICENSES).

| Path | License | What |
|---|---|---|
| `fki-ko/`, `linux/` | GPL-2.0-only | FKI: the out-of-tree module for stock kernels that `xnu.ko` runs on; `linux/` is a minimal in-tree driver of the FKI v0 subset only |
| `xnu-ko/` | APSL-2.0 | `xnu.ko`: loads XNU's kernel collection and runs it; calls Linux only through `fki_*` |
| `xnu-patches/` | APSL-2.0 | The LINUX64 machine layer and the other changes to XNU's sources, and their shared headers |
| `kexts/` | APSL-2.0 | The hosted system's kexts (CPU, disk, keystore, Metal accelerator, DRM bridge, the byte channel) |
| `kexts/XnuDisplay/`, `kexts/XnuEthernet/`, `kexts/XnuInput/` | BSD-2-Clause-Patent | Derived from [macOS-DroidVM](https://github.com/Droid-VM/macOS-DroidVM)'s kexts |
| `gpu/xnu-cpu-metal/` | GPL-2.0-or-later | The Metal plugin over metal2vulkan (GPL-2.0-or-later); `XnuCpuMetalShim.h` is BSD-2-Clause-Patent (from [AdrenoMetal](https://github.com/UniXNU/AdrenoMetal)) |
| `gpu/xnu-m2v-remote/` | GPL-2.0-or-later | The Metal plugin's renderer on another machine: the bridge's interface over a network (optional, `GPU=remote`) |
| `gpu/xnu-drm/` | GPL-2.0-only, MIT | `xnudrmd` (the Linux end of the DRM bridge) is GPL; the protocol header and `darwin/` (built into Mesa) are MIT |
| `gpu/venus/` | GPL-2.0-only; patches MIT | Build scripts and tests; the patches to Mesa and virglrenderer are under their upstream license (MIT) |
| `gpu/xnu-cpu-metal/patches/` | upstream's | Patches to Mesa (MIT) and metal2vulkan (GPL-2.0-or-later) |
| `tools/bench/firecracker/` | Apache-2.0 | Firecracker memory patches |
| `scripts/`, other `tools/`, `tests/`, `docs/` | GPL-2.0-only | Build, disk, boot, debugging and test tools; documentation |

`xnu.ko` is on the XNU side of the line: it runs XNU's code in its own address space, so it is APSL-2.0 like XNU, and
Linux reports it as a non-GPL module (`MODULE_LICENSE("Proprietary")`, which taints the kernel as ZFS does). It must not
include Linux headers beyond the module ABI, call Linux functions other than `fki_*`, or carry Linux code. Upstream code
(XNU, macOS-DroidVM's toolchain, Mesa, metal2vulkan, the Vulkan loader, LLVM) is fetched at pinned revisions and patched at
build time; it is never committed.

## Acknowledgements

- [macOS-DroidVM](https://github.com/Droid-VM/macOS-DroidVM) and [UniXNU](https://github.com/UniXNU): the 4K-page XNU
  base, the Linux-hosted XNU toolchain, and the display, Ethernet and input kexts these are derived from.
- [metal2vulkan](https://github.com/steelbrain/metal2vulkan), [Mesa](https://mesa3d.org) (Venus, lavapipe),
  [virglrenderer](https://gitlab.freedesktop.org/virgl/virglrenderer) and [krunkit](https://github.com/containers/krunkit).
- Apple's open-source XNU.

macOS, Metal and XNU are trademarks of Apple Inc. This project is not affiliated with or endorsed by Apple.

Copyright © 2026 Heyang Zhou and contributors.
