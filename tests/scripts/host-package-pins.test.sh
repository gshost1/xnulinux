#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/host-package-pins.py on tiny synthetic archives. An archive is only control-style identity fields;
# the dpkg-deb stand-in faithfully implements the CLI's one `dpkg-deb -f ARCHIVE Package Architecture Version` query
# against those fields, so no real dpkg database, apt command, installer, network or system state is read or changed.
. "$(dirname "$0")/lib.sh"
S=$REPO/tools/cloud/host/host-package-pins.py

sha256() {	# sha256 FILE: the test fixtures are small enough to hash in one read
  PYTHONDONTWRITEBYTECODE=1 python3 -c \
    'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$1"
}

stub dpkg-deb <<'EOF2'
[ $# = 5 ] && [ "$1" = -f ] && [ "$3" = Package ] && [ "$4" = Architecture ] && [ "$5" = Version ] || exit 9
[ -f "$2" ] || exit 8
if [ -e "$T/query-fails" ]; then
  echo 'dpkg-deb: fake query failure' >&2
  exit 7
fi
package=$(sed -n 's/^Package: //p' "$2" | head -n 1)
architecture=$(sed -n 's/^Architecture: //p' "$2" | head -n 1)
version=$(sed -n 's/^Version: //p' "$2" | head -n 1)
[ -n "$package" ] && [ -n "$architecture" ] && [ -n "$version" ] || exit 7
mode=
[ ! -r "$T/query-output-mode" ] || mode=$(cat "$T/query-output-mode")
case $mode in
raw)
  printf '%s\n%s\n%s\n' "$package" "$architecture" "$version"
  exit;;
extra-field)
  printf 'Package: %s\nArchitecture: %s\nVersion: %s\nExtra: x\n' "$package" "$architecture" "$version"
  exit;;
empty-version)
  printf 'Package: %s\nArchitecture: %s\nVersion: \n' "$package" "$architecture"
  exit;;
esac
printf 'Package: %s\nArchitecture: %s\nVersion: %s\n' "$package" "$architecture" "$version"
EOF2
for c in apt-get apt-cache apt dpkg sudo reboot systemctl curl wget git; do stub "$c" < /dev/null; done
: > "$T/all-calls"

deb() {	# deb PACKAGE ARCH VERSION: write the archive under its content digest and print its pin row
  local body=$T/deb-body digest
  printf 'Package: %s\nArchitecture: %s\nVersion: %s\n' "$1" "$2" "$3" > "$body"
  digest=$(sha256 "$body")
  mv "$body" "$A/$digest.deb"
  printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$digest"
}

fixture() {	# fixture: a sorted direct manifest and a sorted lock with one transitive pin, created out of order
  rm -rf "$T/work"
  mkdir -p "$T/work/archives"
  A=$T/work/archives ARCHIVES=$A DIRECT=$T/work/direct LOCK=$T/work/lock
  printf 'alpha\tarm64\t3.4+really1.2-5\nzeta\tall\t1:2.0+dfsg-1\n' > "$DIRECT"
  {
    deb zeta all '1:2.0+dfsg-1'
    deb alpha arm64 '3.4+really1.2-5'
    deb transitive arm64 '2:9.9~beta+1'
  } | LC_ALL=C sort > "$LOCK"
  SHA=$(sha256 "$LOCK")
  printf 'alpha:arm64=3.4+really1.2-5\ntransitive:arm64=2:9.9~beta+1\nzeta=1:2.0+dfsg-1\n' > "$T/work/want"
}
fixture

run() {	# run ARGS...: the Python CLI; status in $s, stdout in $T/out, stderr in $T/err
  : > "$T/calls"
  PYTHONDONTWRITEBYTECODE=1 python3 "$S" "$@" > "$T/out" 2> "$T/err"; s=$?
  cat "$T/calls" >> "$T/all-calls"
}
runf() { run --direct "$DIRECT" --lock "$LOCK" --sha256 "$SHA" --archives "$ARCHIVES" "$@"; }
relock() { SHA=$(sha256 "$LOCK"); }
deb_calls() { awk '$1 == "dpkg-deb" && $2 == "-f" { n++ } END { print n + 0 }' "$T/calls"; }
ok() { [ $s = 0 ] && [ ! -s "$T/err" ]; }
own_failure() {	# own_failure STATUS [WORD]: nothing on stdout, one own stderr line, optionally containing WORD
  [ $s = "$1" ] && [ ! -s "$T/out" ] && [ "$(wc -l < "$T/err")" = 1 ] &&
    grep -q '^host-package-pins: ' "$T/err" && { [ $# = 1 ] || grep -q -- "$2" "$T/err"; }
}
invalid() { own_failure 2 "$@"; }
verify_failed() { own_failure 1 "$@"; }

runf
check 'preflight: status 0, no stderr' ok
check '... exact requests for every direct and transitive pin, arm64 qualified and all unqualified, epochs kept' \
  eval 'cmp -s "$T/out" "$T/work/want"'
check '... each of the three locked archives was queried once and nothing else was called' \
  eval '[ "$(deb_calls)" = 3 ] && [ "$(wc -l < "$T/calls")" = 3 ]'
cp "$T/out" "$T/first"
runf
check 'a second run over the same inputs: byte-identical deterministic output' \
  eval '[ $s = 0 ] && cmp -s "$T/out" "$T/first" && cmp -s "$T/out" "$T/work/want"'

wrong=$SHA
case ${wrong:0:1} in 0) wrong=1${wrong:1};; *) wrong=0${wrong:1};; esac
SHA=$wrong
runf
check 'a trusted lock digest that does not match the lock bytes: verification failure, no stdout' \
  verify_failed 'SHA-256 mismatch'
fixture

awk -F '\t' '$1 != "alpha"' "$LOCK" > "$T/new-lock" && mv "$T/new-lock" "$LOCK"
relock
runf
check 'a direct package absent from the lock: verification failure naming the missing pin' \
  verify_failed 'alpha arm64 3.4+really1.2-5 has no pin'
fixture
awk 'BEGIN { FS = OFS = "\t" } $1 == "alpha" { $3 = "9.9" } { print }' "$LOCK" > "$T/new-lock" && mv "$T/new-lock" "$LOCK"
relock
runf
check 'a direct package pinned at another exact version: verification failure naming both versions' \
  verify_failed 'not direct arm64 3.4+really1.2-5'
fixture
awk 'BEGIN { FS = OFS = "\t" } $1 == "alpha" { $2 = "all" } { print }' "$LOCK" > "$T/new-lock" && mv "$T/new-lock" "$LOCK"
relock
runf
check 'a direct package pinned at another architecture: verification failure' verify_failed 'pinned as all'
fixture

digest=$(awk -F '\t' '$1 == "transitive" { print $4 }' "$LOCK")
rm "$A/$digest.deb"
runf
check 'a missing transitive archive: verification failure, no partial request output' \
  verify_failed 'missing archive'
fixture
deb rogue all 1.0 > /dev/null
runf
check 'an extra validly named archive outside the lock: verification failure' verify_failed 'extra archive'
fixture
printf 'x' > "$A/not-a-digest.deb"
runf
check 'an archive file not named <lowercase-sha256>.deb: invalid input' invalid 'archive name'
fixture

digest=$(awk -F '\t' '$1 == "transitive" { print $4 }' "$LOCK")
printf 'drift' >> "$A/$digest.deb"
runf
check 'transitive archive content drifting from its pinned digest: verification failure before any output' \
  verify_failed 'SHA-256 mismatch for transitive'
fixture

digest=$(awk -F '\t' '$1 == "transitive" { print $4 }' "$LOCK")
sed 's/^Version: .*/Version: 2:9.8~beta+1/' "$A/$digest.deb" > "$T/changed-deb"
newdigest=$(sha256 "$T/changed-deb")
mv "$T/changed-deb" "$A/$newdigest.deb"
rm "$A/$digest.deb"
awk -v p=transitive -v d="$newdigest" 'BEGIN { FS = OFS = "\t" } $1 == p { $4 = d } { print }' \
  "$LOCK" > "$T/new-lock" && mv "$T/new-lock" "$LOCK"
relock
runf
check 'a correctly pinned extra transitive archive whose dpkg identity drifts: verification failure' \
  verify_failed 'identity mismatch for transitive'
fixture

: > "$T/query-fails"
runf
rm "$T/query-fails"
check 'dpkg-deb failing on an archive: verification failure, no partial stdout' verify_failed 'dpkg-deb failed'

bad_query_output() {	# bad_query_output MODE: malformed query output is a verification failure, never output
  printf '%s\n' "$1" > "$T/query-output-mode"
  runf
  rm "$T/query-output-mode"
  verify_failed 'output is not Package'
}
check 'dpkg-deb raw values without field names: refused as malformed query output' bad_query_output raw
check 'dpkg-deb output with a fourth field: refused as malformed query output' bad_query_output extra-field
check 'dpkg-deb output with an empty Version field: refused as malformed query output' bad_query_output empty-version

bad_direct() {	# bad_direct DATA WORD: malformed direct input is refused before verification or output
  printf '%b' "$1" > "$T/bad-direct"
  DIRECT=$T/bad-direct
  runf
  invalid "$2"
}
check 'direct row with two fields: refused' bad_direct 'alpha\tarm64\n' 'expected 3 fields'
check 'direct row with four fields: refused' bad_direct 'alpha\tarm64\t1\textra\n' 'expected 3 fields'
check 'direct uppercase package name: refused' bad_direct 'Alpha\tarm64\t1\n' 'package name'
check 'direct uppercase architecture: refused' bad_direct 'alpha\tARM64\t1\n' 'architecture'
check 'direct version not starting with a digit: refused' bad_direct 'alpha\tarm64\t+1\n' 'version'
check 'direct duplicate package: refused' bad_direct 'alpha\tarm64\t1\nalpha\tall\t1\n' 'duplicate package alpha'
check 'direct rows out of package order: refused' \
  bad_direct 'zeta\tall\t1\nalpha\tarm64\t1\n' 'not sorted'
check 'direct empty row: refused' bad_direct 'alpha\tarm64\t1\n\n' 'empty row'
check 'direct CRLF row: refused' bad_direct 'alpha\tarm64\t1\r\n' 'carriage return'
check 'direct row without final newline: refused' bad_direct 'alpha\tarm64\t1' 'final newline'
printf '' > "$T/bad-direct"
DIRECT=$T/bad-direct
runf
check 'an empty direct manifest: refused' invalid 'no package rows'
fixture

zero=0000000000000000000000000000000000000000000000000000000000000000
bad_lock() {	# bad_lock DATA WORD: malformed lock input is hashed as given, then refused before verification or output
  printf '%b' "$1" > "$T/bad-lock"
  LOCK=$T/bad-lock
  relock
  runf
  invalid "$2"
}
check 'lock row with three fields: refused' bad_lock "alpha\tarm64\t1\n" 'expected 4 fields'
check 'lock row with five fields: refused' bad_lock "alpha\tarm64\t1\t$zero\textra\n" 'expected 4 fields'
check 'lock uppercase package name: refused' bad_lock "Alpha\tarm64\t1\t$zero\n" 'package name'
check 'lock architecture outside arm64/all: refused' bad_lock "alpha\tamd64\t1\t$zero\n" 'not arm64 or all'
check 'lock uppercase architecture: refused' bad_lock "alpha\tARM64\t1\t$zero\n" 'not arm64 or all'
check 'lock version not starting with a digit: refused' bad_lock "alpha\tarm64\t+1\t$zero\n" 'version'
check 'lock archive digest that is too short: refused' bad_lock "alpha\tarm64\t1\tabc\n" 'SHA-256'
check 'lock archive digest with a non-hex digit: refused' \
  bad_lock "alpha\tarm64\t1\tgggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg\n" 'SHA-256'
check 'lock archive digest with uppercase hex: refused' \
  bad_lock "alpha\tarm64\t1\tAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n" 'SHA-256'
check 'lock duplicate package: refused' \
  bad_lock "alpha\tarm64\t1\t$zero\nalpha\tall\t1\t$zero\n" 'duplicate package alpha'
check 'lock rows out of package order: refused' \
  bad_lock "zeta\tall\t1\t$zero\nalpha\tarm64\t1\t$zero\n" 'not sorted'
check 'lock empty row: refused' bad_lock "alpha\tarm64\t1\t$zero\n\n" 'empty row'
check 'lock CRLF row: refused' bad_lock "alpha\tarm64\t1\t$zero\r\n" 'carriage return'
check 'lock row without final newline: refused' bad_lock "alpha\tarm64\t1\t$zero" 'final newline'
printf '' > "$T/bad-lock"
LOCK=$T/bad-lock
relock
runf
check 'an empty lock: refused' invalid 'no package rows'
fixture

SHA=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
runf
check 'an uppercase trusted lock digest: invalid input' invalid --sha256
SHA=abc
runf
check 'a short trusted lock digest: invalid input' invalid --sha256
fixture

DIRECT=$T/no-such-direct
runf
check 'a missing direct manifest file: refused' invalid direct
fixture
LOCK=$T/no-such-lock
runf
check 'a missing lock file: refused' invalid lock
fixture
ARCHIVES=$T/no-such-archives
runf
check 'a missing archive directory: refused' invalid archives
fixture
ARCHIVES=$LOCK
runf
check 'an archive path that is a file: refused' invalid 'not a directory'
fixture

runf --unknown
check 'an unknown option: argparse refuses it before any query' \
  eval '[ $s = 2 ] && [ ! -s "$T/out" ] && grep -q "unrecognized arguments" "$T/err" && [ ! -s "$T/calls" ]'

check 'no apt, dpkg, installer, network or system command was called by any run' \
  eval 'not grep -Eq "^(apt-get|apt-cache|apt|dpkg|sudo|reboot|systemctl|curl|wget|git)( |$)" "$T/all-calls"'
finish
