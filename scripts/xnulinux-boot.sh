#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
# In the VM: boot the hosted macOS. Builds fki.ko (unless the kernel has fki built in) and xnu.ko against the running
# kernel (stops on a compile error, never boots stale modules), brings up the hosted system's network (xnu0) and GPU bridge (xnudrmd, when there is a render node),
# and loads xnu.ko on the disk mk-macvm-disk.sh made. Returns once XNU is running; xnu.ko stays loaded until the hosted
# system halts or `xnulinux-boot.sh stop` ends it.
#
# Usage: xnulinux-boot.sh            boot it and return once XNU runs
#        xnulinux-boot.sh --wait     boot it and stay until the run ends (systemd: scripts/install-service.sh); the run's
#                                    kernel log goes to /var/log/xnulinux/, the exit status says how it ended
#        xnulinux-boot.sh stop       end it (the disk synced first; stop --slot N: hosted system N's; stop --no-sync: not
#                                    synced, for a disk whose writes are thrown away, such as a CI run's snapshot)
#   with a start (each over its variable below; any other argument is an error, and so is one beside stop):
#     --disk PATH   the disk (DISK)
#     --cpus N      the hosted system's CPUs (CPUS), --ram MB its memory (RAM_MB)
#     --headless    no display, input or GPU: no framebuffer (fb_width=0), XnuInput off (boot-arg xnu-headless=1), GPU=off;
#                   the console (/dev/xnu-chan0) and the network are all there is (CI)
#     --cow FILE    the disk is only read: the run's writes go to FILE (a dm-snapshot; FILE is sparse, started empty at
#                   each start and kept after the run), so every start sees the disk as it was
#     --slot N      hosted system N (0..7) of several on this host, each started by its own xnulinux-boot.sh --slot N
#                   (fki.ko loaded with slots= more than N, from its carve-out; N 1 and up: --headless). Its CPUs are
#                   Linux's N*CPUS+1 to N*CPUS+CPUS (CPU 0 and those above the last slot's stay Linux's); slot N's module
#                   is xnuN (N 0: xnu), its link xnuN (192.168.77+N), its console and channels /dev/xnu-gN-chan0 and 1, its
#                   snapshot, keystore and insmod log are its own. Without --slot: the one hosted system, as before.
#
# Configuration: /etc/xnulinux.conf, then $MAC_CONF (/var/tmp/mac.conf, written by mk-macvm-disk.sh: ROOT_UUID, BOOT_UUID), then the
# environment:
#   DISK (/var/tmp/mac.img)  RAM_MB (7900)  BOOTARGS  INPUT_IN (/var/tmp/xnu-input)
#   FB_DUMP (/var/tmp/xnu-fb.raw)  KEYSTORE (/var/tmp/xnu-keystore.bin)  TRUSTCACHE (xnu/trustcache-mac.bin; empty: none)
#   IMAGE (the kernel collection under /lib/firmware: xnu/kc.bin, xnu/kc16k.bin on a host with 16 KB pages)  GPU (auto|off|remote, with GPU_REMOTE=host:port: gpu/xnu-m2v-remote)  CPUS (1: the hosted system's CPUs, 32 at most)  XNU_ARGS (more xnu.ko parameters)
#   SERIAL  ECID  SOC_NAME  GPU_MODEL  DRAM_TYPE  DRAM_VENDOR  DISK_MEDIUM (System Information's and the device identifier's;
#     unset or empty: made from the disk's boot UUID (SERIAL, ECID) or taken from the host)
set -euo pipefail
WAIT=0; DISK_ARG=; CPUS_ARG=; RAM_ARG=; COW_ARG=; HEADLESS=0; SLOT_ARG=; SYNC=1	# the options of a start, wherever they stand ("stop" is said alone, or with --slot N, --no-sync)
ARGS=("$@")
for ((i = 0; i < ${#ARGS[@]}; i++)); do
  case ${ARGS[i]} in
    --wait) WAIT=1;;
    --headless) HEADLESS=1;;
    --disk|--cpus|--ram|--cow|--slot)
      case ${ARGS[i]} in --disk|--cow) what=path;; *) what=number;; esac
      [ $((i + 1)) -lt ${#ARGS[@]} ] && [ -n "${ARGS[i + 1]}" ] || { echo "xnulinux-boot.sh: ${ARGS[i]} needs a $what" >&2; exit 2; }
      v=${ARGS[i + 1]}; i=$((i + 1))
      case ${ARGS[i - 1]} in
        --disk) DISK_ARG=$v;;
        --cow) COW_ARG=$v;;
        --cpus) [[ $v =~ ^[1-9][0-9]?$ ]] && [ "$v" -le 32 ] || { echo "xnulinux-boot.sh: --cpus is 1 to 32, not $v" >&2; exit 2; }; CPUS_ARG=$v;;
        --ram) [[ $v =~ ^[1-9][0-9]*$ ]] || { echo "xnulinux-boot.sh: --ram is MB, not $v" >&2; exit 2; }; RAM_ARG=$v;;
        --slot) [[ $v =~ ^[0-7]$ ]] || { echo "xnulinux-boot.sh: --slot is 0 to 7, not $v" >&2; exit 2; }; SLOT_ARG=$v;;
      esac;;
    stop) STOP_USAGE="xnulinux-boot.sh: stop is said alone (or with --slot N, --no-sync)"
      [ $i = 0 ] || { echo "$STOP_USAGE" >&2; exit 2; }
      for ((j = 1; j < ${#ARGS[@]}; j++)); do
        case ${ARGS[j]} in
          --no-sync) SYNC=0;;
          --slot) [ $((j + 1)) -lt ${#ARGS[@]} ] && [[ ${ARGS[j + 1]} =~ ^[0-7]$ ]] || { echo "$STOP_USAGE" >&2; exit 2; }
            j=$((j + 1)); SLOT_ARG=${ARGS[j]};;
          *) echo "$STOP_USAGE" >&2; exit 2;;
        esac
      done
      break;;
    *) echo "xnulinux-boot.sh: unknown argument ${ARGS[i]}" >&2; exit 2;;
  esac
done
# a relative --disk, or MAC_CONF or DISK in the environment, is a file where the caller is (docs/free-kc.md:
# MAC_CONF=pd.conf DISK=pd.img)
for v in DISK_ARG COW_ARG MAC_CONF DISK; do [[ ${!v:-/} = /* ]] || printf -v "$v" %s "$PWD/${!v}"; done
# the environment comes last (the order above): what the caller set is put back after each file is read, so a
# BOOTARGS given to one start is not replaced by /etc/xnulinux.conf's
ENV_SET=()
for v in DISK RAM_MB BOOTARGS INPUT_IN FB_DUMP KEYSTORE TRUSTCACHE IMAGE GPU GPU_REMOTE CPUS XNU_ARGS MAC_CONF FKI_ARGS \
  CONLEVEL ROOT_UUID BOOT_UUID SERIAL ECID SOC_NAME GPU_MODEL DRAM_TYPE DRAM_VENDOR DISK_MEDIUM; do
  [ -z "${!v+x}" ] || ENV_SET+=("$v=${!v}")
done
env_back() { local kv; for kv in ${ENV_SET[@]+"${ENV_SET[@]}"}; do printf -v "${kv%%=*}" %s "${kv#*=}"; done; }
cd "$(dirname "$0")/.."
[ ! -f /etc/xnulinux.conf ] || { . /etc/xnulinux.conf; env_back; }
# --slot: this hosted system's own names (slot 0's are the one hosted system's; its channels have both names)
SLOT=${SLOT_ARG:-0}; MOD=xnu; KO=xnu-ko/xnu.ko; SFX=; CHAN0=/dev/xnu-chan0
[ "$SLOT" = 0 ] || { MOD=xnu$SLOT; KO=build/xnu-slot$SLOT/xnu-ko/xnu$SLOT.ko; SFX=-$SLOT; CHAN0=/dev/xnu-g$SLOT-chan0; }
INSMOD_LOG=/var/tmp/xnu-insmod$SFX.log
others() {	# another slot's hosted system runs: the host's interrupts, idle states and fki.ko stay as they are
  local d; for d in /sys/module/xnu /sys/module/xnu[1-7]; do [ ! -d "$d" ] || [ "$d" = /sys/module/$MOD ] || return 0; done; return 1
}
irqs_back() {	# Linux's device interrupts back on the CPUs they had before the start took them off XNU's (/run: gone at a reboot, as they are)
  local f v; [ -s /run/xnu-irq-affinity ] || return 0
  while read -r f v; do [ -n "$v" ] && [ -e "$f" ] && echo "$v" | sudo tee "$f" >/dev/null 2>&1 || true; done < /run/xnu-irq-affinity
  sudo rm -f /run/xnu-irq-affinity
}
# --cow: the disk under a dm-snapshot whose writes go to the file; /run/xnulinux-cow names the loop devices made for it
COW_DM=xnulinux-cow$SFX
cow_up() {	# cow_up DISK FILE: prints the device the run is to use
  local base cow sectors
  [ ! -e /dev/mapper/$COW_DM ] || { echo "xnulinux-boot.sh: /dev/mapper/$COW_DM is there already (xnulinux-boot.sh stop)" >&2; return 1; }
  [ ! "$1" -ef "$2" ] || { echo "xnulinux-boot.sh: --cow names the disk itself" >&2; return 1; }
  [ ! -e "$2" ] || [ -f "$2" ] || { echo "xnulinux-boot.sh: --cow $2 is not a file" >&2; return 1; }
  if [ -b "$1" ]; then base=$1; sectors=$(sudo blockdev --getsz "$1")
  else base=$(sudo losetup --find --show --read-only "$1"); sectors=$(($(stat -c %s "$1") / 512)); fi
  rm -f "$2"; truncate -s $((sectors * 512)) "$2"	# sparse: only what the run writes takes room
  cow=$(sudo losetup --find --show "$2")
  { [ -b "$1" ] || echo "$base"; echo "$cow"; } | sudo tee /run/xnulinux-cow$SFX >/dev/null
  # chunks of a page: the smallest a snapshot takes, and what XNU writes at a time
  sudo dmsetup create $COW_DM --table "0 $sectors snapshot $base $cow N $(($(getconf PAGESIZE) / 512))" >&2 || { cow_down; return 1; }
  echo /dev/mapper/$COW_DM
}
cow_down() {	# the snapshot and its loop devices gone; the file stays
  [ -e /run/xnulinux-cow$SFX ] || return 0
  [ ! -e /dev/mapper/$COW_DM ] || sudo dmsetup remove --retry $COW_DM || { echo "xnulinux-boot.sh: $COW_DM still in use" >&2; return 1; }
  while read -r d; do [ -z "$d" ] || sudo losetup -d "$d" || true; done < /run/xnulinux-cow$SFX
  sudo rm -f /run/xnulinux-cow$SFX
}
if [ "${1:-}" = stop ]; then	# end the running hosted system (its disk synced first) and remove xnu.ko
  if [ ! -d /sys/module/$MOD ]; then
    [ "$SLOT" != 0 ] || sudo systemctl stop xnudrmd 2>/dev/null || true
    others || irqs_back
    cow_down
    echo "no hosted system is running${SLOT_ARG:+ in slot $SLOT}"; exit 0
  fi
  # typed into the hosted console (fki's channel 0). A run that is over takes nothing (EPIPE), and one whose console no
  # longer reads (a hosted kernel that hangs) would keep the write waiting for good: 5 s. It is stopped all the same
  if [ $SYNC = 0 ]; then :
  elif e=$(printf 'sync\n' | sudo timeout 5 tee -a $CHAN0 2>&1 >/dev/null); then sleep 3
  else [ $? != 124 ] || e="not taken within 5 s"; echo "no sync typed into the hosted console: ${e##*: }" >&2; fi
  echo 1 | sudo tee /sys/module/$MOD/parameters/stop_run >/dev/null
  # every XNU CPU sees the stop at its next host call; one in a long one (disk I/O while the VM shuts down) takes a while
  for _ in $(seq 1 2400); do pgrep -f "insmod $KO" >/dev/null || break; sleep 0.05; done
  # (under systemd --wait's collect unloads it too, and may get there between this test and the rmmod: not a failed stop)
  if [ -d /sys/module/$MOD ]; then e=$(sudo rmmod $MOD 2>&1) || [ ! -d /sys/module/$MOD ] || { echo "$e" >&2; exit 1; }; fi
  [ "$SLOT" != 0 ] || sudo systemctl stop xnudrmd 2>/dev/null || true
  if ! others; then	# XNU's CPUs are Linux's again (with other slots running: when the last one stops)
    for f in /sys/devices/system/cpu/cpu*/cpuidle/state[1-9]*/disable; do [ -e "$f" ] && echo 0 | sudo tee "$f" >/dev/null 2>&1 || true; done
    irqs_back
  fi
  cow_down
  echo "hosted system stopped"
  exit
fi
MAC_CONF=${MAC_CONF:-/var/tmp/mac.conf}	# the disk's UUIDs: mk-macvm-disk.sh's, or mk-puredarwin-disk.sh's output
# shellcheck source=/dev/null
if [ -f "$MAC_CONF" ]; then . "$MAC_CONF"; env_back; fi
# --disk is said for this start: it is the disk whatever a configuration file or the environment has for DISK
DISK=${DISK_ARG:-${DISK:-/var/tmp/mac.img}}; RAM_MB=${RAM_ARG:-${RAM_MB:-7900}}; GPU=${GPU:-auto}; CPUS=${CPUS_ARG:-${CPUS:-1}}
INPUT_IN=${INPUT_IN:-/var/tmp/xnu-input}; FB_DUMP=${FB_DUMP:-/var/tmp/xnu-fb.raw}
# the collection for the host's translation granule (XNU's own page tables are the ones the hardware walks)
KC=xnu/kc.bin; [ "$(getconf PAGESIZE)" != 16384 ] || KC=xnu/kc16k.bin
KEYSTORE=${KEYSTORE:-/var/tmp/xnu-keystore$SFX.bin}; TRUSTCACHE=${TRUSTCACHE-xnu/trustcache-mac.bin}; IMAGE=${IMAGE:-$KC}
BOOTARGS=${BOOTARGS:-amfi_get_out_of_my_way=1 lp-sip0=2050 bt-transport-override=10}
: "${ROOT_UUID:?no ROOT_UUID (/var/tmp/mac.conf from mk-macvm-disk.sh)}" "${BOOT_UUID:?no BOOT_UUID}"
[ -d /sys/module/$MOD ] && { echo "$MOD.ko is loaded: a hosted system is running${SLOT_ARG:+ in slot $SLOT} (sudo rmmod $MOD first)" >&2; exit 1; }
[ "$SLOT" = 0 ] || [ "$HEADLESS" = 1 ] || { echo "xnulinux-boot.sh: --slot $SLOT needs --headless (the display, input and GPU are slot 0's)" >&2; exit 2; }
if [ "$HEADLESS" = 1 ]; then
  GPU=off; XNU_ARGS="fb_width=0 ${XNU_ARGS:-}"
  case " $BOOTARGS " in *" xnu-headless=1 "*) ;; *) BOOTARGS="$BOOTARGS xnu-headless=1";; esac
fi

# one start at a time (--slot: several at once): each reads what the one before left, and changes it (the builds, fki.ko,
# the interrupts' CPUs); held until xnu.ko is loading
exec 9>>/run/lock/xnulinux-start.lock; flock 9
K=/lib/modules/$(uname -r)/build
build() {	# a module; on failure its compiler errors, modpost's, and what make said when it stopped (no kernel headers)
  local log; log=$(make -s -C "$K" M="$PWD/$1" ${2:-} modules 2>&1) ||
    { { echo "$log" | grep -iE "error|\*\*\*" || echo "$log" | tail -5; } | head -20 >&2; exit 1; }
}
# fki built into the host kernel: vmlinux exports its symbols (the kernel's Module.symvers says so whether or not the
# driver has parameters, the only case it has a /sys/module entry). There is then no fki.ko to build or load, and a
# built-in fki of another FKI version is refused by xnu.ko's version check instead of an insmod of fki.ko that collides
# with the kernel's symbols. Without a Module.symvers there are no headers to build against: the start stops here.
FKI_BUILTIN=$(awk '$2 == "fki_version" && $3 == "vmlinux" { print 1; exit }' "$K/Module.symvers")
# slot N (1 and up): the same xnu.ko as module xnuN, one per hosted system, built in a directory of its own whose files
# are links to xnu-ko's, beside links to the directories xnu.ko's sources include from (a build into another directory,
# MO=, refuses a source tree that has slot 0's objects in it)
XKO=xnu-ko; XMOD=
if [ "$SLOT" != 0 ]; then
  XKO=${KO%/*}; XMOD="XNU_MOD=$MOD"; mkdir -p "$XKO"
  ln -sfn ../../fki-ko "${XKO%/*}/fki-ko"; ln -sfn ../../xnu-patches "${XKO%/*}/xnu-patches"
  for f in xnu-ko/*.[chS] xnu-ko/Makefile; do [ ! -f "$f" ] || ln -sfn "../../../$f" "$XKO/${f#xnu-ko/}"; done
fi
if [ -n "$FKI_BUILTIN" ]; then
  build "$XKO" "$XMOD"
else
  build fki-ko
  build "$XKO" "KBUILD_EXTRA_SYMBOLS=$PWD/fki-ko/Module.symvers $XMOD"
fi
# XNU prints a lot (console lines, kprintf): to the ring buffer only (journalctl -k, scripts/vm-dmesg-shell.sh), not the
# VM console, where a CPU printing waits for the console with interrupts off. Level 2, not 1: the console takes what is
# below its level, and fki_log_alert's lines (an XNU panic, an XNU CPU gone silent) are KERN_ALERT (1)
sudo dmesg -n "${CONLEVEL:-2}"
# fki has the hosted kernel's DRAM from its load at boot (scripts/vm-install-fki-service.sh): load it when it is not
# loaded, reload it only when it changed, with the same carve-out
if [ -z "$FKI_BUILTIN" ]; then
  CARVE="carve_base=$(cat /sys/module/fki/parameters/carve_base 2>/dev/null || echo 0x200000000) carve_mb=$(cat /sys/module/fki/parameters/carve_mb 2>/dev/null || echo 8156)"
  # Not loaded at all: its load at boot failed (after a kernel update fki.ko was still the old kernel's, until the build
  # above). Then with what xnulinux-fki.service loads it with, which is where a host's own carve-out is written down.
  if [ ! -d /sys/module/fki ]; then
    # (no such unit on a host where fki.ko is loaded by hand: sed's failure must not end the script here, under set -e)
    UNIT_ARGS=$(sed -n 's|^ExecStart=.*/fki-ko/fki\.ko  *||p' /etc/systemd/system/xnulinux-fki.service 2>/dev/null | head -1 || true)
    [ -z "$UNIT_ARGS" ] || CARVE=$UNIT_ARGS
  fi
  # (an fki.ko from before cpu_list, or slots, has none: set -e must not stop here)
  CPULIST=$(tr -d '\n' 2>/dev/null < /sys/module/fki/parameters/cpu_list || true); [ -z "$CPULIST" ] || CARVE="$CARVE cpu_list=$CPULIST"
  SLOTS=$(cat /sys/module/fki/parameters/slots 2>/dev/null || true); [ -z "$SLOTS" ] || CARVE="$CARVE slots=$SLOTS"
  # srcversion is empty on both sides on a kernel without CONFIG_MODULE_SRCVERSION_ALL: not loaded is its own test
  SRCVERSION=$(modinfo -F srcversion fki-ko/fki.ko)
  if [ ! -d /sys/module/fki ] || [ "$(cat /sys/module/fki/srcversion 2>/dev/null)" != "$SRCVERSION" ]; then
    ! others || { echo "xnulinux-boot.sh: fki.ko changed, and other slots' hosted systems run on the loaded one: stop them first" >&2; exit 1; }
    sudo systemctl stop xnudrmd 2>/dev/null || true	# it holds fki's /dev/xnu-hostcall
    sudo rmmod fki 2>/dev/null || true
    sudo insmod fki-ko/fki.ko $CARVE ${FKI_ARGS:-}
  fi
fi
[ "$(cat /sys/module/fki/parameters/carve_mb 2>/dev/null)" != 0 ] ||
  echo "fki has no carve-out (scripts/vm-install-fki-service.sh): the allocation from CMA may fail" >&2
if [ -n "$SLOT_ARG" ]; then
  S=$(cat /sys/module/fki/parameters/slots 2>/dev/null || echo 1)
  [ "$SLOT" -lt "$S" ] || { echo "xnulinux-boot.sh: fki.ko has $S slot(s): --slot $SLOT needs it loaded with slots=$((SLOT + 1)) or more" >&2; exit 1; }
  bash scripts/vm-net-up.sh "xnu$SLOT" $((77 + SLOT))
else
  bash scripts/vm-net-up.sh
fi

# the hosted system's files on the host: the input queue, the framebuffer xnu.ko writes, the keystore (its console's
# input is no file: what is written to /dev/xnu-chan0, fki's channel 0, while it runs); headless: the keystore only
IO=()
[ "$HEADLESS" = 1 ] || { : > "$INPUT_IN"; : > "$FB_DUMP"; IO=(input_in="$INPUT_IN" fb_dump="$FB_DUMP"); }
# KEEP_KEYSTORE=1 keeps it across boots (a long-lived desktop disk whose keychain/Data Protection items are sealed under
# it, e.g. an iOS Simulator guest); default: fresh each boot, as the disk was made (persisting it: production.md)
if [ "${KEEP_KEYSTORE:-0}" = 1 ] && [ -s "$KEYSTORE" ]; then :; else rm -f "$KEYSTORE"; truncate -s 1M "$KEYSTORE"; fi
# XNU's DRAM is one physically contiguous block (GBs): from fki's carve-out, memory Linux does not have, or else from CMA,
# for which the page cache is freed and memory compacted first (and at every retry: with the carve-out too small for
# RAM_MB, CMA is what is left). Right after the VM boots the allocation can still fail with the area free (a page in the
# way not yet migratable): wait and try again, for up to three minutes.
# Linux's device interrupts off the CPUs XNU takes (0..CPUS-1): a CPU running XNU's kernel holds Linux's interrupts
# until it next calls the host, so a disk completion routed there waits that long, and with several XNU CPUs one waiting
# for another's I/O can wait for good (as a hypervisor keeps device interrupts off its vCPUs' cores).
NCPU=$(nproc --all)
HOSTCPUS=	# Linux's CPUs that XNU does not take
# XNU's CPUs: Linux CPUs 0..CPUS-1, or the first CPUS of fki's cpu_list; slot N's: N*CPUS+1 on
XCPUS=$(tr -d '\n' 2>/dev/null < /sys/module/fki/parameters/cpu_list || true)
if [ -n "$SLOT_ARG" ]; then
  [ $(((SLOT + 1) * CPUS)) -lt "$NCPU" ] ||
    { echo "xnulinux-boot.sh: slot $SLOT of $CPUS CPUs is Linux's CPUs $((SLOT * CPUS + 1))-$(((SLOT + 1) * CPUS)): this host has $NCPU" >&2; exit 1; }
  XCPUS=$(seq -s, $((SLOT * CPUS + 1)) $(((SLOT + 1) * CPUS)))
  XNU_ARGS="slot=$SLOT cpu_list=$XCPUS ${XNU_ARGS:-}"
fi
if [ "$NCPU" -gt "$CPUS" ]; then
  # with other slots running: off this slot's CPUs as well, from where those starts left them
  MASK=$(python3 -c "
l = [int(c) for c in '$XCPUS'.split(',') if c][:$CPUS] or list(range($CPUS))
m = int('$(others && tr -d ',\n' < /proc/irq/default_smp_affinity || true)' or 'f' * ($NCPU // 4 + 1), 16) & ((1 << $NCPU) - 1)
for c in l: m &= ~(1 << c)
h = format(m, 'x')	# Linux reads a CPU mask in comma-separated groups of 32 bits
print(','.join(reversed([h[max(i - 8, 0):i] for i in range(len(h), 0, -8)])))")
  # what they were, for the stop or the end of the run to give back (kept when a start finds it there: the values are the first start's)
  [ -s /run/xnu-irq-affinity ] || for f in /proc/irq/default_smp_affinity /proc/irq/*/smp_affinity; do echo "$f $(cat "$f" 2>/dev/null)"; done | sudo tee /run/xnu-irq-affinity >/dev/null
  echo "$MASK" | sudo tee /proc/irq/default_smp_affinity >/dev/null 2>&1 || true
  for f in /proc/irq/*/smp_affinity; do echo "$MASK" | sudo tee "$f" >/dev/null 2>&1 || true; done
  HOSTCPUS=$(python3 -c "print(','.join(str(c) for c in range($NCPU) if 0x${MASK//,/} >> c & 1))")
fi
# XNU's CPUs stay out of Linux's deep idle states: a hosted CPU with nothing to run sleeps in Linux, and waking it from
# one (a thread made runnable on another CPU: every Mach message) took 0.6 ms on average on a DGX Spark, 10 us without.
XLIST=$(python3 -c "print(' '.join(str(c) for c in ([int(c) for c in '$XCPUS'.split(',') if c][:$CPUS] or list(range($CPUS)))))")
for c in $XLIST; do
  for f in /sys/devices/system/cpu/cpu$c/cpuidle/state[1-9]*/disable; do [ -e "$f" ] && echo 1 | sudo tee "$f" >/dev/null 2>&1 || true; done
done
# Start xnudrmd BEFORE insmod xnu.ko and wait until it has opened /dev/xnu-hostcall and is serving:
# fast-booting guests (e.g. 16K pages) can open XnuDrm within ~4-5 s of insmod; restarting xnudrmd after
# insmod kills live DRM/Venus clients out from under WindowServer. Never restart xnudrmd while XNU runs.
[ "$SLOT" != 0 ] || sudo systemctl stop xnudrmd 2>/dev/null || true
[ "$SLOT" != 0 ] || sudo systemctl reset-failed xnudrmd 2>/dev/null || true
if [ "$GPU" = remote ]; then
  # The renderer is another machine's (gpu/xnu-m2v-remote: xm2v-server there). xm2v-relay takes xnudrmd's place on the
  # host-call device and carries the hosted system's Metal calls to it; the boot-arg tells the hosted system's
  # libxnu_m2v to send them. With no relay the system would have no Metal device at all: no boot without it.
  : "${GPU_REMOTE:?GPU=remote needs GPU_REMOTE=host:port (the machine that runs xm2v-server)}"
  bash gpu/xnu-m2v-remote/build.sh relay
  sudo systemd-run -q --unit xnudrmd --collect ${HOSTCPUS:+-p CPUAffinity="$HOSTCPUS"} "$PWD/gpu/xnu-m2v-remote/xm2v-relay" "${GPU_REMOTE%:*}" "${GPU_REMOTE##*:}"
  DRM_READY=0
  DRM_INV=$(systemctl show -p InvocationID --value xnudrmd 2>/dev/null || true)	# this start's lines, not an earlier one's
  for _ in $(seq 1 50); do
    if [ -n "$DRM_INV" ] && sudo journalctl _SYSTEMD_INVOCATION_ID="$DRM_INV" -q --no-pager 2>/dev/null | grep "xm2v-relay: serving" >/dev/null; then
      DRM_READY=1; break
    fi
    DRM_STATE=$(systemctl show -p ActiveState --value xnudrmd 2>/dev/null || true)
    [ "$DRM_STATE" = active ] || [ "$DRM_STATE" = activating ] || break
    sleep 0.1
  done
  [ "$DRM_READY" = 1 ] || { echo "gpu: xm2v-relay did not start (journalctl -u xnudrmd)" >&2; sudo systemctl stop xnudrmd 2>/dev/null || true; exit 1; }
  echo "gpu: the renderer is $GPU_REMOTE (xm2v-relay: journalctl -u xnudrmd)"
  BOOTARGS="$BOOTARGS xm2v-remote=1"
elif [ "$GPU" != off ] && [ -e /dev/dri/renderD128 ]; then
  make -s -C gpu/xnu-drm >/dev/null
  # off XNU's CPUs, the render server it starts too: a thread woken on a CPU that XNU holds runs when XNU next calls the host
  sudo systemd-run -q --unit xnudrmd --collect ${HOSTCPUS:+-p CPUAffinity="$HOSTCPUS"} "$PWD/gpu/xnu-drm/xnudrmd"
  DRM_READY=0
  DRM_INV=$(systemctl show -p InvocationID --value xnudrmd 2>/dev/null || true)
  for _ in $(seq 1 100); do
    if [ -n "$DRM_INV" ] && sudo journalctl _SYSTEMD_INVOCATION_ID="$DRM_INV" -q --no-pager 2>/dev/null | grep "xnudrmd: serving" >/dev/null; then
      DRM_READY=1; break
    fi
    DRM_STATE=$(systemctl show -p ActiveState --value xnudrmd 2>/dev/null || true)
    [ "$DRM_STATE" = active ] || [ "$DRM_STATE" = activating ] || break
    sleep 0.1
  done
  if [ "$DRM_READY" = 1 ]; then
    echo "gpu: xnudrmd ready on /dev/dri/renderD128 (journalctl -u xnudrmd)"
    # The virglrenderer backend's shared memory is Linux's 4 KB pages, wherever they are: XnuDrm cannot map them into a
    # task whose VM pages are 16 KB (xnu.ko's default), so the hosted system gets 4 KB VM pages (override: XNU_ARGS)
    if sudo journalctl _SYSTEMD_INVOCATION_ID="$DRM_INV" -q --no-pager 2>/dev/null | grep "serving virglrenderer" >/dev/null; then
      VM16K=vm16k=0
    fi
    # GPU name for System Information (override: GPU_MODEL=)
    GPU_MODEL=${GPU_MODEL:-$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1 || true)}
  else
    echo "gpu: xnudrmd did not become ready within 10 s (journalctl -u xnudrmd); continuing with GPU=off" >&2
    sudo systemctl stop xnudrmd 2>/dev/null || true
  fi
fi
# Chip name for System Information (override: SOC_NAME=)
XCPU0=$(echo "$XCPUS" | cut -d, -f1); XCPU0=${XCPU0:-0}
SOC_NAME=${SOC_NAME:-$(lscpu -e=CPU,MODELNAME 2>/dev/null | awk -v c="$XCPU0" '$1 == c { $1 = ""; sub(/^ +/, ""); print }' || true)}
[ "$SOC_NAME" = - ] && SOC_NAME=	# lscpu's "-": the CPU has no model name (a guest)
# Cache sizes, from Linux's (the firmware's tables) for XNU's first CPU: a hypervisor that traps CCSIDR_EL1 can report a
# made-up geometry (one set, so a 256-byte L1 data cache), which XNU would publish as hw.l1dcachesize and
# friends (xnu-patches/0024). Given in BOOTARGS already: those.
host_cache_args() {
  local d sz out=
  for d in /sys/devices/system/cpu/cpu"$XCPU0"/cache/index*; do
    [ -r "$d/size" ] && [ -r "$d/level" ] && [ -r "$d/type" ] || continue
    sz=$(cat "$d/size")
    case $sz in *K) sz=$((${sz%K} * 1024));; *M) sz=$((${sz%M} * 1048576));; *[!0-9]*|'') continue;; esac
    case $(cat "$d/level")/$(cat "$d/type") in
      1/Instruction) out="$out xnu-cache-l1i=$sz";; 1/Data) out="$out xnu-cache-l1d=$sz";; 2/Unified) out="$out xnu-cache-l2=$sz";;
    esac
  done
  echo "${out# }"
}
case " $BOOTARGS " in *" xnu-cache-"*) ;; *) CACHE_ARGS=$(host_cache_args); BOOTARGS="$BOOTARGS${CACHE_ARGS:+ $CACHE_ARGS}";; esac
# Serial number and ECID, from the disk's boot UUID: each disk is a machine of its own (its UDID and hardware UUID come
# from the ECID), the same at every start
ID=$(printf %s "$BOOT_UUID" | sha256sum | tr a-f A-F)
SERIAL=${SERIAL:-XN${ID:0:10}}; ECID=${ECID:-0x${ID:10:12}}
# Memory type and maker, from the firmware's memory devices
DMI=$(sudo dmidecode -t 17 2>/dev/null || true)
dmi() { awk -F': ' -v k="$1" '$1 ~ "^[ \t]*" k "$" && $2 !~ /^(Unknown|Other|Not Specified|Not Provided|To Be Filled.*)?$/ { print $2; exit }' <<< "$DMI"; }
DRAM_TYPE=${DRAM_TYPE:-$(dmi Type)}; DRAM_VENDOR=${DRAM_VENDOR:-$(dmi Manufacturer)}
# The disk's medium, from the block device under it
DISK_DEV=$DISK; [ -b "$DISK_DEV" ] || DISK_DEV=$(findmnt -no SOURCE -T "$DISK" 2>/dev/null || true)
case $(lsblk -dno ROTA "$DISK_DEV" 2>/dev/null | tr -d ' ' || true) in
  0) DISK_MEDIUM=${DISK_MEDIUM:-Solid State};;
  1) DISK_MEDIUM=${DISK_MEDIUM:-Rotational};;
esac
NAMES=("serial=$SERIAL" "ecid=$ECID")
[ -n "${SOC_NAME:-}" ] && NAMES+=("soc_name=\"$SOC_NAME\"")
[ -n "${GPU_MODEL:-}" ] && NAMES+=("gpu_model=\"$GPU_MODEL\"")
[ -n "${DRAM_TYPE:-}" ] && NAMES+=("dram_type=\"$DRAM_TYPE\"")
[ -n "${DRAM_VENDOR:-}" ] && NAMES+=("dram_vendor=\"$DRAM_VENDOR\"")
[ -n "${DISK_MEDIUM:-}" ] && NAMES+=("disk_medium=\"$DISK_MEDIUM\"")
# mode=3: the kernel collection; the run lasts until the hosted system halts.
# insmod returns when the run ends: it runs detached, its output in /var/tmp/xnu-insmod.log (slot N: xnu-insmod-N.log).
START=$(date +%s)	# the run's log (--wait) starts here, so a failure while xnu.ko loads is in it
if [ -n "$COW_ARG" ]; then
  trap '[ -d /sys/module/$MOD ] || cow_down' EXIT	# a start that ends without a hosted system leaves no snapshot behind
  DISK=$(cow_up "$DISK" "$COW_ARG") || exit 1
  echo "disk: $DISK (writes to $COW_ARG)"
fi
# With --slot the kernel log and the page cache are every hosted system's: what this start says is after its own mark
MARK="xnulinux-boot: slot $SLOT starts ($$ $START)"
GLOG=; [ "$SLOT" = 0 ] || GLOG="g$SLOT "	# slot N's xnu.ko lines start "fki: gN xnu: " (slot 0's "fki: xnu: ")
ring() { if [ -n "$SLOT_ARG" ]; then sudo dmesg | sed -n "/$MARK/,\$p"; else sudo dmesg; fi; }
for try in 1 2 3 4 5 6 7 8 9; do
  if [ -n "$SLOT_ARG" ]; then echo "$MARK" | sudo tee -a /dev/kmsg >/dev/null
  else
    if [ $try != 1 ] || [ "$(cat /sys/module/fki/parameters/carve_mb 2>/dev/null || echo 0)" = 0 ]; then
      sync; echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null; echo 1 | sudo tee /proc/sys/vm/compact_memory >/dev/null
    fi
    sudo dmesg -C
  fi
  # shellcheck disable=SC2024 # (the log is the caller's file, written as the caller)
  sudo setsid nohup insmod $KO mode=3 cpus="$CPUS" ram_mb="$RAM_MB" image="$IMAGE" \
    ${TRUSTCACHE:+trustcache="$TRUSTCACHE"} disk="$DISK" root_uuid="$ROOT_UUID" boot_uuid="$BOOT_UUID" preboot_uuid="$BOOT_UUID" \
    "${IO[@]}" keystore="$KEYSTORE" bootargs="\"$BOOTARGS\"" "${NAMES[@]}" ${VM16K:-} ${XNU_ARGS:-} \
    > $INSMOD_LOG 2>&1 < /dev/null 9>&- &
  flock -u 9
  # how the start went: XNU's DRAM allocated (the run goes on) or not (insmod returns at once), looked at every 0.1 s
  # for up to 5 s; a fixed wait of 5 s was most of a start
  for _ in $(seq 1 50); do
    pgrep -f "insmod $KO" >/dev/null || break
    ! ring | grep -a "fki: ${GLOG}xnu: contiguous DRAM at phys" >/dev/null || break
    sleep 0.1
  done
  if ring | grep -aE "fki: carve-out .* (overlaps|is not all RAM)" >/dev/null; then	# a configuration error: no retry
    ring | grep -aE "fki: carve-out .* (overlaps|is not all RAM)" >&2
    sudo systemctl stop xnudrmd 2>/dev/null || true
    exit 1
  fi
  ring | grep -a "fki: ${GLOG}xnu: contiguous allocation failed" >/dev/null || break
  [ -z "$SLOT_ARG" ] || { echo "xnulinux-boot.sh: no DRAM for slot $SLOT in fki's carve-out" >&2; exit 1; }	# its part of the carve-out, all there is
  if [ $try = 9 ]; then
    echo "no contiguous memory for XNU (CMA: $(grep CmaFree /proc/meminfo))" >&2
    sudo systemctl stop xnudrmd 2>/dev/null || true
    exit 1
  fi
  echo "no contiguous memory for XNU yet: trying again in 20 s"; sleep 20
done
# insmod gone and no xnu.ko: it did not load (no disk or collection, a parameter out of range)
if ! pgrep -f "insmod $KO" >/dev/null && [ ! -d /sys/module/$MOD ]; then
  # with what xnu.ko itself said last: insmod only has the error number's words, and for a file xnu.ko did not find (the
  # collection, the trust cache, the disk: -2) those are "Unknown symbol in module"
  echo "xnu.ko did not load: $(cat $INSMOD_LOG)" >&2
  # (xnu.ko said nothing when Linux itself refused the load, as for a parameter longer than it takes: grep's status
  # must not end the script here, before the GPU bridge is stopped)
  { ring | grep -aE "fki: (g$SLOT )?xnu: " | tail -3 | sed 's/^\[[^]]*\] */  /' >&2; } || true
  if [ $WAIT = 0 ]; then
    [ "$SLOT" != 0 ] || sudo systemctl stop xnudrmd 2>/dev/null || true
    exit 1
  fi
  # --wait has said why as well, and goes on to keep the run's log and to end with 3, as for any run that ended
else
  echo "booting: console scripts/xnu-console.sh, screen tools/hosted/fb2png.py $FB_DUMP${SLOT_ARG:+ (slot $SLOT: $CHAN0)}"
  [ $WAIT = 1 ] || exit 0
fi

# --wait: until the run ends (insmod returns), then keep its kernel log and say how it ended: 0 a halt (from inside, or
# a stop asked for), 2 an XNU panic, 4 a restart the hosted system asked for, 3 the run ended otherwise
collect() {	# the run's kernel log, kept; the status says how it ended
  local LOGDIR=/var/log/xnulinux LOG
  # insmod has returned but xnu.ko stays loaded after a run that ended by itself (a panic, a halt): unload it, or the
  # next start (systemd's restart after a panic) finds it and refuses
  # (a stop that was asked for unloads it as well: whichever of the two gets there second finds it gone)
  if [ -d /sys/module/$MOD ]; then sudo rmmod $MOD 2>/dev/null || [ ! -d /sys/module/$MOD ] || echo "$MOD.ko did not unload" >&2; fi
  [ "$SLOT" != 0 ] || sudo systemctl stop xnudrmd 2>/dev/null || true
  cow_down
  # XNU's CPUs are Linux's again, as after a stop: a run that ended by itself otherwise left them out of the deep idle states
  if ! others; then
    for f in /sys/devices/system/cpu/cpu*/cpuidle/state[1-9]*/disable; do [ -e "$f" ] && echo 0 | sudo tee "$f" >/dev/null 2>&1 || true; done
    irqs_back
  fi
  sudo mkdir -p "$LOGDIR"
  LOG=$LOGDIR/run$SFX-$(date -d @"$START" +%Y%m%d-%H%M%S).log
  # (no line of fki's at all when xnu.ko did not load: set -e must not end the script here, before it says how the run ended)
  # (with --slot: this slot's lines, its xnu.ko's ("fki: gN " first for N 1 and up) and fki's about the slot)
  { cat $INSMOD_LOG; sudo journalctl -k -q -o short-monotonic --no-pager --since @"$START" | grep -a "fki:" |
    if [ -z "$SLOT_ARG" ]; then cat; elif [ "$SLOT" = 0 ]; then grep -av "fki: g[1-7] "; else grep -aE "fki: (g$SLOT |slot ${SLOT}[: ])"; fi || true; } |
    sudo tee "$LOG" >/dev/null
  ls -1t "$LOGDIR"/run$SFX-*.log | tail -n +21 | xargs -r sudo rm -f	# the last 20 runs
  # how it ended is in xnu.ko's own lines, not in what the hosted console printed (the log has those too: a console that
  # showed the words "XNU panic" turned a clean shutdown into a panic, and systemd started the system again)
  # (grep -c, not -q: under pipefail the first grep, cut off by an early -q, fails with SIGPIPE on a long log)
  said() { grep -av "fki: \(g[1-7] \)\?darwin console: " "$LOG" | grep -ac "$1" >/dev/null; }
  if said "XNU panic"; then echo "the hosted system panicked: $LOG" >&2; return 2; fi
  # shut down from inside (shutdown -h, the Apple menu): a halt is a clean end; a restart ends with 4 for systemd to start it again
  # (checked before the stop: the other CPUs log "run stopped by the host" as they leave after it)
  if said "xnu: the hosted system halted"; then echo "the hosted system shut down: $LOG"; return 0; fi
  if said "xnu: the hosted system asked for a restart"; then echo "the hosted system restarts: $LOG"; return 4; fi
  if [ "${1:-}" = stopped ] || said "run stopped by the host"; then echo "the hosted system stopped: $LOG"; return 0; fi
  echo "the run ended: $LOG" >&2; return 3
}
# systemctl stop: ExecStop (xnulinux-boot.sh stop) ends the run, then systemd sends this script SIGTERM
trap 'while pgrep -f "insmod $KO" >/dev/null; do sleep 1; done; collect stopped; exit $?' TERM
while pgrep -f "insmod $KO" >/dev/null; do sleep 2 & wait $!; done
collect; exit $?
