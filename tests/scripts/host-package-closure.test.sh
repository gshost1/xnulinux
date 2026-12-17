#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/host-package-pins.py --check-closure on data-free synthetic .deb archives. The archives are only
# DEBIAN/control records built locally with dpkg-deb --root-owner-group --build; no package is installed, no apt or
# dpkg database is read, and no network or system command is used. python3-apt is the host parser being tested.
. "$(dirname "$0")/lib.sh"
[ "$(uname -s)" = Linux ] || { echo 'skipped: host package closure uses Linux dpkg-deb and python3-apt'; exit 0; }
command -v dpkg-deb > /dev/null || { echo 'skipped: host package closure needs dpkg-deb'; exit 0; }
/usr/bin/python3 -c 'import apt_pkg' 2>/dev/null || { echo 'skipped: host package closure needs python3-apt'; exit 0; }
S=$REPO/tools/cloud/host/host-package-pins.py

sha256() {	# sha256 FILE: the test fixtures are small enough to hash in one read
  PYTHONDONTWRITEBYTECODE=1 python3 -c \
    'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$1"
}

for c in apt-get apt-cache apt dpkg dpkg-query sudo reboot systemctl curl wget git; do stub "$c" < /dev/null; done
: > "$T/all-calls"

deb() {	# deb PACKAGE ARCH VERSION CONTROL-EXTRA: write the archive under its content digest and print its pin row
  local name=$1
  local arch=$2
  local version=$3
  local extra=$4
  local root=$T/work/build-package
  local out=$T/work/build.deb
  local digest
  rm -rf "$root" "$out"
  mkdir -p "$root/DEBIAN"
  {
    printf 'Package: %s\nVersion: %s\nArchitecture: %s\nMaintainer: Example <lin@example.com>\n' \
      "$name" "$version" "$arch"
    [ -z "$extra" ] || printf '%s\n' "$extra"
    printf 'Description: synthetic closure fixture\n'
  } > "$root/DEBIAN/control"
  dpkg-deb --root-owner-group --build "$root" "$out" > "$T/work/build.out" 2> "$T/work/build.err" || {
    cat "$T/work/build.out" "$T/work/build.err" >&2
    exit 1
  }
  digest=$(sha256 "$out")
  mv "$out" "$A/$digest.deb"
  printf '%s\t%s\t%s\t%s\n' "$name" "$arch" "$version" "$digest"
}

fixture() {	# fixture [MODE]: a sorted direct manifest and locked closure; MODE introduces one defect
  local mode=${1:-ok}
  rm -rf "$T/work"
  mkdir -p "$T/work/archives"
  A=$T/work/archives; ARCHIVES=$A; DIRECT=$T/work/direct; LOCK=$T/work/lock
  local alpha_deps='transitive (>= 2:1.0~beta), virtual (>= 1:3.0~rc1), unversioned-virtual, choose-impl | fallback-impl, anytool:any, cyclic, native-tool:native, explicit-tool:arm64'
  local alpha_extra
  local folded_alpha_deps
  local predep_requirement=0.9
  local transitive_version='2:1.0'
  local virtual_provides='Provides: virtual (= 1:3.0)'
  local anytool_extra='Multi-Arch: allowed'
  local explicit_arch=arm64
  local include_transitive=1
  local include_fallback=1
  local include_unused=0
  case $mode in
  ok) ;;
  no-transitive-pin) include_transitive=0;;
  low-transitive) transitive_version='2:0.9';;
  low-predep) predep_requirement=1.1;;
  no-alternative)
    alpha_deps='transitive (>= 2:1.0~beta), virtual (>= 1:3.0~rc1), unversioned-virtual, choose-impl (>= 2) | fallback-impl (>= 2), anytool:any, cyclic, native-tool:native, explicit-tool:arm64';;
  one-alternative) include_fallback=0;;
  low-versioned-provide) virtual_provides='Provides: virtual (= 1:2.9)';;
  unversioned-provide-for-versioned) virtual_provides='Provides: virtual';;
  any-not-allowed) anytool_extra='';;
  explicit-arch-all) explicit_arch=all;;
  explicit-arch-mismatch)
    alpha_deps=${alpha_deps/explicit-tool:arm64/explicit-tool:i386};;
  extra-unreachable) include_unused=1;;
  *) echo "fixture: unknown mode $mode" >&2; exit 1;;
  esac
  folded_alpha_deps=${alpha_deps/, unversioned-virtual/,$'\n' unversioned-virtual}
  alpha_extra=$(printf 'Pre-Depends: predep (>= %s)\nDepends: %s' "$predep_requirement" "$folded_alpha_deps")
  printf 'alpha\tarm64\t1:1.0~alpha-1\n' > "$DIRECT"
  {
    deb alpha arm64 '1:1.0~alpha-1' "$alpha_extra"
    deb anytool arm64 1 "$anytool_extra"
    deb choose-impl arm64 1 ''
    deb cyclic arm64 1 'Depends: transitive'
    deb explicit-tool "$explicit_arch" 1 ''
    [ "$include_fallback" = 0 ] || deb fallback-impl arm64 1 ''
    deb native-tool arm64 1 ''
    deb plain-provider all 2.0 'Provides: unversioned-virtual'
    deb predep arm64 1.0 ''
    [ "$include_transitive" = 0 ] || deb transitive arm64 "$transitive_version" 'Depends: cyclic'
    [ "$include_unused" = 0 ] || deb unused arm64 1 ''
    deb virtual-provider arm64 1.0 "$virtual_provides"
  } | LC_ALL=C sort > "$LOCK"
  SHA=$(sha256 "$LOCK")
  cat > "$T/work/want" <<'EOF2'
alpha:arm64=1:1.0~alpha-1
anytool:arm64=1
choose-impl:arm64=1
cyclic:arm64=1
explicit-tool:arm64=1
fallback-impl:arm64=1
native-tool:arm64=1
plain-provider=2.0
predep:arm64=1.0
transitive:arm64=2:1.0
virtual-provider:arm64=1.0
EOF2
}
fixture

run() {	# run ARGS...: the Python CLI; status in $s, stdout in $T/out, stderr in $T/err
  : > "$T/calls"
  PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 "$S" "$@" > "$T/out" 2> "$T/err"; s=$?
  cat "$T/calls" >> "$T/all-calls"
}
runf() { run --direct "$DIRECT" --lock "$LOCK" --sha256 "$SHA" --archives "$ARCHIVES" "$@"; }
ok() { [ $s = 0 ] && [ ! -s "$T/err" ]; }
own_failure() {	# own_failure STATUS [WORD]: nothing on stdout, one own stderr line, optionally containing WORD
  [ $s = "$1" ] && [ ! -s "$T/out" ] && [ "$(wc -l < "$T/err")" = 1 ] &&
    grep -q '^host-package-pins: ' "$T/err" && { [ $# = 1 ] || grep -q -- "$2" "$T/err"; }
}
closure_failed() { own_failure 1 "$@"; }
invalid() { own_failure 2 "$@"; }

runf --check-closure
check 'closure preflight: status 0, no stderr' ok
check '... exact requests for the whole reachable closure, epochs and tildes kept' \
  eval 'cmp -s "$T/out" "$T/work/want"'
cp "$T/out" "$T/first"
runf --check-closure
check 'a second closure run over the same inputs: byte-identical deterministic output' \
  eval '[ $s = 0 ] && cmp -s "$T/out" "$T/first" && cmp -s "$T/out" "$T/work/want"'

fixture one-alternative
runf --check-closure
check 'an alternative group with only one pinned satisfying choice: closure succeeds' ok
check '... and the unpinned alternative is not required or emitted' eval 'not grep -q fallback-impl "$T/out"'

fixture extra-unreachable
runf
check 'without --check-closure an unreachable transitive pin does not change preflight behavior' ok
runf --check-closure
check 'with --check-closure the same unreachable extra pin is rejected before output' \
  closure_failed 'unreachable extra pin'

fixture no-transitive-pin
runf --check-closure
check 'a Depends package absent from the lock: closure failure, no stdout' closure_failed transitive
fixture low-transitive
runf --check-closure
check 'a Depends version too low across an epoch and tilde comparison: closure failure' closure_failed transitive
fixture low-predep
runf --check-closure
check 'a Pre-Depends version too low: closure failure naming the field' closure_failed Pre-Depends
fixture no-alternative
runf --check-closure
check 'an alternative group whose pinned choices are all too old: closure failure' closure_failed choose-impl
fixture low-versioned-provide
runf --check-closure
check 'a versioned Provides below the required virtual version: closure failure' closure_failed virtual
fixture unversioned-provide-for-versioned
runf --check-closure
check 'an unversioned Provides asked for a versioned virtual package: closure failure' closure_failed virtual
fixture any-not-allowed
runf --check-closure
check 'a :any dependency on a package without Multi-Arch allowed: closure failure' closure_failed 'anytool:any'
fixture explicit-arch-all
runf --check-closure
check 'an architecture-all package asked as :arm64: closure succeeds as the arm64 target' ok
check '... and its exact request stays unqualified as an architecture-all package' \
  eval 'grep -qx "explicit-tool=1" "$T/out" && not grep -q "explicit-tool:arm64" "$T/out"'
fixture explicit-arch-mismatch
runf --check-closure
check 'an arm64 package asked as :i386: closure failure' closure_failed 'explicit-tool:i386'

fixture
runf --check-closure
check 'the positive fixture still passes after the negative controls' ok

fixture
PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -S "$S" --direct "$DIRECT" --lock "$LOCK" --sha256 "$SHA" \
  --archives "$ARCHIVES" --check-closure > "$T/out" 2> "$T/err"; s=$?
check 'python3-apt unavailable in closure mode: clear failure, status 2, no stdout' invalid python3-apt

runf --unknown
check 'an unknown option with closure inputs: argparse refuses it before any query' \
  eval '[ $s = 2 ] && [ ! -s "$T/out" ] && grep -q "unrecognized arguments" "$T/err" && [ ! -s "$T/calls" ]'

check 'no apt, dpkg, installer, network or system command was called by any run' \
  eval 'not grep -Eq "^(apt-get|apt-cache|apt|dpkg|dpkg-query|sudo|reboot|systemctl|curl|wget|git)( |$)" "$T/all-calls"'
finish
