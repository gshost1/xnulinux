#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/build-host-k16.sh against stand-in curl, make, sudo and nproc. The "kernel" is 9.9.9: a tiny tarball
# ($T/linux.tar.xz, a linux-9.9.9/ holding a Makefile) pinned by a test lock ($T/k16.lock) together with a small test
# config ($T/k16.config, the required lines and nothing else). curl copies the tarball (or $T/serve when it exists) to
# its -o file. make: olddefconfig leaves .config (adds a line while $T/olddef-adds exists); Image modules creates
# arch/arm64/boot/Image (fails while $T/make-fails exists); kernelrelease prints $T/release; modules_install creates
# $MODULES_DIR/RELEASE; install creates $BOOT_DIR/vmlinux-RELEASE as arm64's does (vmlinuz-RELEASE instead while
# $T/vmlinuz-only exists, nothing while $T/no-vmlinux exists, and fails while $T/install-fails exists). sudo runs the
# rest. Nothing is fetched, built or installed for real, and no root is needed.
. "$(dirname "$0")/lib.sh"
S=$REPO/tools/cloud/host/build-host-k16.sh
W=$T/work; TREE=$W/linux-9.9.9; REL=9.9.9-16k
stub curl <<'EOF2'
prev=; out=
for a; do [ "$prev" != -o ] || out=$a; prev=$a; done
[ "${!#}" = https://example.invalid/linux-9.9.9.tar.xz ] || exit 6
src=$T/linux.tar.xz; [ ! -e "$T/serve" ] || src=$T/serve
cp "$src" "$out"
EOF2
stub make <<'EOF2'
C=; t=
while [ $# -gt 0 ]; do case $1 in -C) C=$2; shift 2;; *) t="$t $1"; shift;; esac; done
case "$t " in
  *" olddefconfig "*) [ ! -e "$T/olddef-adds" ] || echo '# CONFIG_MADE_UP is not set' >> "$C/.config";;
  *" Image modules "*) [ ! -e "$T/make-fails" ] || { echo "made-up compiler error"; exit 2; }
    mkdir -p "$C/arch/arm64/boot"; : > "$C/arch/arm64/boot/Image";;
  *" kernelrelease "*) cat "$T/release";;
  *" modules_install "*) mkdir -p "$MODULES_DIR/$(cat "$T/release")";;
  *" install "*) [ ! -e "$T/install-fails" ] || exit 2
    if [ -e "$T/vmlinuz-only" ]; then : > "$BOOT_DIR/vmlinuz-$(cat "$T/release")"
    elif [ ! -e "$T/no-vmlinux" ]; then : > "$BOOT_DIR/vmlinux-$(cat "$T/release")"; fi;;
  *) exit 2;;
esac
EOF2
stub sudo <<'EOF2'
exec "$@"
EOF2
stub nproc <<'EOF2'
echo 4
EOF2

mkdir -p "$T/src/linux-9.9.9"; echo 'all:' > "$T/src/linux-9.9.9/Makefile"
(cd "$T/src" && tar cJf "$T/linux.tar.xz" linux-9.9.9)
GOOD_CFG='CONFIG_ARM64_16K_PAGES=y
CONFIG_ARM64_VA_BITS_48=y
CONFIG_LOCALVERSION="-16k"
CONFIG_DEBUG_INFO_NONE=y
# CONFIG_MODULE_SIG is not set'
sum() { sha256sum < "$1" | cut -d' ' -f1; }
pins() {	# pins [CONFIG_TEXT]: $T/k16.config holds CONFIG_TEXT (default the good one), $T/k16.lock pins it and the tarball
  printf '%s\n' "${1:-$GOOD_CFG}" > "$T/k16.config"
  cat > "$T/k16.lock" <<EOF2
K16_VERSION=9.9.9
K16_LOCALVERSION=-16k
K16_URL=https://example.invalid/linux-9.9.9.tar.xz
K16_SIZE=$(wc -c < "$T/linux.tar.xz" | tr -d ' ')
K16_SHA256=$(sum "$T/linux.tar.xz")
K16_CONFIG_SHA256=$(sum "$T/k16.config")
EOF2
}
fresh() {	# no work directory, empty /boot and /lib/modules, the good pins, no failure switch set
  rm -rf "$W" "$T/boot" "$T/modules" "$T/serve" "$T/olddef-adds" "$T/make-fails" "$T/no-vmlinux" "$T/vmlinuz-only" \
    "$T/install-fails"
  mkdir -p "$T/boot" "$T/modules"; echo "$REL" > "$T/release"; pins
}
run() {
  : > "$T/calls"
  (K16_LOCK=${LOCK:-$T/k16.lock} K16_CONFIG=$T/k16.config K16_WORK=$W BOOT_DIR=$T/boot MODULES_DIR=$T/modules \
    exec /bin/bash "$S" "$@") > "$T/out" 2> "$T/err"; s=$?
}
last() { [ "$(tail -n 1 "$T/out")" = "$1" ]; }
one_line() { [ "$(wc -l < "$T/err")" = 1 ] && grep -q '^build-host-k16: ' "$T/err"; }
no_sudo() { not called '^sudo '; }
no_build() { not called '^make .* Image modules'; }
stamp() { [ "$(cat "$W/.installed")" = "$REL $(sum "$T/linux.tar.xz") $(sum "$T/k16.config")" ]; }
want_calls() {
  cat > "$T/want" <<EOF2
curl -q -fsSL --proto =https --tlsv1.2 -o $W/linux-9.9.9.tar.xz.part https://example.invalid/linux-9.9.9.tar.xz
make -C $TREE olddefconfig
make -C $TREE -j4 Image modules
make -C $TREE -s kernelrelease
sudo make -C $TREE INSTALL_MOD_STRIP=1 modules_install
make -C $TREE INSTALL_MOD_STRIP=1 modules_install
sudo ln -sfn $TREE $T/modules/$REL/build
sudo make -C $TREE install
make -C $TREE install
sudo chown -R $(id -u):$(id -g) $TREE
EOF2
  grep -v '^nproc' "$T/calls" | cmp -s - "$T/want"
}

fresh; run
check 'a good first run: status 0' [ $s = 0 ]
check '... the last line says installed and names host-kernel-switch.sh' \
  last "build-host-k16: installed $REL (run host-kernel-switch.sh before any reboot)"
check '... the calls in order: curl, olddefconfig, Image modules -j, kernelrelease, the four sudo steps' want_calls
check '... .installed holds the release, the tarball sum and the config sum' stamp
check '... the tarball in place, no .part, no extraction directory left' \
  eval 'cmp -s "$T/linux.tar.xz" "$W/linux-9.9.9.tar.xz" && [ ! -e "$W/linux-9.9.9.tar.xz.part" ] &&
    [ -z "$(ls -A "$W" | grep "^\.linux")" ]'
check '... the tree has the pinned config and the build link points at it' \
  eval 'cmp -s "$T/k16.config" "$TREE/.config" && [ -e "$T/modules/$REL/build/Makefile" ]'
check '... the build output went to make.log' test -f "$W/make.log"

run
check 'a second run: status 0, unchanged' eval '[ $s = 0 ] && last "build-host-k16: unchanged ($REL)"'
check '... no curl, make or sudo call' not called '^(curl|make|sudo) '

rm "$T/boot/vmlinux-$REL"; run
check '.installed present but vmlinux removed: builds and installs again' \
  eval '[ $s = 0 ] && last "build-host-k16: installed $REL (run host-kernel-switch.sh before any reboot)" && called "^make .* Image modules" && called "^sudo make .* install"'
check '... the kept tarball is not fetched again' not called '^curl '

fresh; mkdir -p "$W"; cp "$T/linux.tar.xz" "$W/linux-9.9.9.tar.xz"; run
check 'tarball already present with the right sum: status 0, no curl call' eval '[ $s = 0 ] && not called "^curl "'
fresh; mkdir -p "$W"; echo 'not the tarball' > "$W/linux-9.9.9.tar.xz"; run
check 'tarball present with a wrong sum: fetched again, status 0' \
  eval '[ $s = 0 ] && called "^curl " && cmp -s "$T/linux.tar.xz" "$W/linux-9.9.9.tar.xz"'

fresh; python3 -c 'import sys; b = bytearray(open(sys.argv[1], "rb").read()); b[-1] ^= 1; open(sys.argv[2], "wb").write(b)' \
  "$T/linux.tar.xz" "$T/serve"; run
check 'fetched bytes of the right size with a wrong sum: status 1, no .part, no tarball, no make call' \
  eval '[ $s = 1 ] && [ ! -e "$W/linux-9.9.9.tar.xz.part" ] && [ ! -e "$W/linux-9.9.9.tar.xz" ] && not called "^make "'
fresh; { cat "$T/linux.tar.xz"; printf x; } > "$T/serve"; run
check 'fetched bytes of a wrong size: status 1, no .part, no make call' \
  eval '[ $s = 1 ] && [ ! -e "$W/linux-9.9.9.tar.xz.part" ] && not called "^make "'

fresh; : > "$T/olddef-adds"; run
check 'olddefconfig changing the config: a note with the number of lines, still installed' \
  eval '[ $s = 0 ] && grep -qx "build-host-k16: note: olddefconfig changed 1 lines of the pinned config" "$T/out"'

bad_cfg() {	# bad_cfg WHAT CONFIG_TEXT: a config the build must stop at
  fresh; pins "$2"; run
  check "$1: status 1, no Image modules call, no sudo call" eval '[ $s = 1 ] && one_line && no_build && no_sudo'
}
while IFS= read -r l; do
  case $l in CONFIG_*) bad_cfg "the config lacks $l" "$(printf '%s\n' "$GOOD_CFG" | grep -vxF -- "$l")";; esac
done <<EOF2
$GOOD_CFG
EOF2
bad_cfg 'the config has another LOCALVERSION' "$(printf '%s\n' "$GOOD_CFG" | sed 's/-16k/-4k/')"
for c in CONFIG_MODULE_SIG CONFIG_DEBUG_INFO_BTF CONFIG_SECURITY_LOCKDOWN_LSM; do
  for v in y m; do bad_cfg "the config has $c=$v" "$GOOD_CFG
$c=$v"; done
done

fresh; echo 9.9.9-other > "$T/release"; run
check 'kernelrelease printing something else: status 1, no sudo call, no .installed' \
  eval '[ $s = 1 ] && grep -q "9.9.9-other" "$T/err" && no_sudo && [ ! -e "$W/.installed" ]'
fresh; : > "$T/no-vmlinux"; run
check 'make install leaving no vmlinux: status 1, no .installed' eval '[ $s = 1 ] && [ ! -e "$W/.installed" ]'
fresh; : > "$T/vmlinuz-only"; run
check 'make install leaving only vmlinuz-RELEASE (not arm64'"'"'s name): status 1, no .installed' \
  eval '[ $s = 1 ] && grep -q "vmlinux-$REL" "$T/err" && [ ! -e "$W/.installed" ]'
fresh; : > "$T/install-fails"; run
check 'a failing make install: status 1, no .installed' eval '[ $s = 1 ] && [ ! -e "$W/.installed" ]'
check '... the tree is still given back to the build user (sudo chown -R recorded once)' \
  eval '[ "$(grep -cxF "sudo chown -R $(id -u):$(id -g) $TREE" "$T/calls")" = 1 ]'
fresh; : > "$T/make-fails"; run
check 'a failing make Image modules: status 1, the log tail on stderr, no sudo call, no .installed' \
  eval '[ $s = 1 ] && grep -q "made-up compiler error" "$T/err" && no_sudo && [ ! -e "$W/.installed" ]'
check '... no sudo chown -R recorded (it failed before any sudo step)' not called '^sudo chown'

refused() {	# refused: status 2, one line, no curl call, nothing created in the work directory
  [ $s = 2 ] && one_line && not called '^curl ' && [ ! -e "$W" ]
}
fresh; run extra; check 'an argument: refused' refused
fresh; pins; printf '# changed\n' >> "$T/k16.config"; run
check 'a config whose sum is not the lock'"'"'s: refused' refused
for kv in K16_VERSION=9.9 K16_VERSION= K16_SHA256=abc K16_CONFIG_SHA256=ABC K16_SIZE=1k K16_SIZE= \
  K16_URL=http://example.invalid/linux-9.9.9.tar.xz K16_LOCALVERSION=; do
  fresh; printf '%s\n' "$kv" >> "$T/k16.lock"; run
  check "a lock with $kv: refused" refused
done
fresh; LOCK=$T/no-such.lock run; check 'no lock file: refused' refused
stub id <<'EOF2'
echo 0
EOF2
fresh; run; rm "$T/bin/id"
check 'run as root (a stand-in id says uid 0): refused, no sudo call' eval 'refused && no_sudo'

L=$REPO/tools/cloud/host/k16.lock C=$REPO/tools/cloud/host/k16.config
shipped_cfg() {
  local lv; lv=$(. "$L"; echo "$K16_LOCALVERSION")
  for l in CONFIG_ARM64_16K_PAGES=y CONFIG_ARM64_VA_BITS_48=y "CONFIG_LOCALVERSION=\"$lv\"" CONFIG_DEBUG_INFO_NONE=y; do
    grep -qxF -- "$l" "$C" || return 1
  done
  not grep -qE '^(CONFIG_MODULE_SIG|CONFIG_DEBUG_INFO_BTF|CONFIG_SECURITY_LOCKDOWN_LSM)=[ym]$' "$C"
}
check 'the shipped config'"'"'s sha256 is the shipped lock'"'"'s K16_CONFIG_SHA256' \
  eval '[ "$(sha256sum "$C" | cut -d" " -f1)" = "$(. "$L"; echo "$K16_CONFIG_SHA256")" ]'
check 'the shipped config has the required lines and none of the forbidden ones' shipped_cfg
fresh; (K16_WORK=$W BOOT_DIR=$T/boot MODULES_DIR=$T/modules exec /bin/bash "$S") > "$T/out" 2> "$T/err"; s=$?
check 'the shipped lock and config pass the refusals (status 1 at the stand-in curl, which knows no such URL)' \
  eval '[ $s = 1 ] && grep -q "could not download https://cdn.kernel.org/" "$T/err"'
no_restart() {	# no line outside comments and quoted strings names a restart or grub command
  grep -v '^[[:space:]]*#' "$S" | sed -e 's/"[^"]*"//g' -e "s/'[^']*'//g" |
    not grep -qwE 'reboot|shutdown|grub-set-default|grub-reboot|update-grub'
}
check 'no script line calls reboot, shutdown, grub-set-default, grub-reboot or update-grub' no_restart
finish
