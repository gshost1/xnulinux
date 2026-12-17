#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# host-packages.sh [--print]: (on the host, as root) installs Ubuntu packages in one of two modes.
#
# Default mode ($HOST_PACKAGE_ARCHIVES unset): the packages named in $HOST_PACKAGES (default host-packages.txt next
# to this script: one package per line, # starts a comment line, @KERNEL@ is replaced with `uname -r`). When
# $MODULES_DIR/`uname -r`/build/Makefile exists ($MODULES_DIR defaults to /lib/modules), the running kernel's headers
# are already there (a self-built kernel's build tree, or the stock image's preinstalled headers; a self-built kernel
# has no linux-headers package in any archive) and the linux-headers-@KERNEL@ line is left out, also in --print. A
# package counts as installed when dpkg-query's status abbreviation for it starts with "ii" (so "rc" or "un" count as
# missing). When none is missing it calls no apt-get; otherwise exactly two: apt-get update, then apt-get install
# --no-install-recommends with the missing ones, both noninteractive and waiting up to 20 minutes for the dpkg lock
# (a fresh server's own first-boot apt run holds it for a while), and then checks again. apt-get update does not wait
# for the lists lock that run holds, so a failing update is retried every $APT_RETRY_SLEEP seconds (default 10), at
# most 30 tries, with one line on stderr per retry. It never removes or upgrades a package, never adds a repository
# and never restarts anything.
#
# Pinned mode ($HOST_PACKAGE_ARCHIVES set, naming the directory of verified <sha256>.deb files): $HOST_PACKAGE_LOCK,
# $HOST_PACKAGE_DIRECT and $HOST_PACKAGE_LOCK_SHA256 are required too; a missing or empty one is refused with exit 2.
# The host package list, @KERNEL@ and $MODULES_DIR are not used. The lock, the direct file and every .deb in the
# archive directory are first copied as regular files (a symlink or another kind of file is refused with exit 2) into
# a private mktemp directory, mode 0700, removed on exit. The sibling host-package-pins.py then checks those copies:
# the direct pins, lock, trusted lock digest, archive set, archive digests and identities, and with --check-closure the
# dependency closure; a verifier failure exits with the verifier's status before any dpkg-query or apt-get call. In
# --print it then prints the verifier's exact requests and stops. Otherwise exactly the locked staged copies are
# installed with apt-get install --no-install-recommends --no-remove; there is no apt-get update, and that apt-get
# call has -o Dir::Etc::SourceList=/dev/null -o Dir::Etc::SourceParts=/dev/null so its configured package sources are
# disabled and it has nothing to fetch. It is noninteractive and uses the same dpkg-lock wait. --allow-downgrades is
# needed because an exact pin may be older than the version already installed; with sources disabled every install
# candidate in the call is one of the verified locked archives. An apt-get simulation with the same arguments runs
# first, and one Remv or Purg line in it refuses the installation with exit 1. After the installation every direct pin
# must be installed at exactly its pinned ${Version} and ${Architecture}, or the exit is 1.
#
# --print: in default mode prints the resolved list, sorted, one package per line, and runs nothing else; in pinned
# mode it prints the verifier's exact requests after verification and runs nothing else.
# Exit: 0 (the last line says "unchanged (N packages)", "installed M of N packages" or "pinned install complete");
# 1 a package is still missing after the default-mode install, a pinned-mode simulation has a Remv or Purg line, or a
# direct pin is not installed exactly after the pinned-mode install; 2 wrong usage, not root (without --print), a
# missing or empty pinned-mode variable, a list line that is not a package name, or an empty list (no apt-get call);
# a pinned verifier failure has that verifier's status; otherwise the status of the failing apt-get call.
set -euo pipefail
unset CDPATH
die() { echo "host-packages: $*" >&2; exit 2; }
print=
case $# in 0) ;; 1) [ "$1" = --print ] || die "usage: host-packages.sh [--print]"; print=1;; *) die "usage: host-packages.sh [--print]";; esac
[ -n "$print" ] || [ "$(id -u)" = 0 ] || die "run it as root (only --print runs as any user)"
apt() {	# apt TRIES STEP ARGUMENTS...: apt-get noninteractive, waiting for the dpkg lock, tried up to TRIES times
  # $APT_RETRY_SLEEP (10) seconds apart with one line per retry; after the last failure one line naming STEP, its status
  local tries=$1 step=$2 i=1 s; shift 2
  while s=0; DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=1200 -y -q "$@" || s=$?
    [ $s != 0 ] && [ $i -lt "$tries" ]; do
    echo "host-packages: apt-get $step failed (status $s), retry $i of $((tries - 1)) in ${APT_RETRY_SLEEP:-10} s" >&2
    sleep "${APT_RETRY_SLEEP:-10}"; i=$((i + 1))
  done
  [ $s = 0 ] || { echo "host-packages: apt-get $step failed (status $s)" >&2; exit $s; }
}
if [ -n "${HOST_PACKAGE_ARCHIVES+x}" ]; then
  [ -n "$HOST_PACKAGE_ARCHIVES" ] || die "HOST_PACKAGE_ARCHIVES is empty"
  for v in HOST_PACKAGE_LOCK HOST_PACKAGE_DIRECT HOST_PACKAGE_LOCK_SHA256; do
    [ -n "${!v-}" ] || die "pinned mode needs $v"
  done
  pins=$(dirname "$0")/host-package-pins.py
  stage=$(mktemp -d /var/tmp/host-packages.XXXXXX) || die "cannot create the pinned staging directory"
  cleanup_stage() {
    [ -z "${stage-}" ] || rm -rf "$stage"
  }
  trap cleanup_stage EXIT
  chmod 700 "$stage" || die "cannot make the pinned staging directory private: $stage"
  copy_regular() {
    local src=$1 dst=$2 label=$3 from
    [ -f "$src" ] && [ ! -L "$src" ] || die "$label is not a regular file: $src"
    case $src in /*) from=$src;; *) from=./$src;; esac
    cp -P "$from" "$dst" || die "cannot copy $label into the pinned staging directory: $src"
    [ -f "$dst" ] && [ ! -L "$dst" ] || die "$label did not copy as a regular file: $src"
  }
  stage_archives=$stage/archives
  mkdir "$stage_archives" || die "cannot create the pinned archive staging directory"
  copy_regular "$HOST_PACKAGE_LOCK" "$stage/lock" HOST_PACKAGE_LOCK
  copy_regular "$HOST_PACKAGE_DIRECT" "$stage/direct" HOST_PACKAGE_DIRECT
  case $HOST_PACKAGE_ARCHIVES in
    /*) archives_cd=$HOST_PACKAGE_ARCHIVES;;
    *) archives_cd=./$HOST_PACKAGE_ARCHIVES;;
  esac
  archives_src=$(cd -- "$archives_cd" && pwd -P) ||
    die "HOST_PACKAGE_ARCHIVES is not a directory: $HOST_PACKAGE_ARCHIVES"
  shopt -s nullglob dotglob
  archive_sources=("$archives_src"/*.deb)
  shopt -u nullglob dotglob
  for src in "${archive_sources[@]}"; do
    copy_regular "$src" "$stage_archives/${src##*/}" "archive ${src##*/}"
  done
  requests=$(python3 "$pins" --direct "$stage/direct" --lock "$stage/lock" \
    --sha256 "$HOST_PACKAGE_LOCK_SHA256" --archives "$stage_archives" --check-closure) || exit $?
  [ -z "$print" ] || { printf '%s\n' "$requests"; exit 0; }
  archives=()
  while IFS= read -r digest; do
    archives+=("$stage_archives/$digest.deb")
  done < <(cut -f4 "$stage/lock")
  sources_off=(-o Dir::Etc::SourceList=/dev/null -o Dir::Etc::SourceParts=/dev/null)
  simulation=$(apt 1 simulate "${sources_off[@]}" --simulate install --no-install-recommends \
    --no-remove --allow-downgrades "${archives[@]}") || exit $?
  dropped=()
  while IFS= read -r line; do
    case $line in
      Remv\ *|Purg\ *)
        rest=${line#* }
        dropped+=("${rest%% *}")
        ;;
    esac
  done <<< "$simulation"
  [ ${#dropped[@]} = 0 ] ||
    { echo "host-packages: pinned install simulation lists removals: ${dropped[*]}" >&2; exit 1; }
  apt 1 install "${sources_off[@]}" install --no-install-recommends --no-remove --allow-downgrades "${archives[@]}"
  wrong=()
  direct_count=0
  while IFS=$'\t' read -r name arch version; do
    direct_count=$((direct_count + 1))
    actual=$(dpkg-query -W -f='${db:Status-Status}\t${Version}\t${Architecture}' "$name" 2>/dev/null || true)
    [ "$actual" = "installed"$'\t'"$version"$'\t'"$arch" ] || wrong+=("$name")
  done < "$stage/direct"
  [ ${#wrong[@]} = 0 ] ||
    { echo "host-packages: direct pins not installed exactly: ${wrong[*]}" >&2; exit 1; }
  echo "host-packages: pinned install complete (${#archives[@]} locked packages, $direct_count direct)"
  exit 0
fi
L=${HOST_PACKAGES:-$(dirname "$0")/host-packages.txt}
[ -f "$L" ] || die "no list $L"
k=$(uname -r)
have_headers=; [ ! -f "${MODULES_DIR:-/lib/modules}/$k/build/Makefile" ] || have_headers=1
pkgs=()
while IFS= read -r line || [ -n "$line" ]; do
  [[ $line =~ ^[[:space:]]*(#|$) ]] && continue
  [ -z "$have_headers" ] || [ "$line" != linux-headers-@KERNEL@ ] || continue
  p=${line//@KERNEL@/$k}
  [[ $p =~ ^[a-z0-9][a-z0-9+.-]+$ ]] || die "$L: not a package name: $line"
  pkgs+=("$p")
done < "$L"
[ ${#pkgs[@]} -gt 0 ] || die "$L names no package"
sorted=$(printf '%s\n' "${pkgs[@]}" | LC_ALL=C sort -u)
[ -z "$print" ] || { printf '%s\n' "$sorted"; exit 0; }
n=$(printf '%s\n' "$sorted" | wc -l | tr -d ' ')
missing() {	# sets miss to the packages of the list not installed
  local p
  miss=()
  while IFS= read -r p; do
    [[ $(dpkg-query -W -f='${db:Status-Abbrev}' "$p" 2>/dev/null || true) == ii* ]] || miss+=("$p")
  done <<< "$sorted"
}
missing
[ ${#miss[@]} -gt 0 ] || { echo "host-packages: unchanged ($n packages)"; exit 0; }
m=${#miss[@]}
apt 30 update update
apt 1 install install --no-install-recommends "${miss[@]}"
missing
[ ${#miss[@]} = 0 ] || { echo "host-packages: still missing after apt-get install: ${miss[*]}" >&2; exit 1; }
echo "host-packages: installed $m of $n packages"
