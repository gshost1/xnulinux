#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
# scripts/vm-xnu-rebuild.sh on a new host: nothing has made /lib/firmware/xnu yet, and there is no Apple kernelcache
# (out/kc/kc27.bin), which is all the PureDarwin collection (scripts/free-kc/build.sh) is documented to need. The script
# runs as it is on stand-ins: ~/w/dvm is a made-up macOS-DroidVM tree (a git tree for XNU, a build-kernel27.sh that
# writes a "kernel", a build-native-kext.py that writes a kext's objects.json), xnu-patches holds one small patch, and
# sudo runs its command with /lib/firmware inside the sandbox.
. "$(dirname "$0")/lib.sh"
sandbox_repo kexts
P=$T/repo; D=$HOME/w/dvm; X=$D/out/k27/xnu
rm -rf "$P/scripts/kclink"; mkdir -p "$P/scripts/kclink"	# the linker and the AMFI patch: stand-ins that write the collection
cat > "$P/scripts/kclink/kclink.py" <<'EOF'
import sys
a = sys.argv
open(a[3], 'w').write('collection: ' + ' '.join(a[a.index('--native') + 1:a.index('--rebind')]) + '\n'
                      + 'keep: ' + ' '.join(a[a.index('--keep') + 1:a.index('--native')]) + '\n')
print('wrote', a[3])
EOF
# the AMFI patch's stand-in writes the arguments it was given beside the collection
printf 'import sys\nopen(sys.argv[1] + ".amfi-args", "w").write(" ".join(sys.argv[2:]) + "\\n")\n' > "$P/scripts/kc-amfi-platform.py"
# the open-source NFS kexts (scripts/free-kc/lib.sh's nfs_kexts, which fetches and compiles them; free-kc/build.sh's test
# runs it): a stand-in that writes their descriptions where the real one does
cat > "$P/scripts/free-kc/lib.sh" <<'EOF'
W=$HOME/w/free-kc; O=$W/obj	# W as the real lib.sh sets it: the script must not take it for its own
nfs_kexts() { mkdir -p "$O/specs"; for k in triggers nfs; do echo "{\"name\": \"$k\"}" > "$O/specs/$k.json"; done; echo "nfs kexts: built"; }
EOF
# the kernel's slots from layout numbers (scripts/free-kc/kernel-slots.py, which the tree may or may not have yet): a stand-in
SLOTS=$P/scripts/free-kc/kernel-slots.py; mkdir -p "$P/scripts/free-kc"
cat > "$SLOTS" <<'EOF'
import sys
assert sys.argv[1].endswith('scripts/free-kc/layout.json') and sys.argv[2] == 'out/k27/kernel-k27.macho', sys.argv
open(sys.argv[sys.argv.index('--write') + 1], 'w').write('slots from the layout numbers\n'); print('kernel slots: written')
EOF
mkdir -p "$P/xnu-patches/include" "$P/xnu-patches/corecrypto/include/corecrypto" "$P/xnu-patches/corecrypto/kernel" \
  "$P/build/IONetworkingFamily-188" "$X/bsd" "$D/k27" "$D/scripts" "$D/out/kc" "$VM/lib/firmware"
: > "$P/build/IONetworkingFamily-188/IOEthernetController.h"	# as fetched already: the test clones nothing
echo '#define LINUX64 1' > "$P/xnu-patches/include/linux64.h"
echo '/* cc */' > "$P/xnu-patches/corecrypto/include/corecrypto/cc.h"; echo '/* glue */' > "$P/xnu-patches/corecrypto/kernel/glue.c"
printf 'int a;\n' > "$X/bsd/a.c"
git -C "$X" init -q && git -C "$X" add . && git -C "$X" -c user.name=t -c user.email=t@t commit -qm xnu
cat > "$P/xnu-patches/0001-a.patch" <<'EOF'
--- a/bsd/a.c
+++ b/bsd/a.c
@@ -1 +1 @@
-int a;
+int a = 1;
EOF
# like the real one: the link writes U, then a copy of it is the kernel (NOCP=1: the copy does not happen)
U=out/k27/obj/DEVELOPMENT_ARM64_BCM2837/mach.development.bcm2837.unstripped.noctf
cat > "$D/k27/build-kernel27.sh" <<EOF
mkdir -p out/k27/obj/DEVELOPMENT_ARM64_BCM2837; echo kernel > $U; [ -n "\${NOCP:-}" ] || cp $U out/k27/kernel-k27.macho
echo built >> k27/builds; echo "kernel built"
EOF
: > "$D/k27/segaddrs.sh"; echo 'pass' > "$D/k27/kc27-layout.py"
cat > "$D/scripts/build-native-kext.py" <<'EOF'
import os, sys
d = 'out/x12377/native-kexts/' + sys.argv[1]; os.makedirs(d, exist_ok=True)
open(d + '/objects.json', 'w').write('[]\n'); print('kext', sys.argv[1])
EOF
stub sudo <<'EOF'
a=(); for x in "$@"; do case $x in /lib/firmware/*) x=$VM$x;; esac; a[${#a[@]}]=$x; done
exec "${a[@]}"
EOF
kexts=$(cd "$P/kexts" && ls */*.json | sed 's|/.*||' | sort | tr '\n' ' ')
built() { (cd "$D/out/x12377/native-kexts" 2>/dev/null && ls */objects.json | sed 's|/.*||' | sort | tr '\n' ' '); }
F=$VM/lib/firmware/xnu

/bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check 'a host without /lib/firmware/xnu: the script ends well' [ $s = 0 ]
check '... with the kernel installed as /lib/firmware/xnu/kernel.macho' cmp -s "$D/out/k27/kernel-k27.macho" "$F/kernel.macho"
check "without Apple's kernelcache: xnulinux's kexts are built all the same ($kexts)" [ "$(built)" = "$kexts" ]
check '... against build/netinc, which is set up' [ -L "$P/build/netinc/IOKit/network" ]
check '... and no collection of Apple kexts is linked or installed' not test -e "$F/kc.bin" -o -e "$D/out/k27/natives.txt"
check '... nor the NFS kexts that go with them' not grep -q 'nfs kexts: built' "$T/out"
check '... the kernel gets its slots from the layout numbers, there being no kernelcache to take them from' \
  grep -qx 'slots from the layout numbers' "$D/k27/segaddrs.sh"
check '... and is linked again for them, once' [ "$(grep -c built "$D/k27/builds")" = 2 ]
[ $FAILED = 0 ] || sed 's/^/    | /' "$T/out"

# a tree that has no kernel-slots.py: the slots are left as they are and the script ends as well
rm -rf "$D/out/x12377" "$VM/lib/firmware/xnu" "$SLOTS" "$D/k27/builds"; : > "$D/k27/segaddrs.sh"
/bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check 'without kernel-slots.py in the tree: the script ends well, the slots untouched, the kernel linked once' \
  [ $s = 0 -a ! -s "$D/k27/segaddrs.sh" -a "$(grep -c built "$D/k27/builds")" = 1 ]
rm -rf "$VM/lib/firmware/xnu"; echo 'stale kernel' > "$D/out/k27/kernel-k27.macho"	# the last run's
NOCP=1 /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check 'a link whose kernel is not copied: stops, installs nothing (not the last run'"'"'s kernel)' \
  eval '[ $s != 0 ] && [ ! -e "$F/kernel.macho" -a ! -e "$D/out/k27/kernel-k27.macho" ]'
[ $FAILED = 0 ] || sed 's/^/    | /' "$T/out"

rm -rf "$D/out/x12377" "$VM/lib/firmware/xnu"; echo kernelcache > "$D/out/kc/kc27.bin"
/bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check "with the kernelcache: the script ends well, the kexts are built" [ $s = 0 -a "$(built)" = "$kexts" ]
nfs="$HOME/w/free-kc/obj/specs/triggers.json $HOME/w/free-kc/obj/specs/nfs.json"
check '... natives.txt lists them, and the open-source NFS kexts after them, for scripts/apple-kc/package.sh' \
  [ "$(grep -v free-kc/obj/specs "$D/out/k27/natives.txt" 2>/dev/null | sed 's|.*/||; s|\.json$||' | sort | tr '\n' ' ')" = "$kexts" \
    -a "$(grep free-kc/obj/specs "$D/out/k27/natives.txt" | tr '\n' ' ')" = "$nfs " ]
check '... and the collection linked with them is installed as kc.bin' grep -qs "^collection: .*XnuDisk.json .*$nfs\$" "$F/kc.bin"
check "... which keeps Apple's kexts of scripts/apple-kc/keep.txt, but not Apple's prelinked NFS client" \
  eval 'grep -q "^keep: .*com.apple.filesystems.apfs" "$F/kc.bin" && ! grep -q "^keep: .*com.apple.filesystems.nfs" "$F/kc.bin"'
A=$D/out/k27/kc-k27.bin.amfi-args
check "... and AMFI in it is left as it is: nothing asked of kc-amfi-platform.py" eval '[ -e "$A" ] && [ -z "$(cat "$A")" ]'
AMFI_PLATFORM=26 /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check 'AMFI_PLATFORM=26: the platform version is asked for, nothing else' eval '[ $s = 0 ] && [ "$(cat "$A")" = "--platform 26" ]'
AMFI_VERSION_RESTRICTION=off /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check "AMFI_VERSION_RESTRICTION=off: AMFI's version restriction is turned off, nothing else" \
  eval '[ $s = 0 ] && [ "$(cat "$A")" = "--allow-version-restriction" ]'
: > "$D/k27/builds"
AMFI_VERSION_RESTRICTION=on /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check 'AMFI_VERSION_RESTRICTION=on is refused before anything is built' \
  eval '[ $s = 2 ] && grep -q "AMFI_VERSION_RESTRICTION is off or unset" "$T/out" && [ ! -s "$D/k27/builds" ]'
for v in abc 0 100; do
  : > "$D/k27/builds"; : > "$T/calls"; rm -f "$A"
  AMFI_PLATFORM=$v /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
  check "AMFI_PLATFORM=$v is refused before anything is patched, built or installed" \
    eval '[ $s = 2 ] && grep -q "AMFI_PLATFORM is an integer from 1 to 99 or unset, not .$v." "$T/out" && [ ! -s "$D/k27/builds" ] &&
      [ ! -s "$T/calls" ] && ! grep -q "^applied" "$T/out" && [ ! -e "$A" ]'
done
[ $FAILED = 0 ] || sed 's/^/    | /' "$T/out"
rm -f "$D/out/kc/kc27.bin" "$F/kc.bin" "$D/out/k27/kc-k27.bin" "$D/out/k27/natives.txt" "$A"
echo kernelcache > "$T/temporary-kernelcache"
cat > "$D/k27/kc27-layout.py" <<'EOF'
import os, sys
assert sys.argv[1] == os.environ['KERNELCACHE_FOR_KIT']
print('slots read from temporary kernelcache')
EOF
KERNELCACHE_FOR_KIT="$T/temporary-kernelcache" /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check 'kit build: slots come from the supplied kernelcache' eval '[ "$s" = 0 ] && grep -q "slots read from temporary kernelcache" "$T/out"'
check 'kit build: writes native descriptions without linking or installing a mixed collection' \
  eval '[ -s "$D/out/k27/natives.txt" ] && [ ! -e "$F/kc.bin" ] && [ ! -e "$D/out/k27/kc-k27.bin" ]'
KERNELCACHE_FOR_KIT="$T/absent" /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check 'kit build: a missing reference kernelcache is an error' eval '[ "$s" != 0 ] && grep -q "missing kernelcache" "$T/out"'
[ $FAILED = 0 ] || sed 's/^/    | /' "$T/out"

# the 16 KB granule's kernel (XNU_16K=1, as on a host with 16 KB pages): the board configuration's header says so, and the
# kernel is installed beside the 4 KB one, which stays as it was
GH=$X/EXTERNAL_HEADERS/linux64/linux64_granule.h
rm -rf "$VM/lib/firmware/xnu"
XNU_16K=0 /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1
check 'XNU_16K=0: the granule header says 4 KB' grep -qx '#define XNU_LINUX64_16K 0' "$GH"
check '... and the kernel is kernel.macho' [ -e "$F/kernel.macho" -a ! -e "$F/kernel16k.macho" ]
XNU_16K=1 /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check 'XNU_16K=1: the script ends well, the granule header says 16 KB' eval '[ $s = 0 ] && grep -qx "#define XNU_LINUX64_16K 1" "$GH"'
check '... and the kernel is installed as kernel16k.macho' [ -e "$F/kernel16k.macho" ]
touch -d '2001-01-01' "$GH"; XNU_16K=1 /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1
check '... a second 16 KB build leaves the header as it was (nothing recompiled for it)' [ "$(date -r "$GH" +%Y)" = 2001 ]
XNU_16K=2 /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check 'XNU_16K=2 is refused' eval '[ $s = 2 ] && grep -q "XNU_16K is 0 or 1" "$T/out"'
[ $FAILED = 0 ] || sed 's/^/    | /' "$T/out"

# a kernel that outgrew its slots: the link with them fails, so it is linked without slots for its sizes, laid out from
# that kernel, and linked again for the new slots. A failure on the way puts the old slots back and leaves no kernel
cat > "$D/k27/build-kernel27.sh" <<'EOF'
mkdir -p out/k27; echo "built with $(cat k27/segaddrs.sh)" >> k27/builds; [ -z "${EARLY:-}" ] || exit 1	# EARLY: before any log
grep -Eq "${FAIL:-old}" k27/segaddrs.sh && { echo "clang++: error: ${MSG:-linker command failed due to signal}" | tee out/k27/build-raw.log; exit 2; }
U=out/k27/obj/DEVELOPMENT_ARM64_BCM2837/mach.development.bcm2837.unstripped.noctf
echo "linked with $(cat k27/segaddrs.sh)" > $U; : > out/k27/build-raw.log
grep -Eq "${NOCP:-^$}" k27/segaddrs.sh || cp $U out/k27/kernel-k27.macho	# NOCP: the slots whose link is not copied
ls -la out/k27/kernel-k27.macho; true	# the real helper's status is its ls's: never relied on
EOF
printf 'import sys\nk = open(sys.argv[2]).read()\nassert "image_base" in k\nopen(sys.argv[4], "w").write("new slots\\n")\nopen(sys.argv[4][:-3] + ".json", "w").write("{}\\n")\n' > "$D/k27/kc27-layout.py"
echo kernelcache > "$D/out/kc/kc27.bin"; rm -rf "$VM/lib/firmware/xnu"; : > "$D/k27/builds"; echo 'old slots' > "$D/k27/segaddrs.sh"
mkdir -p "$HOME/w/free-kc"; : > "$HOME/w/free-kc/keep"
/bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check "... free-kc's workspace (lib.sh's W) is left as it was" [ -e "$HOME/w/free-kc/keep" ]
check 'slots too small: the script ends well, linked three times (old slots, none, the new ones)' \
  eval '[ $s = 0 ] && [ "$(grep -c built "$D/k27/builds")" = 3 ] && sed -n 2p "$D/k27/builds" | grep -q image_base'
check '... the kernel laid out from the probe link, installed linked for the new slots' \
  eval 'grep -qx "new slots" "$D/k27/segaddrs.sh" && grep -qx "linked with new slots" "$F/kernel.macho"'
for f in "FAIL=old|image_base|new|slots" "FAIL=old|new" "NOCP=new"; do	# the probe link fails; the new slots' link; its copy
  rm -rf "$VM/lib/firmware/xnu" "$D/out/k27/kernel-k27.macho"; : > "$D/k27/builds"; echo 'old slots' > "$D/k27/segaddrs.sh"
  echo '{"old": 1}' > "$D/k27/segaddrs.json"
  env FAIL=old "$f" /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
  check "after the old slots' failed link, $f: stops, old slots (.sh, .json) back, no kernel left or installed" \
    eval '[ $s != 0 ] && grep -qx "old slots" "$D/k27/segaddrs.sh" && grep -qx "{\"old\": 1}" "$D/k27/segaddrs.json" &&
      [ ! -e "$D/out/k27/kernel-k27.macho" -a ! -e "$F/kernel.macho" ]'
done
: > "$D/k27/builds"; echo 'old slots' > "$D/k27/segaddrs.sh"
MSG='expected expression' /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check 'a build that fails before the link: stops at once, no probe link, the slots untouched' \
  eval '[ $s = 2 ] && [ "$(grep -c built "$D/k27/builds")" = 1 ] && grep -qx "old slots" "$D/k27/segaddrs.sh"'
: > "$D/k27/builds"; echo 'clang++: error: linker command failed' > "$D/out/k27/build-raw.log"	# the last run's log
EARLY=1 /bin/bash "$P/scripts/vm-xnu-rebuild.sh" > "$T/out" 2>&1; s=$?
check '... also when it stops before writing a log: the last run'"'"'s link error is not taken for this one' \
  eval '[ $s = 2 ] && [ "$(grep -c built "$D/k27/builds")" = 1 ] && grep -qx "old slots" "$D/k27/segaddrs.sh"'
[ $FAILED = 0 ] || sed 's/^/    | /' "$T/out"
finish
