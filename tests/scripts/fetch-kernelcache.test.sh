#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/fetch-kernelcache.sh against a stand-in im4p.py ($IM4P, run by the real python3) and a stand-in lzfse.
# The "kernelcache" is a small fixture ($T/fixture) pinned by a test lock ($T/kc.lock). The stand-in im4p.py records
# its arguments in $T/calls as "im4p ARGUMENTS" and copies the fixture (or $T/serve when it exists) to its second
# argument; while $T/fails holds a number above 0 it lowers it by one and fails instead. Nothing is fetched from Apple.
. "$(dirname "$0")/lib.sh"
S=$REPO/tools/cloud/host/fetch-kernelcache.sh
D=$T/kc; OUT=$D/kernelcache
URL=https://example.invalid/UniversalMac_99.9_99Z999_Restore.ipsw MEMBER=kernelcache.release.test
umask 077
stub lzfse <<'EOF2'
exit 0
EOF2
cat > "$T/im4p.py" <<EOF2
import os, shutil, sys
T = '$T'
with open(T + '/calls', 'a') as f:
    f.write('im4p ' + ' '.join(sys.argv[1:]) + '\n')
if os.path.exists(T + '/fails'):
    n = int(open(T + '/fails').read())
    if n > 0:
        open(T + '/fails', 'w').write(str(n - 1))
        sys.exit('im4p.py: made-up connection reset by peer')
shutil.copyfile(T + '/serve' if os.path.exists(T + '/serve') else T + '/fixture', sys.argv[2])
EOF2
printf '\317\372\355\376 a made-up kernelcache\n' > "$T/fixture"
sum() { sha256sum < "$1" | cut -d' ' -f1; }
flip() { python3 -c 'import sys; b = bytearray(open(sys.argv[1], "rb").read()); b[-1] ^= 1; open(sys.argv[2], "wb").write(b)' "$@"; }
fresh() {	# an empty $D, the good test lock, no switch set
  rm -rf "$D" "$T/serve" "$T/fails"; mkdir -p "$D"
  cat > "$T/kc.lock" <<EOF2
KC_BUILD=99Z999
KC_IPSW_URL=$URL
KC_MEMBER=$MEMBER
KC_SIZE=$(wc -c < "$T/fixture" | tr -d ' ')
KC_SHA256=$(sum "$T/fixture")
EOF2
}
run() {
  : > "$T/calls"
  (KERNELCACHE_LOCK=${LOCK:-$T/kc.lock} IM4P=${IM:-$T/im4p.py} KC_RETRY_SLEEP=0 exec /bin/bash "$S" "$@") \
    > "$T/out" 2> "$T/err"; s=$?
}
last() { [ "$(tail -n 1 "$T/out")" = "$1" ]; }
calls() { [ "$(grep -c '^im4p ' "$T/calls")" = "$1" ]; }
only_out() { [ "$(ls -A "$D")" = kernelcache ]; }	# OUT_FILE and no temporary file
empty() { [ -z "$(ls -A "$D")" ]; }
good_call() {	# the one call: exactly the URL, a temporary file in OUT_FILE's directory (not OUT_FILE), the member
  local name url tmp member rest
  read -r name url tmp member rest < "$T/calls"
  calls 1 && [ "$url" = "$URL" ] && [ "$(dirname "$tmp")" = "$D" ] && [ "$tmp" != "$OUT" ] && [ "$member" = "$MEMBER" ] &&
    [ -z "$rest" ]
}
mode644() { [ "$(ls -l "$OUT" | cut -c1-10)" = -rw-r--r-- ]; }
wrote() { last "fetch-kernelcache: wrote $OUT (99Z999, $(wc -c < "$T/fixture" | tr -d ' ') bytes)"; }

fresh; run "$OUT"
check 'a good run: status 0' [ $s = 0 ]
check '... im4p.py got exactly the URL, a temporary file in OUT_FILE'"'"'s directory and the member' good_call
check '... OUT_FILE has the fixture'"'"'s bytes, mode 0644' eval 'cmp -s "$T/fixture" "$OUT" && mode644'
check '... no temporary file left' only_out
check '... the last line says wrote, the build and the size' wrote

run "$OUT"
check 'a second run: status 0, unchanged, im4p.py not called' \
  eval '[ $s = 0 ] && last "fetch-kernelcache: unchanged (99Z999)" && calls 0'

fresh; flip "$T/fixture" "$OUT"; run "$OUT"
check 'OUT_FILE of the right size with a wrong sum: fetched again and replaced' \
  eval '[ $s = 0 ] && calls 1 && cmp -s "$T/fixture" "$OUT" && mode644 && only_out && wrote'

fresh; echo 2 > "$T/fails"; run "$OUT"
check 'im4p.py failing twice, then not: 3 calls, status 0, OUT_FILE written' \
  eval '[ $s = 0 ] && calls 3 && cmp -s "$T/fixture" "$OUT" && only_out && wrote'
check '... one line on stderr per retry' [ "$(grep -c '^fetch-kernelcache: im4p.py failed (try [12] of 3)' "$T/err")" = 2 ]

fresh; echo 3 > "$T/fails"; run "$OUT"
check 'im4p.py failing three times: exactly 3 calls, status 1, no OUT_FILE, no temporary file' \
  eval '[ $s = 1 ] && calls 3 && empty && grep -q "failed 3 times" "$T/err"'

old() { printf 'a kernelcache from before\n' > "$OUT"; cp -p "$OUT" "$T/old"; }
untouched() { cmp -s "$T/old" "$OUT" && only_out; }
fresh; old; { cat "$T/fixture"; printf x; } > "$T/serve"; run "$OUT"
check 'im4p.py writing a wrong size: status 1 naming KC_SIZE, the old OUT_FILE untouched, no temporary file' \
  eval '[ $s = 1 ] && calls 1 && grep -q "KC_SIZE" "$T/err" && not grep -q KC_SHA256 "$T/err" && untouched'
fresh; old; flip "$T/fixture" "$T/serve"; run "$OUT"
check 'im4p.py writing the right size with a wrong sum: status 1 naming KC_SHA256, the old OUT_FILE untouched' \
  eval '[ $s = 1 ] && calls 1 && grep -q "KC_SHA256" "$T/err" && not grep -q KC_SIZE "$T/err" && untouched'

refused() {	# status 2, one line on stderr, im4p.py not called, nothing written in $D
  [ $s = 2 ] && [ "$(wc -l < "$T/err")" = 1 ] && grep -q '^fetch-kernelcache: ' "$T/err" && calls 0 && empty
}
fresh; run; check 'no argument: refused' refused
fresh; run "$OUT" extra; check 'two arguments: refused' refused
fresh; run ""; check 'an empty argument: refused' refused
fresh; run "$D/no-such-dir/kernelcache"; check 'OUT_FILE'"'"'s directory missing: refused' refused
fresh; mkdir "$D/sub"; run "$D/sub"; rmdir "$D/sub"; check 'OUT_FILE a directory: refused' refused
for kv in KC_BUILD= KC_IPSW_URL= KC_IPSW_URL=http://example.invalid/x.ipsw KC_MEMBER= KC_MEMBER=a/b KC_SIZE= \
  KC_SIZE=0123 KC_SIZE=1k KC_SHA256= KC_SHA256=abc KC_SHA256=$(printf 'A%.0s' {1..64}); do
  fresh; printf '%s\n' "$kv" >> "$T/kc.lock"; run "$OUT"
  check "a lock with $kv: refused" refused
done
fresh; LOCK=$T/no-such.lock run "$OUT"; check 'no lock file: refused' refused
fresh; IM=$T/no-such-im4p.py run "$OUT"; check 'no im4p.py: refused' refused
mkdir -p "$T/nolz"; ln -s "$(command -v dirname)" "$T/nolz/dirname"
nolz() {	# nolz [VAR=VALUE...]: the script with only dirname on PATH, so no lzfse
  : > "$T/calls"
  (env PATH="$T/nolz" KC_RETRY_SLEEP=0 "$@" /bin/bash "$S" "$OUT") > "$T/out" 2> "$T/err"; s=$?
}
fresh; nolz KERNELCACHE_LOCK="$T/kc.lock" IM4P="$T/im4p.py"
check 'lzfse not on PATH: refused with the line naming host-packages.sh' eval 'refused &&
  [ "$(cat "$T/err")" = "fetch-kernelcache: lzfse is missing: run tools/cloud/host/host-packages.sh first" ]'

L=$REPO/tools/cloud/host/kernelcache.lock
shipped_lock() {
  [ "$(grep -E '^[A-Za-z0-9_]+=' "$L" | cut -d= -f1 | tr '\n' ' ')" = 'KC_BUILD KC_IPSW_URL KC_MEMBER KC_SIZE KC_SHA256 ' ] &&
    [ "$(env -i /bin/bash -c '. "$1" && printf "%s\n" "$KC_BUILD" "$KC_IPSW_URL" "$KC_MEMBER" "$KC_SIZE" "$KC_SHA256"' _ "$L")" = \
'26B123
https://updates.cdn-apple.com/2026FallFCS/c9671975-52db-4fb5-9af2-00217169ba8d/UniversalMac_27.2_26B123_Restore.ipsw
kernelcache.release.vma2
81674240
01332067965f721b7e6984348510b717ff346d253d7639212dcd9f6c6161afaf' ]
}
check 'the shipped kernelcache.lock parses and holds exactly the five pinned values' shipped_lock
fresh; (IM4P=$T/im4p.py KC_RETRY_SLEEP=0 exec /bin/bash "$S" "$OUT") > "$T/out" 2> "$T/err"; s=$?
check 'the shipped lock passes the refusals (im4p.py gets its URL; status 1 at the fixture'"'"'s size)' \
  eval '[ $s = 1 ] && grep -q "^im4p https://updates.cdn-apple.com/.*_26B123_Restore.ipsw .* kernelcache.release.vma2\$" "$T/calls" &&
    grep -q "KC_SIZE is 81674240" "$T/err" && empty'
check 'the default im4p.py path, relative to the script, is the repository'"'"'s scripts/apple-kc/im4p.py' \
  test -f "$(dirname "$S")/../../../scripts/apple-kc/im4p.py"
fresh; nolz KERNELCACHE_LOCK="$T/kc.lock"
check '... and the shipped script finds it with no $IM4P (it gets past that check to the lzfse one, not running it)' \
  eval 'refused && grep -q "lzfse is missing" "$T/err"'
finish
