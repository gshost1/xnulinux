#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# build-host-k16.sh: (on the host, as the build user, not root) builds and installs the host's Linux kernel with 16 KB
# pages, which the macOS guest needs. Every input is pinned in k16.lock next to this script ($K16_LOCK overrides it):
# the kernel.org tarball (size and SHA-256) and k16.config ($K16_CONFIG overrides it; SHA-256). Works in $K16_WORK
# (default $HOME/k16): the tarball is kept while it matches its pins, the tree is extracted beside its place and moved
# in, the pinned config goes through olddefconfig and must still have 16 KB pages, 48-bit VA, the pinned LOCALVERSION
# and no debug info, and none of module signing, BTF or the lockdown LSM; then make Image modules (log in
# $K16_WORK/make.log), and kernelrelease must be VERSION-LOCALVERSION before anything is installed. It runs sudo itself
# for modules_install (into $MODULES_DIR, default /lib/modules, with a build link to the tree), make install (into
# $BOOT_DIR, default /boot; on arm64 it installs the uncompressed vmlinux-RELEASE, not vmlinuz-) and giving the tree
# back to the build user (also when a root step fails or the script is stopped after the first one). "unchanged" means
# $K16_WORK/.installed names this release, tarball and config and the kernel and its build link are still installed:
# nothing is fetched, built or installed. On Ubuntu make install regenerates grub.cfg and the newest kernel becomes its
# first entry; which kernel boots is host-kernel-switch.sh's job. This script never runs a grub command itself and never
# restarts the host.
# Exit: 0 (the last line says "unchanged" or "installed"); 1 a pin, config, build or install check failed (one line on
# stderr says which); 2 refused before doing anything: an argument, run as root, a missing or malformed lock value, or
# a config whose SHA-256 is not the pin (one line on stderr, nothing fetched or written).
set -euo pipefail
refuse() { echo "build-host-k16: $*" >&2; exit 2; }
die() { echo "build-host-k16: $*" >&2; exit 1; }
[ $# = 0 ] || refuse "usage: build-host-k16.sh (no arguments)"
[ "$(id -u)" != 0 ] || refuse "run it as the build user, not root: it runs sudo itself for the install"
lock=${K16_LOCK:-$(dirname "$0")/k16.lock}
cfg=${K16_CONFIG:-$(dirname "$0")/k16.config}
[ -f "$lock" ] || refuse "no lock file $lock"
. "$lock"
pin() {	# pin NAME REGEX: NAME is set in the lock and matches REGEX
  [[ ${!1:-} =~ $2 ]] || refuse "$lock: $1 is missing or malformed (${!1:-})"
}
pin K16_VERSION '^[0-9]+\.[0-9]+\.[0-9]+$'
pin K16_LOCALVERSION '^-[0-9A-Za-z._+-]+$'
pin K16_URL '^https://[^[:space:]]+$'
pin K16_SIZE '^[0-9]+$'
pin K16_SHA256 '^[0-9a-f]{64}$'
pin K16_CONFIG_SHA256 '^[0-9a-f]{64}$'
sha() { sha256sum < "$1" | cut -d' ' -f1; }
[ -f "$cfg" ] || refuse "no config $cfg"
sum=$(sha "$cfg")
[ "$sum" = "$K16_CONFIG_SHA256" ] || refuse "$cfg has sha256 $sum, the pin is $K16_CONFIG_SHA256"

W=${K16_WORK:-$HOME/k16}
BOOT=${BOOT_DIR:-/boot}
MODS=${MODULES_DIR:-/lib/modules}
REL=$K16_VERSION$K16_LOCALVERSION
TREE=$W/linux-$K16_VERSION
STAMP="$REL $K16_SHA256 $K16_CONFIG_SHA256"
if printf '%s\n' "$STAMP" | cmp -s - "$W/.installed" && [ -e "$BOOT/vmlinux-$REL" ] &&
  [ -e "$MODS/$REL/build/Makefile" ]; then
  echo "build-host-k16: unchanged ($REL)"; exit 0
fi

mkdir -p "$W"
tb=$W/linux-$K16_VERSION.tar.xz
clean() { rm -f "$tb.part"; [ -z "$tmp" ] || rm -rf "$tmp"; }
tmp=; trap clean EXIT
matches() { [ "$(wc -c < "$1" | tr -d ' ')" = "$K16_SIZE" ] && [ "$(sha "$1")" = "$K16_SHA256" ]; }
if ! { [ -f "$tb" ] && matches "$tb"; }; then
  curl -q -fsSL --proto '=https' --tlsv1.2 -o "$tb.part" "$K16_URL" || die "could not download $K16_URL"
  matches "$tb.part" || die "$K16_URL does not match its pins (size $K16_SIZE, sha256 $K16_SHA256)"
  mv -fT "$tb.part" "$tb"
fi

if [ ! -f "$TREE/Makefile" ]; then
  tmp=$(mktemp -d "$W/.linux-$K16_VERSION.XXXXXX")
  tar -xJf "$tb" -C "$tmp" || die "could not extract $tb"
  [ -f "$tmp/linux-$K16_VERSION/Makefile" ] || die "$tb holds no linux-$K16_VERSION/Makefile"
  rm -rf "$TREE"
  mv -fT "$tmp/linux-$K16_VERSION" "$TREE"
  rmdir "$tmp"; tmp=
fi

cp "$cfg" "$TREE/.config"
make -C "$TREE" olddefconfig || die "make olddefconfig failed"
if ! cmp -s "$cfg" "$TREE/.config"; then
  n=$({ diff "$cfg" "$TREE/.config" || [ $? = 1 ]; } | grep -c '^[<>]')
  echo "build-host-k16: note: olddefconfig changed $n lines of the pinned config"
fi
bad=
for l in CONFIG_ARM64_16K_PAGES=y CONFIG_ARM64_VA_BITS_48=y "CONFIG_LOCALVERSION=\"$K16_LOCALVERSION\"" \
  CONFIG_DEBUG_INFO_NONE=y; do
  grep -qxF -- "$l" "$TREE/.config" || bad="$bad, lacks $l"
done
for c in CONFIG_MODULE_SIG CONFIG_DEBUG_INFO_BTF CONFIG_SECURITY_LOCKDOWN_LSM; do
  ! grep -qE "^$c=[ym]\$" "$TREE/.config" || bad="$bad, has $c set"
done
[ -z "$bad" ] || die "$TREE/.config after olddefconfig${bad#,}"

make -C "$TREE" -j"$(nproc)" Image modules > "$W/make.log" 2>&1 || {
  tail -n 30 "$W/make.log" >&2; die "make Image modules failed (log: $W/make.log)"
}
got=$(make -C "$TREE" -s kernelrelease) || die "make kernelrelease failed"
[ "$got" = "$REL" ] || die "the tree's kernelrelease is $got, not $REL"

give_back() { sudo chown -R "$(id -u):$(id -g)" "$TREE"; }
trap 'clean; give_back || echo "build-host-k16: could not give $TREE back to the build user" >&2' EXIT
sudo make -C "$TREE" INSTALL_MOD_STRIP=1 modules_install || die "make modules_install failed"
[ -e "$MODS/$REL/build" ] || sudo ln -sfn "$TREE" "$MODS/$REL/build" || die "could not link $MODS/$REL/build"
sudo make -C "$TREE" install || die "make install failed"
trap clean EXIT
give_back || die "could not give $TREE back to the build user"
[ -e "$BOOT/vmlinux-$REL" ] || die "make install left no $BOOT/vmlinux-$REL"
tmp=$(mktemp "$W/.installed.XXXXXX")
printf '%s\n' "$STAMP" > "$tmp"
mv -fT "$tmp" "$W/.installed"; tmp=
echo "build-host-k16: installed $REL (run host-kernel-switch.sh before any reboot)"
