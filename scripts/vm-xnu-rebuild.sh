#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
# Inside the VM: apply xnulinux's XNU patches to the k27 tree, rebuild the kernel incrementally, build xnulinux's kexts,
# and (when the macOS 27.2 kernelcache is there) relink the kernel collection with Apple's kexts. The kernel's segment slots
# inside the collection (k27/segaddrs.sh) follow the kernel's size: when kc27-layout.py moves them, the kernel is linked again.
#
# The kernel's pages are the host's translation granule (its page tables are the ones the hardware walks): on a host with
# 16 KB pages (or XNU_16K=1) the 16 KB build (xnu-patches 0026), installed as xnu/kc16k.bin and xnu/kernel16k.macho beside
# the 4 KB build's kc.bin and kernel.macho. The two share the object tree: switching rebuilds every object that includes
# the board configuration.
set -e -o pipefail	# a failed kernel build stops here: never repackage the previous kernel
POC=${POC:-$(cd "$(dirname "$0")/.." && pwd)}	# this repository: its patches, kexts and linker
cd ~/w/dvm
# A release kit uses a temporary kernelcache for slot placement and leaves the combined link to the user.
KC=${KERNELCACHE_FOR_KIT:-out/kc/kc27.bin}
if [ -n "${KERNELCACHE_FOR_KIT:-}" ] && [ ! -s "$KC" ]; then
  echo "$KC: missing kernelcache for kit slot placement" >&2
  exit 1
fi
export PATH=$PATH:/usr/lib/llvm-21/bin
T=out/k27/xnu
case ${XNU_16K:-$([ "$(getconf PAGESIZE)" = 16384 ] && echo 1 || echo 0)} in
  1) G16=1; FW=16k;;
  0) G16=0; FW=;;
  *) echo "XNU_16K is 0 or 1, not '$XNU_16K'" >&2; exit 2;;
esac
# AMFI in the collection stays as Apple shipped it unless asked (scripts/kc-amfi-platform.py): AMFI_PLATFORM=N writes N
# as the code-signature platform version it expects, AMFI_VERSION_RESTRICTION=off makes its version-restriction check allow
AMFI=()
case ${AMFI_PLATFORM:-} in
  '') ;;
  [1-9]|[1-9][0-9]) AMFI+=(--platform "$AMFI_PLATFORM");;
  *) echo "AMFI_PLATFORM is an integer from 1 to 99 or unset, not '$AMFI_PLATFORM'" >&2; exit 2;;
esac
case ${AMFI_VERSION_RESTRICTION:-} in
  '') ;;
  off) AMFI+=(--allow-version-restriction);;
  *) echo "AMFI_VERSION_RESTRICTION is off or unset, not '$AMFI_VERSION_RESTRICTION'" >&2; exit 2;;
esac
# back to the tree's own sources: every file the patches touched last time (.linux64-patched) or touch now, then the
# patches again. A file that comes out as it was keeps its old time, so the build recompiles only what changed (assert.h
# and cpu_data.h are included everywhere: touching them rebuilds the whole kernel)
P="$POC/xnu-patches"
FILES=$(cat $T/.linux64-patched 2>/dev/null; grep -h '^+++ b/' "$P"/*.patch | sed 's|^+++ b/||')
SNAP=$(mktemp -d)
for f in $FILES; do [ -e $T/$f ] && mkdir -p $SNAP/$(dirname $f) && cp -p $T/$f $SNAP/$f; done
for f in $FILES; do git -C $T checkout -q -- $f 2>/dev/null || rm -f $T/$f; done
for p in "$P"/*.patch; do git -C $T apply "$p"; echo "applied $(basename "$p")"; done
for f in $FILES; do [ -e $SNAP/$f ] && cmp -s $SNAP/$f $T/$f && touch -r $SNAP/$f $T/$f; done
rm -rf $SNAP
grep -h '^+++ b/' "$P"/*.patch | sed 's|^+++ b/||' > $T/.linux64-patched
# the machine layer's headers (shared with xnu.ko), where every component's sources find them
mkdir -p $T/EXTERNAL_HEADERS/linux64
for h in "$P"/include/*.h; do cmp -s "$h" $T/EXTERNAL_HEADERS/linux64/$(basename "$h") || cp "$h" $T/EXTERNAL_HEADERS/linux64/; done
# the granule the kernel is built for (BCM2837.h), rewritten only when it changes: its time decides what is recompiled
GH=$T/EXTERNAL_HEADERS/linux64/linux64_granule.h
printf '/* written by scripts/vm-xnu-rebuild.sh: 1 for a host with a 16 KB translation granule */\n#define XNU_LINUX64_16K %s\n' $G16 > "$GH.new"
if cmp -s "$GH.new" "$GH"; then rm "$GH.new"; else mv "$GH.new" "$GH"; echo "kernel for the $([ $G16 = 1 ] && echo 16 || echo 4) KB granule"; fi
# the corecrypto interface: xnulinux's own headers and kernel side (xnu-patches/corecrypto) in place of the tree's
# corecrypto, whose files are under Apple's corecrypto internal-use license (0008 drops them from the build). Files that
# come out the same keep their times.
mirror() {	# mirror SRC DST: DST holds exactly SRC's files
  mkdir -p "$2"
  for f in $(ls -A "$2"); do [ -e "$1/$f" ] || rm -rf "$2/$f"; done
  for f in $(ls -A "$1"); do cmp -s "$1/$f" "$2/$f" || cp "$1/$f" "$2/$f"; done
}
rm -rf $T/osfmk/corecrypto $T/osfmk/arm64/corecrypto
mirror "$P"/corecrypto/include/corecrypto $T/EXTERNAL_HEADERS/corecrypto
mirror "$P"/corecrypto/kernel $T/osfmk/xnulinux_crypto
# each link must leave a fresh, whole copy of the kernel it linked: build-kernel27.sh ends with an ls, so a failed cp returns 0
U=out/k27/obj/DEVELOPMENT_ARM64_BCM2837/mach.development.bcm2837.unstripped.noctf
# and the link error looked for below is this build's: the helper may stop before it writes a new log
kbuild() { rm -f out/k27/kernel-k27.macho out/k27/build-raw.log; JOBS=12 bash k27/build-kernel27.sh 2>&1 | tail -"$1" || return
  cmp -s "$U" out/k27/kernel-k27.macho || { echo "the kernel was not copied whole from $U" >&2; return 2; }; }
same() { local c=0; cmp -s "$1" "$2" || c=$?; [ $c -le 1 ] || { echo "cannot compare $1 with $2" >&2; exit 2; }; return $c; }
SLOT_TMP=$(mktemp -d); trap 'rm -rf "$SLOT_TMP"' EXIT	# the old slots (segaddrs.sh and the .json the layout tools write beside it)
cp k27/segaddrs.sh "$SLOT_TMP/before.sh"; if [ -e k27/segaddrs.json ]; then cp k27/segaddrs.json "$SLOT_TMP/before.json"; fi
restore() { cp "$SLOT_TMP/before.sh" k27/segaddrs.sh || true; rm -f out/k27/kernel-k27.macho k27/segaddrs.json
  if [ -e "$SLOT_TMP/before.json" ]; then cp "$SLOT_TMP/before.json" k27/segaddrs.json || true; fi; }
t=$SECONDS; PROBE=
if ! kbuild 15; then
  # a kernel that outgrew its slots: ld64 links segments that -segaddr lays over each other without a word, then reads
  # pointers from the wrong one (an assertion in writeAtoms). Its sizes come from a link without slots, its slots from
  # them, then the real link. Only a failed link is retried; until the real link is done, an exit puts the old slots
  # back and leaves no kernel, so the probe's kernel is never installed or packaged
  grep -aq 'linker command failed' out/k27/build-raw.log || exit 2
  echo "kernel link failed: linking it without slots for its sizes, then laying it out again"
  trap 'restore; rm -rf "$SLOT_TMP"' EXIT
  printf 'echo -n "-Wl,-rename_section,__TEXT,__cstring,__TEXT_EXEC,__cstring -Wl,-image_base,0xfffffff007004000"\n' > k27/segaddrs.sh
  cp k27/segaddrs.sh "$SLOT_TMP/probe.sh"; PROBE=1
  kbuild 3
fi
echo "kernel: $((SECONDS - t)) s"
sudo mkdir -p /lib/firmware/xnu	# where xnu.ko takes the kernel and the collection from: a new host has none
if [ -e "$KC" ]; then
  python3 k27/kc27-layout.py "$KC" out/k27/kernel-k27.macho --write k27/segaddrs.sh | tail -2
elif [ -e "$POC"/scripts/free-kc/kernel-slots.py ]; then
  # no kernelcache to lay the kernel's slots out by: the same slots from layout numbers (scripts/free-kc/layout.json).
  # Without this the kernel kept macOS-DroidVM's committed slots, too small for it: __TEXT_EXEC was linked over __KLD
  python3 "$POC"/scripts/free-kc/kernel-slots.py "$POC"/scripts/free-kc/layout.json out/k27/kernel-k27.macho --write k27/segaddrs.sh | tail -1
fi
[ -n "$PROBE" ] && same "$SLOT_TMP/probe.sh" k27/segaddrs.sh && { echo "no layout tool to give the kernel new slots" >&2; exit 2; }
if [ -n "$PROBE" ] || ! same "$SLOT_TMP/before.sh" k27/segaddrs.sh; then
  echo "kernel slots moved: linking the kernel again"
  kbuild 3
fi
rm -rf "$SLOT_TMP"; trap - EXIT	# its own name: free-kc/lib.sh, sourced below, sets W to its workspace
# xnulinux's own kexts (kexts/*/NAME.json + NAME.cpp), built against the k27 kernel's objects. With or without Apple's
# kernelcache: the collection without Apple's kexts (scripts/free-kc/build.sh) links XnuCPU, XnuDisk, XnuDrm and XnuChan
# too, and compiles its kexts against build/netinc; with the kernelcache they are linked into the collection below
NATIVE=()
# IONetworkingFamily's kernel headers (IOKit/network/*.h) for XnuEthernet: Apple's open source IONetworkingFamily-188 (APSL,
# fetched here, not kept in the repository), whose __PRIVATE_SPI__ declarations name the reserved slots 2-5 the shipped family
# uses (the SDK's headers leave slot 5 a reserved stub the collection does not export)
NETINC="$POC/build/netinc"; NETSRC="$POC/build/IONetworkingFamily-188"; mkdir -p "$NETINC/IOKit"
[ -e "$NETSRC/IOEthernetController.h" ] || git clone -q --depth 1 --branch IONetworkingFamily-188 https://github.com/apple-oss-distributions/IONetworkingFamily.git "$NETSRC"
ln -sfn "$NETSRC" "$NETINC/IOKit/network"
# IOHIDFamily's kernel headers (IOKit/hid/*.h) for XnuInput and IOStorageFamily's (IOKit/storage/*.h) for XnuDisk: the SDK's
# Kernel.framework has them
for h in toolchains/sdks/*.sdk/System/Library/Frameworks/Kernel.framework/Headers/IOKit/hid; do
  [ -e $h/IOHIDDevice.h ] && { ln -sfn $PWD/$h "$NETINC/IOKit/hid"; ln -sfn $PWD/$h/../hidsystem "$NETINC/IOKit/hidsystem"; ln -sfn $PWD/$h/../hidevent "$NETINC/IOKit/hidevent"; ln -sfn $PWD/$h/../graphics "$NETINC/IOKit/graphics"; ln -sfn $PWD/$h/../storage "$NETINC/IOKit/storage"
    ln -sfn $PWD/${h%%/System/*}/usr/include/TargetConditionals.h "$NETINC/TargetConditionals.h"
    ln -sfn $PWD/$h/../../HIDDriverKit "$NETINC/HIDDriverKit"; break; }	# IOHIDDevice.h includes HIDDriverKit/IOHIDDevice.h
done
for j in "$POC"/kexts/*/*.json; do
  [ -e "$j" ] || continue
  n=$(basename "$j" .json)
  # a kext that does not build is left out of the collection (reported), not the whole rebuild
  python3 scripts/build-native-kext.py $n "$(dirname "$j")/$n.cpp" -I "$NETINC" -I "$POC/kexts/include" --obj ${KEXT_OBJ:-k27-obj} || { echo "kext $n failed to build: left out"; continue; }
  NATIVE+=("$j")
done
if [ -e "$KC" ]; then
  # the NFS client, com.apple.kext.triggers and com.apple.filesystems.nfs, from Apple's open sources as kc-free.bin has
  # them (scripts/free-kc/lib.sh), not from the kernelcache: Apple's prelinked nfs sits at a fixed address inside the
  # kernel's __TEXT_EXEC slot once the hosted kernel outgrows Apple's, and a kext kept from the kernelcache cannot move
  . "$POC"/scripts/free-kc/lib.sh
  nfs_kexts
  NATIVE+=("$O/specs/triggers.json" "$O/specs/nfs.json")
  printf '%s\n' "${NATIVE[@]}" > out/k27/natives.txt	# the kexts of ours in this collection, for scripts/apple-kc/package.sh
fi
if [ -e "$KC" ] && [ -z "${KERNELCACHE_FOR_KIT:-}" ]; then
  # the collection (scripts/kclink): the kernel, xnulinux's kexts, and the Apple kexts of scripts/apple-kc/keep.txt from
  # macOS 27.2's kernelcache
  t=$SECONDS
  python3 "$POC"/scripts/kclink/kclink.py "$KC" out/k27/kernel-k27.macho out/k27/kc-k27.bin \
    --keep $(grep -v '^#' "$POC"/scripts/apple-kc/keep.txt) --native "${NATIVE[@]}" \
    --rebind $(grep -v '^#' "$POC"/scripts/apple-kc/rebind.txt) > out/k27/kclink.log 2>&1 ||
    { tail -5 out/k27/kclink.log; echo "kclink failed: out/k27/kclink.log"; exit 1; }
  grep -E '^wrote|vtable check' out/k27/kclink.log; echo "collection: $((SECONDS - t)) s"
  # AMFI is patched only for a system disk older than the collection's macOS, when asked (AMFI above): a disk of the
  # same build needs neither change, and with nothing asked the tool says so and leaves the collection as it is
  python3 "$POC"/scripts/kc-amfi-platform.py out/k27/kc-k27.bin "${AMFI[@]}"
  sudo cp out/k27/kc-k27.bin /lib/firmware/xnu/kc$FW.bin
fi
ls -la out/k27/kernel-k27.macho
sudo cp out/k27/kernel-k27.macho /lib/firmware/xnu/kernel$FW.macho
sync	# the VM may be stopped from the host right after (tart/krunkit stop): unsynced pages of the collection would be lost
