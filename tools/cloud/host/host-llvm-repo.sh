#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# host-llvm-repo.sh: (on the host, as root, before host-packages.sh) makes llvm-21, clang-21 and lld-21 installable.
# When `apt-cache policy llvm-21` shows an install candidate (Ubuntu 26.04's own archive has them) it changes nothing
# and runs no apt-get. With no candidate it always runs apt-get update once and asks again before it decides: the
# package lists may be missing (a fresh cloud image never ran apt-get update) or half written (that image's own
# first-boot update still running, some lists in place but not yet the one holding llvm-21), and file names cannot tell
# a half-written set from a complete one. This is the only case it runs apt-get, and the only part that needs root
# besides writing under $APT_ETC: not root, it says so in one line and exits 2 before any apt-get call. That update runs
# as host-packages.sh runs its own: noninteractive, waiting up to 20 minutes for the dpkg lock (a fresh server's own
# first-boot apt run holds it for a while), and, as it does not wait for the lists lock that run holds, a failing update
# is retried every $APT_RETRY_SLEEP seconds (default 10), at most 30 tries, with one line on stderr per retry.
# Still none after it (Ubuntu 24.04): it needs gpg and curl, and adds apt.llvm.org's repository for this release,
# VERSION_CODENAME of $OS_RELEASE (default /etc/os-release): the key from https://apt.llvm.org/llvm-snapshot.gpg.key,
# taken only when gpg shows exactly one primary key in it and that key has the fingerprint $FPR, goes to
# $APT_ETC/keyrings/apt.llvm.org.asc and the line naming the repository and that key to
# $APT_ETC/sources.list.d/llvm21.list ($APT_ETC defaults to /etc/apt), each through a temporary file. When both files
# already hold that (the key still passing the check) it changes nothing and fetches nothing.
# Exit: 0 (the last line says "unchanged (...)" or "added ..."); 1 the key could not be fetched or is not the pinned one
# (nothing written); 2 wrong usage, not root when the package lists need updating, gpg or curl not on PATH, or no
# VERSION_CODENAME of lowercase letters in $OS_RELEASE (nothing written); otherwise the status of the failing command
# (apt-get update after its last try: nothing written).
set -euo pipefail
die() { echo "host-llvm-repo: $*" >&2; exit 2; }
FPR=6084F3CF814B57C1CF12EFD515CF4D18AF4F7421
URL=https://apt.llvm.org/llvm-snapshot.gpg.key
[ $# = 0 ] || die "usage: host-llvm-repo.sh"
candidate() {	# llvm-21 has an install candidate
  local policy
  policy=$(apt-cache policy llvm-21) || exit $?	# set -e is off inside a condition
  awk '$1 == "Candidate:" && $2 != "(none)" { f = 1 } END { exit !f }' <<< "$policy"
}
if ! candidate; then
  [ "$(id -u)" = 0 ] || die "not root: cannot update the package lists"
  i=1
  while s=0; DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=1200 -y -q update || s=$?
    [ $s != 0 ] && [ $i -lt 30 ]; do
    echo "host-llvm-repo: apt-get update failed (status $s), retry $i of 29 in ${APT_RETRY_SLEEP:-10} s" >&2
    sleep "${APT_RETRY_SLEEP:-10}"; i=$((i + 1))
  done
  [ $s = 0 ] || { echo "host-llvm-repo: apt-get update failed (status $s); nothing written" >&2; exit $s; }
fi
if candidate; then
  echo "host-llvm-repo: unchanged (llvm-21 is in the archive)"; exit 0
fi
for t in gpg curl; do command -v $t > /dev/null || die "$t is not on PATH; nothing written"; done
O=${OS_RELEASE:-/etc/os-release}
c=$(sed -n 's/^VERSION_CODENAME=//p' "$O" 2>/dev/null) || :
[[ $c =~ ^[a-z]+$ ]] || die "no VERSION_CODENAME of lowercase letters in $O"
A=${APT_ETC:-/etc/apt}
K=$A/keyrings/apt.llvm.org.asc
LIST=$A/sources.list.d/llvm21.list
line="deb [signed-by=/etc/apt/keyrings/apt.llvm.org.asc] https://apt.llvm.org/$c/ llvm-toolchain-$c-21 main"
tmpd=$(mktemp -d); tmp=; trap 'rm -rf "$tmpd"; rm -f "$tmp"' EXIT
mkdir -m 0700 "$tmpd/gnupg"
pinned() {	# pinned FILE: FILE holds exactly one primary key, and its fingerprint is $FPR
  gpg --homedir "$tmpd/gnupg" --batch --show-keys --with-colons "$1" 2>/dev/null |
    awk -F: -v want="$FPR" '$1 == "pub" { n++; p = 1; next } p && $1 == "fpr" { f = $10 } { p = 0 }
      END { exit !(n == 1 && f == want) }'
}
if [ -f "$K" ] && pinned "$K" && printf '%s\n' "$line" | cmp -s - "$LIST"; then
  echo "host-llvm-repo: unchanged (apt.llvm.org's repository for $c is in $LIST)"; exit 0
fi
curl -q -fsSL --proto '=https' --tlsv1.2 -o "$tmpd/key" "$URL" ||
  { echo "host-llvm-repo: could not fetch $URL (curl status $?); nothing written" >&2; exit 1; }
pinned "$tmpd/key" ||
  { echo "host-llvm-repo: $URL is not exactly one primary key with the fingerprint $FPR; nothing written" >&2; exit 1; }
put() {	# put FILE < CONTENT: FILE holds CONTENT (mode 0644), written through a temporary file next to it
  tmp=$(mktemp "$(dirname "$1")/.$(basename "$1").XXXXXX")
  cat > "$tmp"
  chmod 0644 "$tmp"
  mv -fT "$tmp" "$1"
  tmp=
}
mkdir -p "$A/keyrings" "$A/sources.list.d"
put "$K" < "$tmpd/key"
put "$LIST" <<< "$line"
echo "host-llvm-repo: added apt.llvm.org's repository for $c ($LIST; host-packages.sh updates the package lists)"
