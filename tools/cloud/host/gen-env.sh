#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# gen-env.sh INPUT_DIR ENV_FILE [--macpack] [--cpus N] [--ram-mb N] [--out DIR]: writes the image build's environment
# file ENV_FILE (sourced by bash), and makes the guest's ssh key pair and password file when they are absent. Run it as
# the build user, never root. INPUT_DIR holds locally supplied inputs (verify sizes and checksums before use,
# outside this script); each input ENV_FILE names must be there and non-empty, the macpack ones only with --macpack.
# The key pair is $HOME/.ssh/hosted and hosted.pub, made by ssh-keygen ($HOME/.ssh mode 0700). The password file is
# $HOME/.xnu-guest-password, mode 0600: one line of 24 letters and digits from the kernel's random source. An existing
# key pair or password file is kept as it is. The password is never printed or passed as an argument. ENV_FILE and the
# password file are written to a temporary file next to them and moved into place, so a rerun with the same arguments
# writes the same bytes and nothing half-written is left under the final name. CPUS defaults to the number of CPUs
# less 2, at least 2 and at most 12; RAM_MB to 32256, the 32768 MiB carve less the 512 the image build keeps free, as
# the test apps built inside the build guest need it; OUT to /var/tmp/golden-iossim-build.
# Exit: 0 (the last line names ENV_FILE and counts its names); 1 an existing key or password file is not usable (the key
# not a regular file without group or other permissions, or without hosted.pub; the password file not a regular file of
# mode 0600 or 0400 with a non-empty first line), or making one failed; 2 refused, nothing written: wrong usage, run as
# root, INPUT_DIR not an existing directory, ENV_FILE's directory missing or ENV_FILE a directory, a bad --cpus,
# --ram-mb or --out, or an input missing or empty in INPUT_DIR.
set -euo pipefail
usage() { echo "usage: gen-env.sh INPUT_DIR ENV_FILE [--macpack] [--cpus N] [--ram-mb N] [--out DIR]" >&2; exit 2; }
refuse() { echo "gen-env: $*" >&2; exit 2; }
die() { echo "gen-env: $*" >&2; exit 1; }
[ $# -ge 2 ] || usage
input_dir=$1 env_file=$2; shift 2
case $input_dir in ''|-*) usage;; esac
case $env_file in ''|-*) usage;; esac
macpack= cpus= ram_mb=32256 out=/var/tmp/golden-iossim-build
while [ $# -gt 0 ]; do
  case $1 in
    --macpack) macpack=1; shift;;
    --cpus) [ $# -ge 2 ] || usage; cpus=$2; shift 2;;
    --ram-mb) [ $# -ge 2 ] || usage; ram_mb=$2; shift 2;;
    --out) [ $# -ge 2 ] || usage; out=$2; shift 2;;
    *) usage;;
  esac
done
[ "$(id -u)" != 0 ] || refuse "run it as the build user, not root"
[ -d "$input_dir" ] || refuse "$input_dir is not an existing directory"
env_dir=$(dirname -- "$env_file")
[ -d "$env_dir" ] || refuse "$env_dir is not a directory"
[ ! -d "$env_file" ] || refuse "$env_file is a directory"
if [ -n "$cpus" ]; then
  [[ $cpus =~ ^[1-9][0-9]*$ ]] && [ "$cpus" -le 64 ] || refuse "--cpus $cpus is not 1 to 64"
else
  cpus=$(($(nproc) - 2))
  [ $cpus -ge 2 ] || cpus=2
  [ $cpus -le 12 ] || cpus=12
fi
[[ $ram_mb =~ ^[1-9][0-9]*$ ]] && [ "$ram_mb" -ge 4096 ] && [ "$ram_mb" -le 262144 ] ||
  refuse "--ram-mb $ram_mb is not 4096 to 262144"
case $out in /*) ;; *) refuse "--out $out is not an absolute path";; esac
in=$(CDPATH= cd -- "$input_dir" && pwd -P)
repo=$(CDPATH= cd -- "$(dirname -- "$0")/../../.." && pwd -P)
inputs=(XCODE_TAR xcode.tar RUNTIME_AAR runtime.aar AEA_KEY_FILE aea.key IOSWORLD_TAR iOSWorld-c59287b6.tar.gz
  WDA_BUNDLE A-wda-16.17.7-selective-visible-15cbe66.bundle HARNESS_BUNDLE A-int-a574179-b3rescue-0bbea1e.bundle)
[ -z "$macpack" ] || inputs+=(APPS_TAR iosworld-apps.tar.gz ASU_TAR applesimutils.tar.gz)
for ((i = 1; i < ${#inputs[@]}; i += 2)); do
  f=$in/${inputs[i]}
  [ -f "$f" ] && [ -s "$f" ] || refuse "$f is missing or empty"
done

key=$HOME/.ssh/hosted pw=$HOME/.xnu-guest-password
if [ -e "$key" ] || [ -L "$key" ]; then
  [ -f "$key" ] && [ ! -L "$key" ] || die "$key is not a regular file"
  mode=$(stat -c %a -- "$key")
  [ $((8#$mode & 077)) = 0 ] || die "$key has mode 0$mode, open to group or others"
  [ -f "$key.pub" ] || die "$key exists without $key.pub"
fi
if [ -e "$pw" ] || [ -L "$pw" ]; then
  [ -f "$pw" ] && [ ! -L "$pw" ] || die "$pw is not a regular file"
  mode=$(stat -c %a -- "$pw")
  [ "$mode" = 600 ] || [ "$mode" = 400 ] || die "$pw has mode 0$mode, not 0600 or 0400"
  head -n 1 -- "$pw" | grep -q . || die "$pw has an empty first line"
fi
tmp_pw= tmp_env=
trap 'rm -f -- ${tmp_pw:+"$tmp_pw"} ${tmp_env:+"$tmp_env"}' EXIT
if [ ! -e "$key" ]; then
  [ -d "$HOME/.ssh" ] || mkdir -m 700 -- "$HOME/.ssh"
  ssh-keygen -q -t ed25519 -N '' -C xnulinux-guest -f "$key" || die "ssh-keygen could not make $key"
  [ -f "$key" ] && [ -f "$key.pub" ] || die "ssh-keygen did not make $key and $key.pub"
fi
if [ ! -e "$pw" ]; then
  tmp_pw=$(umask 077 && mktemp -- "$pw.XXXXXX")
  python3 -I -c 'import secrets, string, sys
a = string.ascii_letters + string.digits
sys.stdout.write("".join(secrets.choice(a) for _ in range(24)) + "\n")' > "$tmp_pw" ||
    die "could not make the password for $pw"
  mv -fT -- "$tmp_pw" "$pw"; tmp_pw=
fi

tmp_env=$(mktemp -- "$env_dir/.$(basename -- "$env_file").XXXXXX")
put() { printf 'export %s=%q\n' "$1" "$2"; }
{
  echo "# Generated by tools/cloud/host/gen-env.sh: rerun it instead of editing this file."
  put REPO "$repo"
  put OUT "$out"
  put PASSWORD_FILE "$pw"
  put SSH_KEY "$key"
  put SSH_PUB "$key.pub"
  for ((i = 0; i < ${#inputs[@]}; i += 2)); do put "${inputs[i]}" "$in/${inputs[i + 1]}"; done
  put UNIFIED 1
  put SEAL_PROMOTE 0
  put FKI_ARGS 'carve_base=0x600000000 carve_mb=32768'
  put CPUS "$cpus"
  put RAM_MB "$ram_mb"
} > "$tmp_env"
chmod 0644 -- "$tmp_env"
mv -fT -- "$tmp_env" "$env_file"; tmp_env=
echo "gen-env: wrote $env_file ($(grep -c '^export ' -- "$env_file") names)"
