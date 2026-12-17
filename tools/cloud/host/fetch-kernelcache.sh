#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# fetch-kernelcache.sh OUT_FILE: (on the host, as the build user) fetches Apple's kernelcache, which the kernel
# collection is built from, and writes it unpacked to OUT_FILE. Everything is pinned in kernelcache.lock next to this
# script ($KERNELCACHE_LOCK overrides it): the macOS build, the restore image's address, the member in it and the size
# and SHA-256 of the unpacked file. scripts/apple-kc/im4p.py ($IM4P overrides its path) reads only that member out of
# the restore image, by HTTP range requests, and unpacks it (lzfse decodes Apple's LZFSE) into a temporary file beside
# OUT_FILE; Apple's CDN sometimes resets a connection, so a failing im4p.py is run again, at most 3 times in all, 5 s
# apart ($KC_RETRY_SLEEP overrides the 5). Only a file of the pinned size and SHA-256 is moved into place, mode 0644.
# "unchanged" means OUT_FILE already has the pinned size and SHA-256: nothing is fetched.
# Exit: 0 (the last line says "unchanged" or "wrote"); 1 im4p.py failed three times or the file it wrote does not match
# a pin (one line on stderr says which; OUT_FILE is left as it was); 2 refused before anything ran: the usage,
# OUT_FILE's directory missing or OUT_FILE a directory, a missing or malformed lock value, no im4p.py or no lzfse (one
# line on stderr, nothing fetched or written).
set -euo pipefail
refuse() { echo "fetch-kernelcache: $*" >&2; exit 2; }
die() { echo "fetch-kernelcache: $*" >&2; exit 1; }
[ $# = 1 ] && [ -n "$1" ] || refuse "usage: fetch-kernelcache.sh OUT_FILE"
out=$1
dir=$(dirname "$out")
[ ! -d "$out" ] || refuse "$out is a directory"
[ -d "$dir" ] || refuse "no directory $dir for $out"
lock=${KERNELCACHE_LOCK:-$(dirname "$0")/kernelcache.lock}
im4p=${IM4P:-$(dirname "$0")/../../../scripts/apple-kc/im4p.py}
[ -f "$lock" ] || refuse "no lock file $lock"
. "$lock"
pin() {	# pin NAME REGEX: NAME is set in the lock and matches REGEX
  [[ ${!1:-} =~ $2 ]] || refuse "$lock: $1 is missing or malformed (${!1:-})"
}
pin KC_BUILD '^[0-9A-Za-z]+$'
pin KC_IPSW_URL '^https://[^[:space:]]+$'
pin KC_MEMBER '^[A-Za-z0-9._-]+$'
pin KC_SIZE '^[1-9][0-9]*$'
pin KC_SHA256 '^[0-9a-f]{64}$'
[ -f "$im4p" ] || refuse "no im4p.py at $im4p"
command -v lzfse > /dev/null || refuse "lzfse is missing: run tools/cloud/host/host-packages.sh first"

size() { wc -c < "$1" | tr -d ' '; }
sha() { sha256sum < "$1" | cut -d' ' -f1; }
if [ -f "$out" ] && [ "$(size "$out")" = "$KC_SIZE" ] && [ "$(sha "$out")" = "$KC_SHA256" ]; then
  echo "fetch-kernelcache: unchanged ($KC_BUILD)"; exit 0
fi

tmp=; trap '[ -z "$tmp" ] || rm -f "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
tmp=$(mktemp "$dir/.kernelcache.XXXXXX")
n=1
until python3 -I "$im4p" "$KC_IPSW_URL" "$tmp" "$KC_MEMBER"; do
  [ $n -lt 3 ] || die "im4p.py failed 3 times for $KC_MEMBER of $KC_IPSW_URL"
  echo "fetch-kernelcache: im4p.py failed (try $n of 3), trying again in ${KC_RETRY_SLEEP:-5} s" >&2
  n=$((n + 1)); sleep "${KC_RETRY_SLEEP:-5}"
done
got=$(size "$tmp")
[ "$got" = "$KC_SIZE" ] || die "the kernelcache has $got bytes, the pin KC_SIZE is $KC_SIZE"
got=$(sha "$tmp")
[ "$got" = "$KC_SHA256" ] || die "the kernelcache has sha256 $got, the pin KC_SHA256 is $KC_SHA256"
chmod 0644 "$tmp"
mv -fT "$tmp" "$out"; tmp=
echo "fetch-kernelcache: wrote $out ($KC_BUILD, $KC_SIZE bytes)"
