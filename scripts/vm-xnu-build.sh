#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
# Inside the arm64 Ubuntu VM: the DroidVM Linux toolchain (native compile, no Darling: the kernel build does not need it)
# and the xnu-12377 kernel from source.
# It installs nothing: tools/cloud/host/host-packages.sh does, and this checks that the tools it calls are there
# ($LLVM21_DIR, /usr/lib/llvm-21 unless a test says otherwise). macOS-DroidVM is cloned into ~/w/dvm.tmp (one a previous
# run left is removed first), checked out there at the commit tools/cloud/vm/build-disk-linux.lock pins (DROIDVM_COMMIT)
# and only then moved to ~/w/dvm, so ~/w/dvm is never a clone whose checkout failed. An existing ~/w/dvm that is not a
# git checkout stops it; one at another commit stops it unless DROIDVM_ALLOW_OTHER=1, and is never fetched into or
# reset. VM_XNU_BUILD_STOP_AFTER=clone ends it there, =fetch right after the Command Line Tools fetch (for its test).
# It can be run again after an interrupted or failed run: before the toolchain step, every git checkout under
# ~/w/dvm/toolchains/linux-sources/ with changes to tracked files (its own cctools patch, made after that step) has its
# tracked files reset (untracked files stay), so setup-env.py finds the pinned sources clean and the patch is made again.
# The Command Line Tools fetch from Apple's CDN is tried up to 3 times, $FETCH_RETRY_SLEEP (default 10) seconds apart.
set -e
POC=$(cd "$(dirname "$0")/.." && pwd)
for t in "${LLVM21_DIR:-/usr/lib/llvm-21}/bin/clang" git cmake ninja 7z python3; do
  command -v "$t" >/dev/null || { echo "vm-xnu-build: $t is missing: run tools/cloud/host/host-packages.sh first" >&2; exit 2; }
done
[[ ${FETCH_RETRY_SLEEP:=10} =~ ^[0-9]+$ ]] ||
  { echo "vm-xnu-build: FETCH_RETRY_SLEEP=$FETCH_RETRY_SLEEP is not a number of seconds" >&2; exit 2; }
case ${VM_XNU_BUILD_STOP_AFTER:-} in
  ''|clone|fetch) ;;
  *) echo "vm-xnu-build: VM_XNU_BUILD_STOP_AFTER=$VM_XNU_BUILD_STOP_AFTER is not clone or fetch" >&2; exit 2;;
esac
L=$POC/tools/cloud/vm/build-disk-linux.lock
DROIDVM_COMMIT=$(sed -n 's/^DROIDVM_COMMIT=//p' "$L" 2>/dev/null) || :
[[ $DROIDVM_COMMIT =~ ^[0-9a-f]{40}$ ]] || { echo "vm-xnu-build: no DROIDVM_COMMIT of 40 hex digits in $L" >&2; exit 2; }
mkdir -p ~/w && cd ~/w
if [ ! -e dvm ]; then
  rm -rf dvm.tmp
  git clone -q https://github.com/Droid-VM/macOS-DroidVM dvm.tmp
  git -C dvm.tmp checkout -q --detach "$DROIDVM_COMMIT"
  mv -T dvm.tmp dvm
else
  [ -e dvm/.git ] && h=$(git -C dvm rev-parse HEAD 2>/dev/null) ||
    { echo "vm-xnu-build: ~/w/dvm is not a git checkout with a commit (remove it to clone it again)" >&2; exit 1; }
  if [ "$h" != "$DROIDVM_COMMIT" ]; then
    [ "${DROIDVM_ALLOW_OTHER:-}" = 1 ] ||
      { echo "vm-xnu-build: ~/w/dvm is at $h, the lock pins $DROIDVM_COMMIT (DROIDVM_ALLOW_OTHER=1 builds it anyway)" >&2; exit 1; }
    echo "vm-xnu-build: warning: ~/w/dvm is at $h, not the pinned $DROIDVM_COMMIT; going on (DROIDVM_ALLOW_OTHER=1)" >&2
  fi
fi
[ "${VM_XNU_BUILD_STOP_AFTER:-}" != clone ] || exit 0
set -x
cd dvm
python3 - <<'PY'
p='scripts/setup-env.py'; s=open(p).read()
a=s.find("    apple = linux / 'appleclang'"); b=s.find("    # bin26: the kernel's adapters")
if a>0 and b>a:
    s=s[:a]+"    # (xnupoc) no Darling/AppleClang: native_compile builds the kernel with host LLVM\n"+s[b:]
    open(p,'w').write(s)
s=open(p).read()
# arm64 host: the committed gunyah-linux.mk names x86_64 multiarch paths
k="    (X / 'gunyah-linux.mk').write_text('\\n'.join(lines) + '\\n')"
if k in s and 'aarch64-linux-gnu' not in s:
    s=s.replace(k, k.replace("'\\n'.join(lines)", "'\\n'.join(lines).replace('x86_64-linux-gnu', 'aarch64-linux-gnu')"))
    open(p,'w').write(s)
PY
# cctools' foreign mach/machine headers know x86 only; host tools (kextsymboltool, ...) only need LP64 types.
# Patched once the toolchain step has fetched them.
patch_cctools() {
  local d f T
  for d in $(find toolchains -type d -path '*/cctools/include/foreign' 2>/dev/null); do
    for f in $(grep -rl -E 'defined *\(__x86_64__\)' "$d"); do
      grep -q __aarch64__ "$f" || sed -i 's/defined *(__x86_64__)/defined(__x86_64__) || defined(__aarch64__)/g' "$f"
    done
    T=$d/mach/thread_status.h
    grep -q 'xnupoc' "$T" || sed -i 's|^typedef\tnatural_t\tthread_state_data_t\[THREAD_STATE_MAX\];|#ifndef THREAD_STATE_MAX /* xnupoc: aarch64 host */\n#define THREAD_STATE_MAX 144\n#endif\n&|' "$T"
    grep -n -B3 'thread_state_data_t\[' "$T"
  done
}
for d in toolchains/linux-sources/*/; do
  d=${d%/}
  [ -e "$d/.git" ] && ! git -C "$d" diff --quiet || continue
  echo "vm-xnu-build: $d was patched by an earlier run: tracked files reset" >&2
  git -C "$d" checkout -q -- .
done
python3 scripts/setup-env.py toolchain --jobs 12
patch_cctools
# libclang_rt.cc_kext comes from the CLTools package (unpacked only; Darling is not needed for it)
A=toolchains/linux/appleclang; mkdir -p $A
fetch_clt() {	# Apple's CDN sometimes resets the connection
  local k s
  for k in 1 2 3; do
    python3 compat/xnu-linux/scripts/setup-appleclang.py fetch --directory $A && return; s=$?
    echo "vm-xnu-build: fetching the Command Line Tools failed (status $s), try $k of 3" >&2
    [ $k = 3 ] || sleep "$FETCH_RETRY_SLEEP"
  done
  return $s
}
fetch_clt
[ "${VM_XNU_BUILD_STOP_AFTER:-}" != fetch ] || exit 0
[ -d $A/apple-tools ] || python3 compat/xnu-linux/scripts/setup-appleclang.py extract --directory $A
ls $A/apple-tools/Library/Developer/CommandLineTools/usr/lib/clang/*/lib/darwin/ | grep cc_kext
# the k27 tree first (setup-env's x12377 step makes it and runs its installhdrs at once), for decomment: it keeps getc()
# in a char, so EOF never matches where char is unsigned (aarch64) and it spins forever
python3 -c "import importlib.util as u; s = u.spec_from_file_location('setup_env', 'scripts/setup-env.py'); m = u.module_from_spec(s); s.loader.exec_module(m); m.kernel_tree()"
D=out/k27/xnu/SETUP/decomment/decomment.c
sed -i -E 's/^([[:space:]]*)char([[:space:]]+bufchar;)/\1int\2/' $D
grep -qE '^[[:space:]]*int[[:space:]]+bufchar;' $D || { echo "decomment.c: no int bufchar after the patch" >&2; exit 1; }
rm -f out/x12377/build/xnu/hdrs-obj/SETUP/decomment/decomment
python3 scripts/setup-env.py x12377 --jobs 12
# the first kernel build is the rebuild's: xnu-patches and xnulinux's corecrypto go into the tree before anything of it
# is compiled (XNU's own corecrypto never is)
bash "$POC"/scripts/vm-xnu-rebuild.sh
