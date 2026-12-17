#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/host-llvm-repo.sh with $APT_ETC at $T/apt and $OS_RELEASE at $T/os-release (noble unless a test says
# otherwise). apt-cache is a stand-in: `policy llvm-21` shows a candidate while $T/candidate exists, "Candidate: (none)"
# otherwise ("Unable to locate package" while $T/unknown exists). curl is a stand-in that writes the text of $T/served
# to its -o file, or fails with status 22 while $T/curl-fails exists. gpg is a stand-in that prints, for a key file
# holding the text NAME, the colon listing $T/gpg/NAME: good (the pinned key with its subkey), wrong (another
# fingerprint), two (the pinned key and another), twolast (another key and then the pinned one), sub (another primary key
# whose subkey has the pinned fingerprint). $APT_LISTS is $T/lists, empty or as a half-done first apt-get update leaves
# it: the script must decide alike. id is a stand-in: `id -u` prints 0, or 1000 while $T/not-root exists. apt-get is a
# stand-in for `apt-get ... update` (status 99 for anything else): it fails with status 100 while $T/apt-fails holds
# "always" or a count above 0 (counted down), and otherwise creates $T/candidate when $T/candidate-after-update exists.
# A run with $T/path as PATH (`without TOOL`) has every command of PATH but TOOL.
. "$(dirname "$0")/lib.sh"
S=$REPO/tools/cloud/host/host-llvm-repo.sh
A=$T/apt
FPR=6084F3CF814B57C1CF12EFD515CF4D18AF4F7421
OTHER=0123456789ABCDEF0123456789ABCDEF01234567
SUBK=56E1477F57BAB5ECF37818045B3D8846AF9463CE
mkdir -p "$A/sources.list.d" "$T/gpg"
pub() { printf 'pub:-:4096:1:%s:1362990124:::-:::scESC::::::23::0:\nfpr:::::::::%s:\n' "${1: -16}" "$1"; }
sub() { printf 'sub:-:4096:1:%s:1362990124::::::e::::::23:\nfpr:::::::::%s:\n' "${1: -16}" "$1"; }
{ pub $FPR; echo 'uid:-::::1771538747::0::LLVM packages <llvm@example.com>::::::::::0:'; sub $SUBK; } > "$T/gpg/good"
{ pub $OTHER; sub $SUBK; } > "$T/gpg/wrong"
{ pub $FPR; sub $SUBK; pub $OTHER; } > "$T/gpg/two"
{ pub $OTHER; sub $SUBK; pub $FPR; sub $SUBK; } > "$T/gpg/twolast"
{ pub $OTHER; sub $FPR; } > "$T/gpg/sub"
stub apt-cache <<'EOF2'
[ "$*" = "policy llvm-21" ] || exit 100
[ ! -e "$T/unknown" ] || { echo 'N: Unable to locate package llvm-21' >&2; exit 0; }
c='(none)'; [ ! -e "$T/candidate" ] || c=1:21.1.8-6ubuntu1
printf 'llvm-21:\n  Installed: (none)\n  Candidate: %s\n  Version table:\n' "$c"
EOF2
stub curl <<'EOF2'
[ ! -e "$T/curl-fails" ] || exit 22
while [ $# -gt 0 ]; do [ "$1" = -o ] && o=$2; shift; done
cat "$T/served" > "$o"
EOF2
stub gpg <<'EOF2'
for f; do :; done
cat "$T/gpg/$(cat "$f")"
EOF2
stub apt-get <<'EOF2'
echo "env DEBIAN_FRONTEND=$DEBIAN_FRONTEND" >> "$T/calls"
[ "${*: -1}" = update ] || exit 99
if [ -e "$T/apt-fails" ]; then
  n=$(cat "$T/apt-fails"); [ "$n" != always ] || exit 100
  [ "$n" = 0 ] || { echo $((n - 1)) > "$T/apt-fails"; exit 100; }
fi
[ ! -e "$T/candidate-after-update" ] || : > "$T/candidate"
EOF2
stub id <<'EOF2'
[ "$*" = -u ] || exit 1
if [ -e "$T/not-root" ]; then echo 1000; else echo 0; fi
EOF2
URL=https://apt.llvm.org/llvm-snapshot.gpg.key
mkdir -p "$T/lists"
run() {
  : > "$T/calls"
  APT_ETC=$A APT_LISTS=$T/lists APT_RETRY_SLEEP=0 OS_RELEASE=$T/os-release /bin/bash "$S" "$@" > "$T/out" 2> "$T/err"
  s=$?
}
files() { [ "$(cd "$A" && find . -type f | LC_ALL=C sort | tr '\n' ' ')" = "$1" ]; }
last() { [ "$(tail -n 1 "$T/out")" = "$1" ]; }
without() {	# without TOOL: $T/path holds every command of PATH but TOOL
  local d f; rm -rf "$T/path"; mkdir "$T/path"
  IFS=: read -ra dirs <<< "$PATH"
  for d in "${dirs[@]}"; do
    for f in "$d"/*; do
      [ "${f##*/}" != "$1" ] && [ -f "$f" ] && [ -x "$f" ] && [ ! -e "$T/path/${f##*/}" ] || continue
      ln -s "$f" "$T/path/${f##*/}"
    done
  done
}
refused() {	# refused STATUS: that status, one line on stderr, no file written under $APT_ETC
  [ $s = "$1" ] && [ "$(wc -l < "$T/err")" -eq 1 ] && files ''
}
printf 'NAME="Ubuntu"\nVERSION_CODENAME=noble\nUBUNTU_CODENAME=noble\n' > "$T/os-release"
echo good > "$T/served"

: > "$T/candidate"; run; rm "$T/candidate"
check 'llvm-21 has a candidate (Ubuntu 26.04): status 0, unchanged (llvm-21 is in the archive)' \
  eval '[ $s = 0 ] && last "host-llvm-repo: unchanged (llvm-21 is in the archive)"'
check '... no file written, no curl, gpg, apt-get or id call' eval 'files "" && not called "^(curl|gpg|apt-get|id) "'
for t in gpg curl; do without $t; : > "$T/candidate"; PATH=$T/path run; rm "$T/candidate"
  check "... also with no $t on PATH" eval '[ $s = 0 ] && last "host-llvm-repo: unchanged (llvm-21 is in the archive)"'
done

run
check 'no candidate before and after apt-get update (Ubuntu 24.04): status 0, the last line says added' \
  eval '[ $s = 0 ] && grep -q "^host-llvm-repo: added apt.llvm.org.s repository for noble" "$T/out"'
check '... exactly the two files' files './keyrings/apt.llvm.org.asc ./sources.list.d/llvm21.list '
check '... the key is the fetched file, mode 0644' \
  eval '[ "$(cat "$A/keyrings/apt.llvm.org.asc")" = good ] && [ "$(stat -c %a "$A/keyrings/apt.llvm.org.asc")" = 644 ]'
check '... the list is the one line for noble, signed by that key, mode 0644' \
  eval '[ "$(cat "$A/sources.list.d/llvm21.list")" = "deb [signed-by=/etc/apt/keyrings/apt.llvm.org.asc] https://apt.llvm.org/noble/ llvm-toolchain-noble-21 main" ] &&
    [ "$(wc -l < "$A/sources.list.d/llvm21.list")" = 1 ] && [ "$(stat -c %a "$A/sources.list.d/llvm21.list")" = 644 ]'
check '... curl called once, https only, TLS 1.2 or later, no .curlrc' \
  eval '[ "$(grep -c "^curl " "$T/calls")" = 1 ] && called "^curl -q -fsSL --proto =https --tlsv1.2 -o [^ ]+ $URL$"'
check '... gpg lists the key in a homedir of its own' called '^gpg --homedir [^ ]+ --batch --show-keys --with-colons '
check '... exactly one apt-get call: update' \
  eval '[ "$(grep -c "^apt-get " "$T/calls")" = 1 ] && called "^apt-get .*update$"'

run
check 'a rerun with both files in place: status 0, unchanged, no curl call, the files as they were' \
  eval '[ $s = 0 ] && last "host-llvm-repo: unchanged (apt.llvm.org'"'"'s repository for noble is in $A/sources.list.d/llvm21.list)" &&
    not called "^curl " && files "./keyrings/apt.llvm.org.asc ./sources.list.d/llvm21.list " &&
    [ "$(cat "$A/keyrings/apt.llvm.org.asc")" = good ]'
rm "$A/sources.list.d/llvm21.list"; run
check '... with the list gone: status 0, both files written again' \
  eval '[ $s = 0 ] && called "^curl " && files "./keyrings/apt.llvm.org.asc ./sources.list.d/llvm21.list "'
rm -r "$A/keyrings" "$A/sources.list.d"/*

: > "$T/unknown"; run; rm "$T/unknown"
check 'apt-cache does not know llvm-21 at all: the repository is added' \
  eval '[ $s = 0 ] && files "./keyrings/apt.llvm.org.asc ./sources.list.d/llvm21.list "'
rm -r "$A/keyrings" "$A/sources.list.d"/*

for l in empty security; do
  rm -f "$T"/lists/*
  [ $l = empty ] || for c in main universe; do
    : > "$T/lists/ports.ubuntu.com_ubuntu-ports_dists_resolute-security_${c}_binary-arm64_Packages"; done
  : > "$T/candidate-after-update"; run; rm "$T/candidate-after-update" "$T/candidate"
  check "lists folder $l, no candidate, then one after apt-get update (a fresh 26.04 server): status 0, unchanged" \
    eval '[ $s = 0 ] && last "host-llvm-repo: unchanged (llvm-21 is in the archive)"'
  check '... exactly one apt-get call: update, noninteractive, waiting for the dpkg lock' \
    eval '[ "$(grep -c "^apt-get " "$T/calls")" = 1 ] && called "^apt-get -o DPkg::Lock::Timeout=1200 -y -q update$" &&
      called "^env DEBIAN_FRONTEND=noninteractive$"'
  check '... no curl or gpg call, nothing written' eval 'files "" && not called "^(curl|gpg) "'
done
echo 2 > "$T/apt-fails"; : > "$T/candidate-after-update"; run; rm "$T/apt-fails" "$T/candidate-after-update" "$T/candidate"
check 'apt-get update failing twice, then passing: two retry lines, three calls, then unchanged' \
  eval '[ $s = 0 ] && [ "$(grep -c "^host-llvm-repo: apt-get update failed (status 100), retry [12] of 29 in 0 s$" "$T/err")" = 2 ] &&
    [ "$(wc -l < "$T/err")" = 2 ] && [ "$(grep -c "^apt-get " "$T/calls")" = 3 ] &&
    last "host-llvm-repo: unchanged (llvm-21 is in the archive)"'
echo always > "$T/apt-fails"; run; rm "$T/apt-fails"
check 'apt-get update failing every time: its status 100 after 30 tries, the last line says so, nothing written, no curl' \
  eval '[ $s = 100 ] && [ "$(grep -c "^apt-get " "$T/calls")" = 30 ] &&
    [ "$(tail -n 1 "$T/err")" = "host-llvm-repo: apt-get update failed (status 100); nothing written" ] &&
    files "" && not called "^curl "'
: > "$T/not-root"; run; rm "$T/not-root"
check 'not root, no candidate: refused, status 2, the one line, no apt-get or curl call' \
  eval '[ $s = 2 ] && [ "$(cat "$T/err")" = "host-llvm-repo: not root: cannot update the package lists" ] &&
    files "" && not called "^(apt-get|curl) "'

for t in gpg curl; do without $t; PATH=$T/path run
  check "no $t on PATH, llvm-21 not in the archive: refused, status 2, one line naming $t, no curl call" \
    eval 'refused 2 && grep -q "^host-llvm-repo: $t is not on PATH" "$T/err" && not called "^curl "'
done

for k in wrong two twolast sub; do
  echo $k > "$T/served"; run
  case $k in wrong) w='a key of another fingerprint';; two) w='two primary keys, the pinned one first';;
    twolast) w='two primary keys, the pinned one second';;
    sub) w='the pinned fingerprint only on a subkey';; esac
  check "$w: refused, status 1, one line naming the fingerprint, nothing written" \
    eval 'refused 1 && grep -q "$FPR" "$T/err"'
done
echo good > "$T/served"
: > "$T/curl-fails"; run; rm "$T/curl-fails"
check 'curl failing: refused, status 1, one line naming the URL, nothing written, no gpg call' \
  eval 'refused 1 && grep -q "could not fetch $URL" "$T/err" && not called "^gpg "'

for o in 'VERSION_CODENAME=Noble' 'VERSION_CODENAME=' 'VERSION_CODENAME=noble/../x' 'NAME="Ubuntu"'; do
  printf '%s\n' "$o" > "$T/os-release"; run
  check "os-release with $o: refused, status 2, nothing written, no curl call" eval 'refused 2 && not called "^curl "'
done
rm "$T/os-release"; run
check 'no os-release: refused, status 2' eval 'refused 2 && not called "^curl "'
printf 'VERSION_CODENAME=noble\n' > "$T/os-release"
run noble
check 'an argument: refused, status 2' eval 'refused 2 && not called "^(apt-cache|curl) "'
check 'no script line calls apt-key or wget, and apt-get only for update' \
  eval '! grep -Ev "^[[:space:]]*#" "$S" | grep -Eqw "apt-key|wget" &&
    [ "$(grep -Ev "^[[:space:]]*#" "$S" | grep -Ew "apt-get" | grep -Evc "apt-get (-o [^ ]+ )?-y -q update|apt-get update failed")" = 0 ]'
finish
