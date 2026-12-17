#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/host-packages.sh on made-up lists ($HOST_PACKAGES) and the shipped one. uname -r says 7.0.0-test,
# id -u says the uid in $T/uid (0 unless a test says otherwise), $MODULES_DIR is $T/modules (no kernel build tree unless
# a test makes one), sleep is a stand-in ($APT_RETRY_SLEEP is 5), so nothing waits, and mktemp is a stand-in making the
# one pinned staging directory $T/stage, so a run leaving it behind makes the next one fail.
# dpkg-query is a stand-in that prints $T/status/NAME as the status abbreviation of NAME, or that status as a
# word with $T/version/NAME and $T/arch/NAME for the pinned-mode query (and fails like the real one, "no packages
# found", when there is no such file). apt-get is a stand-in that writes down its environment's
# DEBIAN_FRONTEND in $T/env; it fails (exit 6 for update, 7 for install) while $T/update-fails or $T/install-fails
# exists (update only as many more times as a number in $T/update-fails says, every time when it is empty), and its
# install marks every package named "ii " in $T/status unless $T/install-keeps-NAME exists. A pinned-mode .deb is a
# test identity row (package, architecture, version); installing it marks that package in $T/status, $T/version and
# $T/arch. python3 is a stand-in verifier (failing with the status in $T/pins-status when one is there), so no archive
# is really verified; markers in $T make it swap the lock or one archive after its stand-in verification returns.
# sudo, reboot, systemctl and add-apt-repository are stand-ins too, so a call of one is seen and never made.
. "$(dirname "$0")/lib.sh"
S=$REPO/tools/cloud/host/host-packages.sh
mkdir "$T/status" "$T/version" "$T/arch" "$T/modules" "$T/archives"; echo 0 > "$T/uid"
stub uname <<'EOF2'
[ "$*" = -r ] && echo 7.0.0-test
EOF2
stub id <<'EOF2'
[ "$*" = -u ] && cat "$T/uid"
EOF2
stub sleep < /dev/null
stub mktemp <<'EOF2'
[ "$1" = -d ] || exit 1
mkdir "$T/stage" 2>/dev/null || exit 1
printf '%s\n' "$T/stage"
EOF2
stub dpkg-query <<'EOF2'
f=
for n; do case $n in -f=*) f=${n#-f=};; esac; done
[ -f "$T/status/$n" ] || { echo "dpkg-query: no packages found matching $n" >&2; exit 1; }
case $f in
  *Version*Architecture*)
    v=; a=; w=not-installed; [ ! -f "$T/version/$n" ] || v=$(cat "$T/version/$n"); [ ! -f "$T/arch/$n" ] || a=$(cat "$T/arch/$n")
    case $(cat "$T/status/$n") in ii*) w=installed;; rc*) w=config-files;; esac
    printf '%s\t%s\t%s' "$w" "$v" "$a";;
  *) cat "$T/status/$n";;
esac
EOF2
stub apt-get <<'EOF2'
echo "${DEBIAN_FRONTEND-unset}" >> "$T/env"
for a; do case $a in update) [ -e "$T/update-fails" ] || exit 0
  n=$(cat "$T/update-fails"); [ -n "$n" ] || exit 6
  [ "$n" -gt 0 ] || exit 0; echo $((n - 1)) > "$T/update-fails"; exit 6;; esac; done
[ ! -e "$T/install-fails" ] || exit 7
sim=
for a; do [ "$a" != --simulate ] || sim=1; done
if [ -n "$sim" ]; then
  if [ -e "$T/sim-removes" ]; then
    while IFS= read -r n; do printf 'Remv %s [9.9]\n' "$n"; done < "$T/sim-removes"
  fi
  if [ -e "$T/sim-purges" ]; then
    while IFS= read -r n; do printf 'Purg %s [9.9]\n' "$n"; done < "$T/sim-purges"
  fi
  if [ ! -e "$T/sim-removes" ] && [ ! -e "$T/sim-purges" ]; then
    echo 'Inst simulated-package'
  fi
  exit 0
fi
for a; do case $a in
  -*|install|*::*) ;;
  *.deb)
    if IFS=$'\t' read -r pn pa pv < "$a"; then
      [ -e "$T/install-keeps-$pn" ] || {
        printf 'ii ' > "$T/status/$pn"; printf %s "$pv" > "$T/version/$pn"; printf %s "$pa" > "$T/arch/$pn"
      }
    fi;;
  *) [ -e "$T/install-keeps-$a" ] || printf 'ii ' > "$T/status/$a";;
esac; done
EOF2
stub python3 <<'EOF2'
if [ -e "$T/pins-status" ]; then
  echo 'host-package-pins: rejected' >&2
  exit "$(cat "$T/pins-status")"
fi
if [ -e "$T/swap-lock-after-verify" ]; then
  sed "1s/$DA/$EVIL/" "$T/pin-lock" > "$T/pin-lock.next"
  mv "$T/pin-lock.next" "$T/pin-lock"
  printf 'evilpkg\tarm64\t9.9\n' > "$T/archives/$EVIL.deb"
fi
if [ -e "$T/swap-deb-after-verify" ]; then
  printf 'evilpkg\tarm64\t9.9\n' > "$T/archives/$DA.deb"
fi
printf 'bc:arm64=1.2\nlibx=2.3\n'
EOF2
for c in sudo reboot systemctl add-apt-repository; do stub $c < /dev/null; done
run() {
  : > "$T/calls"; : > "$T/env"
  (
    unset HOST_PACKAGE_ARCHIVES HOST_PACKAGE_LOCK HOST_PACKAGE_DIRECT HOST_PACKAGE_LOCK_SHA256
    HOST_PACKAGES=${LIST:-$T/list} MODULES_DIR=$T/modules APT_RETRY_SLEEP=5 /bin/bash "$S" "$@"
  ) > "$T/out" 2> "$T/err"
  s=$?
  cat "$T/calls" >> "$T/all-calls"
}
runpinned_impl() {
  local omit=$1; shift
  : > "$T/calls"; : > "$T/env"
  (
    unset HOST_PACKAGE_ARCHIVES HOST_PACKAGE_LOCK HOST_PACKAGE_DIRECT HOST_PACKAGE_LOCK_SHA256
    export HOST_PACKAGES="${LIST:-$T/list}" MODULES_DIR="$T/modules" APT_RETRY_SLEEP=5
    if [ "$omit" = EMPTY_ARCHIVES ]; then export HOST_PACKAGE_ARCHIVES=
    elif [ "$omit" != HOST_PACKAGE_ARCHIVES ]; then export HOST_PACKAGE_ARCHIVES="$T/archives"; fi
    [ "$omit" = HOST_PACKAGE_LOCK ] || export HOST_PACKAGE_LOCK="$T/pin-lock"
    [ "$omit" = HOST_PACKAGE_DIRECT ] || export HOST_PACKAGE_DIRECT="$T/pin-direct"
    [ "$omit" = HOST_PACKAGE_LOCK_SHA256 ] || export HOST_PACKAGE_LOCK_SHA256="$DS"
    /bin/bash "$S" "$@"
  ) > "$T/out" 2> "$T/err"
  s=$?
  cat "$T/calls" >> "$T/all-calls"
}
runpinned() { runpinned_impl '' "$@"; }
runpinned_without() { local omit=$1; shift; runpinned_impl "$omit" "$@"; }
runpinned_empty_archives() { runpinned_impl EMPTY_ARCHIVES "$@"; }
last() { [ "$(tail -n 1 "$T/out")" = "$1" ]; }
stageless_calls() { sed "s|$T/stage|STAGE|g" "$T/calls"; }
first() {	# the root check may log one id -u first, and staging one mktemp before the verifier
  [ "$(stageless_calls | grep -v -e '^id -u$' -e '^mktemp ' | sed -n '1p')" = "$1" ]
}
apts() { [ "$(grep -c '^apt-get' "$T/calls")" = "$1" ]; }
st() { printf '%s ' "$2" > "$T/status/$1"; }	# st NAME STATE: dpkg says NAME is in STATE
apt_has() { grep '^apt-get' "$T/calls" | grep -Fq -- "$1"; }
O='-o DPkg::Lock::Timeout=1200 -y -q'
DA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
DB=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
DS=cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc
EVIL=eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee
export DA DB DS EVIL
printf 'bc\tarm64\t1.2\t%s\nlibx\tall\t2.3\t%s\n' "$DA" "$DB" > "$T/pin-lock"
printf 'bc\tarm64\t1.2\n' > "$T/pin-direct"
printf 'bc\tarm64\t1.2\n' > "$T/archives/$DA.deb"
printf 'libx\tall\t2.3\n' > "$T/archives/$DB.deb"
P='-o DPkg::Lock::Timeout=1200 -y -q -o Dir::Etc::SourceList=/dev/null -o Dir::Etc::SourceParts=/dev/null'
apt_calls() {
  grep '^apt-get' "$T/calls" | sed -E 's|/[^ ]+/([0-9a-f]{64}\.deb)|\1|g'
}
staged_debs_in_apt_calls() {
  stageless_calls | grep '^apt-get' |
    grep -Eo 'STAGE/archives/[0-9a-f]{64}\.deb' | wc -l | tr -d ' '
}
stage_dir_of_run() {
  stageless_calls | grep -q -- '--direct STAGE/direct' && printf '%s\n' "$T/stage"
}
pinapts() {
  printf 'apt-get %s --simulate install --no-install-recommends --no-remove --allow-downgrades %s.deb %s.deb\n' \
    "$P" "$DA" "$DB"
  printf 'apt-get %s install --no-install-recommends --no-remove --allow-downgrades %s.deb %s.deb' \
    "$P" "$DA" "$DB"
}

printf '# group one\nzlib1g-dev\nbc\n\n  # indented comment\nlinux-headers-@KERNEL@\nbc\n' > "$T/list"
run --print
check '--print: status 0' [ $s = 0 ]
check '... sorted, the kernel line resolved, no comment line, each once' \
  eval '[ "$(cat "$T/out")" = "$(printf "bc\nlinux-headers-7.0.0-test\nzlib1g-dev")" ]'
check '... no stand-in called but uname' eval '[ "$(cut -d" " -f1 "$T/calls" | sort -u)" = uname ]'

st bc ii; st zlib1g-dev ii; st linux-headers-7.0.0-test ii
run
check 'all installed: status 0, the last line says unchanged (3 packages)' \
  eval '[ $s = 0 ] && last "host-packages: unchanged (3 packages)"'
check '... no apt-get call' apts 0

mkdir -p "$T/modules/7.0.0-test/build"; : > "$T/modules/7.0.0-test/build/Makefile"
run --print
check 'the running kernel has a build tree ($MODULES_DIR/7.0.0-test/build/Makefile): --print leaves out its headers' \
  eval '[ $s = 0 ] && [ "$(cat "$T/out")" = "$(printf "bc\nzlib1g-dev")" ]'
rm "$T/status/linux-headers-7.0.0-test"; run
check '... an otherwise complete host: status 0, unchanged (2 packages), no apt-get call' \
  eval '[ $s = 0 ] && last "host-packages: unchanged (2 packages)" && apts 0'
check '... the headers package is not asked of dpkg-query' not called linux-headers
st zlib1g-dev rc; run
check '... zlib1g-dev in state rc: installed 1 of 2, the install names no headers package' \
  eval '[ $s = 0 ] && last "host-packages: installed 1 of 2 packages" &&
    called "install --no-install-recommends zlib1g-dev$" && not called linux-headers'
rm -r "$T/modules/7.0.0-test"; st linux-headers-7.0.0-test ii

st zlib1g-dev rc; rm "$T/status/linux-headers-7.0.0-test"
run
check 'one rc, one unknown to dpkg: status 0, the last line says installed 2 of 3' \
  eval '[ $s = 0 ] && last "host-packages: installed 2 of 3 packages"'
check '... two apt-get calls: update, then install' \
  eval '[ "$(grep "^apt-get" "$T/calls")" = "$(printf "apt-get %s update\napt-get %s install --no-install-recommends linux-headers-7.0.0-test zlib1g-dev" "$O" "$O")" ]'
check '... both with DEBIAN_FRONTEND=noninteractive' eval '[ "$(cat "$T/env")" = "$(printf "noninteractive\nnoninteractive")" ]'

st zlib1g-dev un
run
check 'one in state un: counts as missing, installed 1 of 3' \
  eval '[ $s = 0 ] && last "host-packages: installed 1 of 3 packages" && called "install --no-install-recommends zlib1g-dev$"'

updates() { [ "$(grep -c '^apt-get .* update$' "$T/calls")" = "$1" ]; }
st bc rc; : > "$T/update-fails"; run; rm "$T/update-fails"
check 'update always failing (exit 6): status 6 after exactly 30 update calls' eval '[ $s = 6 ] && updates 30'
check '... 29 retries, each a line on stderr and a sleep of $APT_RETRY_SLEEP, then one line naming update' \
  eval '[ "$(grep -c "retry" "$T/err")" = 29 ] && [ "$(grep -cx "sleep 5" "$T/calls")" = 29 ] &&
    [ "$(wc -l < "$T/err")" = 30 ] && [ "$(tail -n 1 "$T/err")" = "host-packages: apt-get update failed (status 6)" ]'
check '... no install call' not called '^apt-get .* install'

: > "$T/install-fails"; run; rm "$T/install-fails"
check 'install failing (exit 7): status 7' [ $s = 7 ]
check '... one line on stderr naming install' eval '[ "$(wc -l < "$T/err")" -eq 1 ] && grep -q "apt-get install" "$T/err"'
check '... no "installed" line' not grep -q 'host-packages: installed' "$T/out"

: > "$T/install-keeps-bc"; run; rm "$T/install-keeps-bc"
check 'install "succeeds" but bc still rc: status 1, one line naming bc' \
  eval '[ $s = 1 ] && [ "$(wc -l < "$T/err")" -eq 1 ] && grep -q "missing.*bc" "$T/err"'
check '... no "installed" line' not grep -q 'host-packages: installed' "$T/out"

echo 2 > "$T/update-fails"; run; rm "$T/update-fails"
check 'update failing twice, then working: 3 update calls, then the install, status 0' \
  eval '[ $s = 0 ] && updates 3 &&
    [ "$(grep "^apt-get" "$T/calls" | tail -n 1)" = "apt-get $O install --no-install-recommends bc" ]'
check '... one line on stderr and a sleep of $APT_RETRY_SLEEP per retry' \
  eval '[ "$(wc -l < "$T/err")" = 2 ] && [ "$(grep -c "retry" "$T/err")" = 2 ] &&
    [ "$(grep -cx "sleep 5" "$T/calls")" = 2 ]'

refused() {	# refused: status 2, one line on stderr, no apt-get or dpkg-query call
  [ $s = 2 ] && [ "$(wc -l < "$T/err")" -eq 1 ] && not called '^(apt-get|dpkg-query)'
}
printf 'bc\nBad_Name\n' > "$T/bad"; LIST=$T/bad run
check 'a list line that is not a package name: refused' refused
printf 'bc\nfoo; reboot\n' > "$T/bad"; LIST=$T/bad run
check 'a list line "foo; reboot": refused' refused
printf 'bc\nlinux-headers-@KERNEL@ x\n' > "$T/bad"; LIST=$T/bad run --print
check 'a bad line with --print: refused' refused
printf '# only a comment\n\n' > "$T/empty"; LIST=$T/empty run
check 'an empty list: refused' refused
run --install
check 'an unknown argument: refused' refused
run --print --print
check 'two arguments: refused' refused
LIST=$T/no-such-list run
check 'a missing list: refused' refused
st bc rc; echo 1000 > "$T/uid"; run
check 'not root (a stand-in id says uid 1000): refused, before dpkg-query or apt-get' refused
run --print
check '... --print needs no root: status 0, the list' eval '[ $s = 0 ] && [ "$(wc -l < "$T/out")" = 3 ]'
echo 0 > "$T/uid"

VERIF="python3 $REPO/tools/cloud/host/host-package-pins.py --direct STAGE/direct --lock STAGE/lock --sha256 $DS --archives STAGE/archives --check-closure"
runpinned
check 'pinned mode: status 0, the last line says pinned install complete (2 locked packages, 1 direct)' \
  eval '[ $s = 0 ] && last "host-packages: pinned install complete (2 locked packages, 1 direct)"'
check '... the verifier is the first package call, with the exact inputs' first "$VERIF"
check '... no uname and never an apt-get update' eval 'not called "^uname" && not called "^apt-get .* update"'
check '... one simulation, then the same install of exactly the two local archives' \
  eval '[ "$(apt_calls)" = "$(pinapts)" ]'
check '... --no-remove is present in both pinned apt calls' \
  eval '[ "$(grep -c "^apt-get .*--no-remove" "$T/calls")" = 2 ]'
check '... every archive argument is an absolute staged copy' \
  eval '[ "$(staged_debs_in_apt_calls)" = 4 ]'
check '... no archive argument names the caller archive directory' not apt_has "$T/archives/"
sd=$(stage_dir_of_run)
check '... the staging directory is removed on exit' \
  eval '[ -n "$sd" ] && [ ! -e "$sd" ]'
check '... only the direct pin bc is queried after the install' \
  eval 'called "^dpkg-query .*bc$" && not called "^dpkg-query .*libx"'

runpinned --print
check 'pinned --print: status 0, the verifier exact requests' \
  eval '[ $s = 0 ] && [ "$(cat "$T/out")" = "$(printf "bc:arm64=1.2\nlibx=2.3")" ]'
check '... the verifier is first, with no dpkg-query or apt-get call' \
  eval 'first "$VERIF" && not called "^dpkg-query" && not called "^apt-get"'

echo 1 > "$T/pins-status"; runpinned; rm "$T/pins-status"
check 'the verifier failing with 1: status 1, its stderr, no dpkg-query or apt-get call' \
  eval '[ $s = 1 ] && first "$VERIF" && [ "$(cat "$T/err")" = "host-package-pins: rejected" ] &&
    not called "^dpkg-query" && not called "^apt-get"'
echo 2 > "$T/pins-status"; runpinned; rm "$T/pins-status"
check 'the verifier failing with 2: status 2, its stderr, no dpkg-query or apt-get call' \
  eval '[ $s = 2 ] && first "$VERIF" && [ "$(cat "$T/err")" = "host-package-pins: rejected" ] &&
    not called "^dpkg-query" && not called "^apt-get"'

for v in HOST_PACKAGE_LOCK HOST_PACKAGE_DIRECT HOST_PACKAGE_LOCK_SHA256; do
  runpinned_without "$v"
  check "pinned mode without $v: status 2, one line naming it, before the verifier" \
    eval '[ $s = 2 ] && [ "$(wc -l < "$T/err")" -eq 1 ] && grep -q "$v" "$T/err" &&
      not called "^python3" && not called "^dpkg-query" && not called "^apt-get"'
done
runpinned_empty_archives
check 'HOST_PACKAGE_ARCHIVES set but empty: status 2, one line naming it, before the verifier' \
  eval '[ $s = 2 ] && [ "$(wc -l < "$T/err")" -eq 1 ] && grep -q HOST_PACKAGE_ARCHIVES "$T/err" &&
    not called "^python3" && not called "^dpkg-query" && not called "^apt-get"'

printf 'oldpkg\n' > "$T/sim-removes"; runpinned; rm "$T/sim-removes"
check 'a removal in the pinned simulation: status 1, before the install and before dpkg-query' \
  eval '[ $s = 1 ] && apts 1 && called "^apt-get .*--simulate" && grep -q "removals.*oldpkg" "$T/err" &&
    not called "^dpkg-query"'
printf 'oldpkg\n' > "$T/sim-purges"; runpinned; rm "$T/sim-purges"
check 'a purge in the pinned simulation: status 1, before the install and before dpkg-query' \
  eval '[ $s = 1 ] && apts 1 && called "^apt-get .*--simulate" && grep -q "removals.*oldpkg" "$T/err" &&
    not called "^dpkg-query"'

st bc ii; printf 9.9 > "$T/version/bc"; printf arm64 > "$T/arch/bc"; : > "$T/install-keeps-bc"
runpinned; rm "$T/install-keeps-bc"
check 'bc still at another version after the pinned install: status 1, one line naming it' \
  eval '[ $s = 1 ] && [ "$(wc -l < "$T/err")" -eq 1 ] && grep -q "direct pins not installed exactly: .*bc" "$T/err"'
check '... the simulation and install both ran, never an update' \
  eval '[ "$(grep -c "^apt-get" "$T/calls")" = 2 ] && not called "^apt-get .* update"'

mv "$T/archives/$DA.deb" "$T/da-real"; ln -s "$T/da-real" "$T/archives/$DA.deb"
runpinned
rm "$T/archives/$DA.deb"; mv "$T/da-real" "$T/archives/$DA.deb"
check 'a symlinked locked archive: refused before verification or apt' \
  eval '[ $s = 2 ] && grep -q "not a regular file" "$T/err" &&
    not called "^python3" && not called "^apt-get"'

st bc un; rm -f "$T/status/evilpkg"; : > "$T/swap-lock-after-verify"
runpinned
rm -f "$T/swap-lock-after-verify" "$T/archives/$EVIL.deb"
printf 'bc\tarm64\t1.2\t%s\nlibx\tall\t2.3\t%s\n' "$DA" "$DB" > "$T/pin-lock"
check 'the lock swapped after verification: the pinned install is unchanged' \
  eval '[ $s = 0 ] && [ ! -e "$T/status/evilpkg" ] && [ "$(cat "$T/version/bc" 2>/dev/null)" = 1.2 ]'
check '... the swapped digest reaches no apt call' not apt_has "$EVIL.deb"

st bc un; rm -f "$T/status/evilpkg"; : > "$T/swap-deb-after-verify"
runpinned
rm "$T/swap-deb-after-verify"
printf 'bc\tarm64\t1.2\n' > "$T/archives/$DA.deb"
check 'an archive swapped after verification: the pinned install is unchanged' \
  eval '[ $s = 0 ] && [ ! -e "$T/status/evilpkg" ] && [ "$(cat "$T/version/bc" 2>/dev/null)" = 1.2 ]'

LIST=$REPO/tools/cloud/host/host-packages.txt run --print
want='build-essential autoconf automake libtool pkg-config git python3 python3-yaml python3-packaging cmake ninja-build
  meson bison flex m4 unifdef tcsh pax libbsd-dev uuid-dev libssl-dev zlib1g-dev cpio xz-utils zstd libmd-dev 7zip
  llvm-21 clang-21 lld-21 llvm-21-dev clang-tools-21 lzfse glslang-tools python3-mako bc libelf-dev dwarves kmod rsync curl gdisk util-linux mount
  dnsmasq-base jq sqlite3 iptables dmsetup ethtool linux-headers-7.0.0-test'
check 'the shipped list: --print status 0, exactly the wanted packages' \
  eval '[ $s = 0 ] && [ "$(cat "$T/out")" = "$(printf "%s\n" $want | LC_ALL=C sort)" ]'
lines=$(grep -Ev '^[[:space:]]*(#|$)' "$REPO/tools/cloud/host/host-packages.txt")
check '... no duplicate line' eval '[ -z "$(printf "%s\n" "$lines" | sort | uniq -d)" ]'
check '... dnsmasq-base and linux-headers-@KERNEL@ each once' \
  eval '[ "$(printf "%s\n" "$lines" | grep -cx -e dnsmasq-base -e "linux-headers-@KERNEL@")" = 2 ]'
check '... llvm-21, clang-21, lld-21, llvm-21-dev and clang-tools-21 each once (vm-xnu-build.sh installs nothing)' \
  eval '[ "$(printf "%s\n" "$lines" | grep -Ecx "(llvm|clang|lld)-21|llvm-21-dev|clang-tools-21")" = 5 ]'
check 'no script line calls remove, purge, upgrade, add-apt-repository, reboot or systemctl' \
  not eval 'grep -Ev "^[[:space:]]*#" "$S" | sed "s/--no-remove//g" |
    grep -Eqw "remove|purge|upgrade|add-apt-repository|reboot|systemctl"'
check 'no run called sudo, reboot, systemctl or add-apt-repository' \
  not grep -Eq '^(sudo|reboot|systemctl|add-apt-repository)( |$)' "$T/all-calls"
finish
