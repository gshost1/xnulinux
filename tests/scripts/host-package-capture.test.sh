#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/host-package-capture.py on a stand-in dpkg-query. The stand-in checks the query's arguments, prints
# rows from small fixtures in the test's temporary directory and can fail after partial output; no real dpkg database,
# apt command, installer or system state is read or changed.
. "$(dirname "$0")/lib.sh"
C=$REPO/tools/cloud/host/host-package-capture.py
M=$REPO/tools/cloud/host/host-package-manifest.py
K=7.0.0-test

stub dpkg-query <<'EOF2'
[ $# = 2 ] && [ "$1" = -W ] &&
  [ "$2" = '-f=${Package}\t${Architecture}\t${Version}\t${db:Status-Abbrev}\n' ] || exit 9
if [ -e "$T/query-fails" ]; then
  cat "$T/partial-output"
  echo 'dpkg-query: fake failure' >&2
  exit 7
fi
cat "$T/dpkg-output"
EOF2
for c in apt-get apt-cache dpkg sudo reboot systemctl; do stub "$c" < /dev/null; done

row() { printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4"; }
fixture() {
  ii='ii '
  {
    row zeta all '1:2.0+dfsg-1' "$ii"
    row removed arm64 9.9 'rc '
    row multi arm64 1.0 "$ii"
    row alpha arm64 '3.4+really1.2-5' "$ii"
    row unknown amd64 1.0 'un '
    row multi i386 '1.0+multi' "$ii"
    row half arm64 2.0 'iH '
    row unpacked arm64 2.0 'iU '
    row halfconf arm64 2.0 'iF '
    row trigwait arm64 2.0 'iW '
    row trigpend arm64 2.0 'it '
    row held arm64 2.0 'hi '
    row reinst arm64 2.0 'iiR'
    row linux-headers-7.0.0-test arm64 '7.0.0-1021.23+test.1' "$ii"
  } > "$T/dpkg-output"
  printf 'alpha\tarm64\t3.4+really1.2-5\nlinux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\nmulti\tarm64\t1.0\nmulti\ti386\t1.0+multi\nzeta\tall\t1:2.0+dfsg-1\n' > "$T/want"
}
fixture
: > "$T/all-calls"
run() {	# run ARGS...: the Python CLI; status in $s, stdout in $T/out, stderr in $T/err
  : > "$T/calls"
  PYTHONDONTWRITEBYTECODE=1 python3 "$C" "$@" > "$T/out" 2> "$T/err"; s=$?
  cat "$T/calls" >> "$T/all-calls"
}
ok() { [ $s = 0 ] && [ ! -s "$T/err" ]; }
malformed() {	# malformed [WORD]: status 2, nothing on stdout, one own stderr line, optionally containing WORD
  [ $s = 2 ] && [ ! -s "$T/out" ] && [ "$(wc -l < "$T/err")" = 1 ] &&
    grep -q '^host-package-capture: ' "$T/err" && { [ $# = 0 ] || grep -q -- "$1" "$T/err"; }
}
arches() { awk -F '\t' -v p="$1" '$1 == p { print $2 }' "$T/out"; }
no_rows_matching() { awk -F '\t' -v re="$1" '$1 ~ re { found = 1 } END { if (found) exit 1 }' "$T/out"; }
one_query() {	# one_query: exactly the dpkg-query stand-in ran, no installer, dpkg or system command
  [ "$(wc -l < "$T/calls")" = 1 ] && grep -q '^dpkg-query ' "$T/calls" &&
    not grep -Eq '^(apt-get|apt-cache|dpkg|sudo|reboot|systemctl)( |$)' "$T/calls"
}

run
check 'capture: status 0, no stderr' ok
check '... sorted package/architecture/version rows, LF-separated, nothing else' \
  eval 'cmp -s "$T/out" "$T/want"'
check '... the same package in two architectures is preserved as two rows' \
  eval '[ "$(arches multi)" = "$(printf "arm64\ni386")" ]'
check '... every valid row whose status is not exactly ii is absent' \
  eval 'no_rows_matching "^(removed|unknown|half|unpacked|halfconf|trigwait|trigpend|held|reinst)$"'
check '... exactly one read-only dpkg-query call, no installer or system command' one_query

cp "$T/out" "$T/first"
awk '{ a[NR] = $0 } END { for (i = NR; i > 0; i--) print a[i] }' "$T/dpkg-output" > "$T/reordered"
cp "$T/reordered" "$T/dpkg-output"
run
check 'reordered dpkg rows: byte-identical deterministic output' \
  eval '[ $s = 0 ] && cmp -s "$T/out" "$T/first" && cmp -s "$T/out" "$T/want"'
fixture

cat > "$T/packages" <<'EOF2'
# direct host inputs
zeta
alpha
linux-headers-@KERNEL@
EOF2
printf 'alpha\tarm64\t3.4+really1.2-5\nlinux-headers-7.0.0-test\tarm64\t7.0.0-1021.23+test.1\nzeta\tall\t1:2.0+dfsg-1\n' > "$T/want-manifest"
: > "$T/calls"
(set -o pipefail
  PYTHONDONTWRITEBYTECODE=1 python3 "$C" |
    PYTHONDONTWRITEBYTECODE=1 python3 "$M" --kernel "$K" --inventory /dev/stdin --packages "$T/packages"
) > "$T/out" 2> "$T/err"; s=$?
cat "$T/calls" >> "$T/all-calls"
check 'capture piped to host-package-manifest as /dev/stdin: status 0, the direct-input manifest' \
  eval '[ $s = 0 ] && cmp -s "$T/out" "$T/want-manifest" && [ ! -s "$T/err" ]'
check '... the pipeline made exactly one dpkg-query call and no installer or system call' one_query

bad_rows() {	# bad_rows DATA [WORD]: malformed capture output is refused before anything reaches stdout
  printf '%b' "$1" > "$T/dpkg-output"
  run
  malformed "$2"
}
check 'a row with two fields: refused' bad_rows 'alpha\tarm64\n' 'four fields'
check 'a row with five fields: refused' bad_rows 'alpha\tarm64\t1\tii \textra\n' 'four fields'
check 'an empty row after a valid row: refused' bad_rows 'alpha\tarm64\t1\tii \n\n' 'empty row'
check 'a row without its final newline: refused as truncated' bad_rows 'alpha\tarm64\t1\tii ' 'final newline'
check 'a CRLF row: refused' bad_rows 'alpha\tarm64\t1\tii \r\n' 'carriage return'
check 'non-UTF-8 output: refused' bad_rows 'alpha\tarm64\t1\tii \n\xff\n' 'UTF-8'
check 'an unknown three-character status: refused' bad_rows 'alpha\tarm64\t1\tzz \n' 'status'
check 'status ii without the trailing clean-status space: refused' bad_rows 'alpha\tarm64\t1\tii\n' 'status'
check 'a four-character status: refused' bad_rows 'alpha\tarm64\t1\tii  \n' 'status'
check 'an installed uppercase package name: refused' bad_rows 'Alpha\tarm64\t1\tii \n' 'package'
check 'an installed uppercase architecture: refused' bad_rows 'alpha\tARM64\t1\tii \n' 'architecture'
check 'an installed architecture starting with a digit: refused' bad_rows 'alpha\t64bit\t1\tii \n' 'architecture'
check 'an installed version not starting with a digit: refused' bad_rows 'alpha\tarm64\t+1\tii \n' 'version'

ii='ii '
{ row alpha arm64 1 "$ii"; row alpha arm64 2 "$ii"; } > "$T/dpkg-output"
run
check 'the same package and architecture twice: refused as duplicate, no partial stdout' malformed 'duplicate alpha arm64'
{ row alpha arm64 1 "$ii"; row alpha amd64 2 "$ii"; } > "$T/dpkg-output"
run
check 'the same package in two architectures only: not a duplicate, both rows emitted' \
  eval '[ $s = 0 ] && [ "$(cat "$T/out")" = "$(printf "alpha\tamd64\t2\nalpha\tarm64\t1")" ]'

{ row removed arm64 1 'rc '; row half arm64 2 'iU '; row held arm64 3 'hi '; } > "$T/dpkg-output"
run
check 'valid output with no clean installed row: refused rather than writing an empty inventory' malformed 'no installed'
: > "$T/dpkg-output"
run
check 'empty dpkg-query output: refused' malformed 'no package rows'

fixture
row alpha arm64 1 "$ii" > "$T/partial-output"
: > "$T/query-fails"
run
rm "$T/query-fails"
check 'dpkg-query failing after partial output: status 1, its partial stdout is discarded' \
  eval '[ $s = 1 ] && [ ! -s "$T/out" ] && [ "$(wc -l < "$T/err")" = 1 ] && grep -q "dpkg-query failed (status 7)" "$T/err"'

run --unknown
check 'an unknown argument: usage failure, no stdout and no query side effect' \
  eval '[ $s = 2 ] && [ ! -s "$T/out" ] && grep -q "unrecognized arguments" "$T/err" && [ ! -s "$T/calls" ]'
fixture
check 'no apt, dpkg, installer or system command was called by successful or failing runs' \
  eval 'not grep -Eq "^(apt-get|apt-cache|dpkg|sudo|reboot|systemctl)( |$)" "$T/all-calls"'
finish
