#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
# tools/cloud/guest/xnu-identity on a stand-in scutil (each call a line in $T/calls) and a file for the random device,
# through its non-root test hook: the three names set in order and the first 64 bytes of stdin written, names and
# inputs refused before anything changes, a failing step named, the root check, the bytes never shown, what the source
# must not do (eval, environment read as root, tools by name), and the sudoers rule.
# shellcheck source-path=SCRIPTDIR disable=SC2016,SC2034,SC2329 # the checks are strings and functions that check runs
. "$(dirname "$0")/lib.sh"
XI="$REPO/tools/cloud/guest/xnu-identity"
RULE='@XNU_USER@ ALL=(root) NOPASSWD: /usr/local/sbin/xnu-identity'
TD=$T/td
mkdir -p "$TD"
# $T/scutil-fail-at N: the Nth call fails
stub scutil "$TD" <<'EOF'
n=$(($(wc -l < "$T/calls")))	# (BSD wc pads its count with spaces)
[ "$n" != "$(cat "$T/scutil-fail-at" 2>/dev/null)" ] || { echo "scutil: refused" >&2; exit 1; }
EOF
# fixed inputs: every byte value once ($T/all, NUL and newline among them), 63 of them, 64 printable characters
i=0; while [ $i -lt 256 ]; do printf '%b' "\\0$(printf %03o "$i")"; i=$((i + 1)); done > "$T/all"
head -c 63 "$T/all" > "$T/b63"
tail -c 64 "$T/all" > "$T/b64"
head -c 100 "$T/all" > "$T/b100"
head -c 64 "$T/all" > "$T/b100-first64"
PRINTABLE=Xq7Lm2Rv9Tz4Kw8Hb3Nc6Fd1Gs5Pj0Yh-ePuIoAaEyUiOxZnWkQtBrMlCsDvJfSg
printf %s "$PRINTABLE" > "$T/p64"
HEX=$(od -An -v -tx1 "$T/p64" | tr -d ' \n')
PAIRS=$(printf %s "${HEX:0:16}" | sed 's/../& /g; s/ $//')
ESC=$(printf %s "${HEX:0:16}" | sed 's/../\\x&/g')
{ head -c 16 "$T/b64"; head -c 32 /dev/zero; tail -c 16 "$T/b64"; } > "$T/brun"

# the script runs under the bash that runs this test (run it with macOS's /bin/bash 3.2 to test that one)
xi() {	# xi INPUT ARGS...: run it through the test hook with INPUT on stdin; $T/out, $T/err, its status in $s
  local in=$1; shift
  rm -f "$TD/random" "$T/scutil-fail-at"; : > "$T/calls"
  XNU_IDENTITY_TEST_DIR=$TD "$BASH" "$XI" "$@" < "$in" > "$T/out" 2> "$T/err"; s=$?
}
# shellcheck disable=SC2317 # ShellCheck 0.9 misses indirect calls through check.
sets_are() {	# sets_are NAME: exactly the three --set calls, in order, with NAME
  [ "$(cat "$T/calls")" = "$(printf 'scutil --set ComputerName %s\nscutil --set LocalHostName %s\nscutil --set HostName %s' "$1" "$1" "$1")" ]
}
# shellcheck disable=SC2317 # ShellCheck 0.9 misses indirect calls through check.
untouched() { [ ! -s "$T/calls" ] && [ ! -e "$TD/random" ]; }
# shellcheck disable=SC2317 # ShellCheck 0.9 misses indirect calls through check.
hidden() {	# the bytes of $T/p64 are in neither $T/out nor $T/err: as they are, as hex, as od's hex pairs, as \xHH
  ! grep -qF -e "${PRINTABLE:0:16}" -e "${PRINTABLE:40:16}" -e "${HEX:0:16}" -e "${HEX:64:16}" -e "$PAIRS" -e "$ESC" \
    "$T/out" "$T/err" &&
    ! cat "$T/out" "$T/err" | tr -d ' \t\n' | grep -qF -e "${HEX:0:16}" -e "${HEX:64:16}"	# (BSD od pads its pairs with two spaces)
}
# shellcheck disable=SC2317 # ShellCheck 0.9 misses indirect calls through check.
refused() {	# refused INPUT ARGS...: rc 2, no scutil call, nothing written
  xi "$@"
  if [ "$s" = 2 ] && untouched; then return 0; fi
  echo "  rc $s, calls: $(cat "$T/calls"), stderr: $(cat "$T/err")" >&2; return 1
}

if [ "$(/usr/bin/id -u)" = 0 ]; then
  echo "note: this run is root, so the script would ignore its test hook: the runs are skipped, the source checks kept"
else
  xi "$T/b64" child-1
  check 'a good name and 64 bytes: rc 0, ComputerName, LocalHostName, HostName set to it in that order' eval '[ $s = 0 ] && sets_are child-1'
  check '... the random device got exactly those 64 bytes' cmp -s "$T/b64" "$TD/random"
  check '... the last line on stdout' [ "$(tail -1 "$T/out")" = "xnu-identity: name=child-1 seeded=64" ]
  xi "$T/b100" child-1
  check '100 bytes on stdin: only the first 64 written' eval '[ $s = 0 ] && cmp -s "$T/b100-first64" "$TD/random" && sets_are child-1'

  check 'refused: no argument' refused "$T/b64"
  check 'refused: two arguments' refused "$T/b64" child-1 child-2
  check 'refused: an empty name' refused "$T/b64" ''
  check 'refused: -x' refused "$T/b64" -x
  check 'refused: A' refused "$T/b64" A
  check 'refused: a_b' refused "$T/b64" a_b
  check 'refused: a.b' refused "$T/b64" a.b
  check 'refused: a 64-character name' refused "$T/b64" "$(printf 'a%.0s' $(seq 64))"
  check 'refused: a-' refused "$T/b64" a-
  check 'refused: a name with a newline' refused "$T/b64" $'a\nb'
  check 'refused: a name with $(id)' refused "$T/b64" 'a$(id)'
  check 'refused: a name with a space' refused "$T/b64" 'a b'
  check 'refused: 0 (a name starts with a letter)' refused "$T/b64" 0
  check 'refused: 123' refused "$T/b64" 123
  check 'refused: 9a' refused "$T/b64" 9a
  check 'refused: 63 bytes, with the message' eval 'refused "$T/b63" child-1 && grep -q "needs 64 bytes of host randomness on stdin" "$T/err"'
  check 'refused: an empty stdin (/dev/null)' refused /dev/null child-1

  N63=$(printf 'b%.0s' $(seq 62))9
  xi "$T/b64" "$N63"
  check 'a 63-character name: accepted' eval '[ $s = 0 ] && [ ${#N63} = 63 ] && sets_are "$N63"'
  xi "$T/b64" z
  check 'a 1-character name: accepted' eval '[ $s = 0 ] && sets_are z'
  for n in a a9 a-9; do
    xi "$T/b64" "$n"
    check "the name $n: accepted" eval '[ $s = 0 ] && sets_are "$n"'
  done
  xi "$T/brun" child-1
  check '32 equal bytes in a row (od without -v would print *): all 64 written' \
    eval '[ $s = 0 ] && cmp -s "$T/brun" "$TD/random" && sets_are child-1'

  rm -f "$TD/random"; : > "$T/calls"; echo 2 > "$T/scutil-fail-at"
  XNU_IDENTITY_TEST_DIR=$TD "$BASH" "$XI" child-1 < "$T/b64" > "$T/out" 2> "$T/err"; s=$?
  check 'scutil failing on the second call: rc 1, the message names LocalHostName, HostName not set' \
    eval '[ $s = 1 ] && grep -q "LocalHostName" "$T/err" && ! grep -q -- "--set HostName" "$T/calls" && ! grep -q "seeded" "$T/out"'

  "$BASH" "$XI" child-1 < "$T/b64" > "$T/out" 2> "$T/err"; s=$?
  check 'a normal user without XNU_IDENTITY_TEST_DIR: rc 77, sudo -n named' eval '[ $s = 77 ] && grep -q "sudo -n" "$T/err"'

  xi "$T/p64" child-1
  check 'the 64 bytes (printable here) appear nowhere in stdout or stderr, neither as they are nor as hex' \
    eval '[ $s = 0 ] && cmp -s "$T/p64" "$TD/random" && hidden'

  # bash takes an EUID from the environment instead of its own: the script must refuse one
  for e in 0 "$(/usr/bin/id -u)"; do
    rm -f "$TD/random"; : > "$T/calls"
    env EUID="$e" XNU_IDENTITY_TEST_DIR="$TD" "$BASH" "$XI" child-1 < "$T/b64" > "$T/out" 2> "$T/err"; s=$?
    check "EUID=$e in the environment: rc 77, nothing changed" eval '[ $s = 77 ] && untouched'
  done

  # no free file descriptor: the normal result, or a refusal that ran no scutil and wrote nothing
  TDM=$T/tdm
  mkdir -p "$TDM"
  stub scutil "$TDM" <<'EOF'
mkdir "$T/scutil-ran"
EOF
  for lim in 3 4; do
    rm -rf "$TDM/random" "$T/scutil-ran"
    ( ulimit -n "$lim"; XNU_IDENTITY_TEST_DIR=$TDM exec "$BASH" "$XI" child-1 ) < "$T/b64" > "$T/out" 2> "$T/err"; s=$?
    check "ulimit -n $lim: the normal result, or a refusal with no scutil run and nothing written" \
      eval '{ [ $s = 0 ] && cmp -s "$T/b64" "$TDM/random" && [ -d "$T/scutil-ran" ]; } ||
        { [ $s != 0 ] && [ ! -e "$T/scutil-ran" ] && [ ! -e "$TDM/random" ]; }'
  done

  # run by its #! line, so its own bash options count (BASH_ENV would be read, SHELLOPTS=xtrace would trace the bytes)
  printf ': > %q\n' "$T/bashenv-ran" > "$T/bashenv"
  rm -f "$TD/random"; : > "$T/calls"
  env BASH_ENV="$T/bashenv" SHELLOPTS=xtrace XNU_IDENTITY_TEST_DIR="$TD" "$XI" child-1 \
    < "$T/p64" > "$T/out" 2> "$T/err"; s=$?
  check 'BASH_ENV and SHELLOPTS=xtrace in the environment: BASH_ENV not read, no trace, the bytes nowhere' \
    eval '[ $s = 0 ] && [ ! -e "$T/bashenv-ran" ] && ! grep -q "^+" "$T/err" && hidden'

  if SHELL=$BASH script -qec true /dev/null < /dev/null > /dev/null 2>&1; then
    rm -f "$TD/random"; : > "$T/calls"
    printf '%s\n' "$PRINTABLE" > "$T/p64nl"	# 64 bytes the terminal would pass on, were they read
    SHELL=$BASH script -qec "$(printf 'XNU_IDENTITY_TEST_DIR=%q %q %q child-1' "$TD" "$BASH" "$XI")" /dev/null \
      < "$T/p64nl" > "$T/out" 2>&1; s=$?
    check 'stdin a terminal (util-linux script) with 64 bytes typed: rc 2, nothing changed' eval '[ $s = 2 ] && untouched'
  else
    echo "note: no util-linux script -qec: the terminal check is skipped"
  fi
fi

# ---- the source
code=$(sed -e 's/^[[:space:]]*#.*//' -e 's/[[:space:]]#[[:space:]].*//' "$XI")
check 'the source has no eval' not grep -qw eval <<< "$code"
BRANCH='if [ "$EUID" != 0 ]; then'
hook=$(printf '%s\n' "$code" | awk -v b="$BRANCH" '$0 == b { inside = 1; next } inside && /^fi$/ { inside = 0 } inside')
before=$(printf '%s\n' "$code" | awk -v b="$BRANCH" '$0 == b { exit } { print }')
cat > "$T/root-lines" <<'EOF'
uid_re='^(0|[1-9][0-9]*)$'
: 2>/dev/null || die 77 "cannot open /dev/null, so cannot tell who runs it"
if unset EUID 2>/dev/null; then die 77 "EUID is set in the environment: run it through sudo -n"; fi
[[ $EUID =~ $uid_re ]] || die 77 "cannot tell the user id"
EOF
check 'the root decision is bash'"'"'s own EUID: the redirect opens, an EUID from the environment refused, a number' \
  eval 'grep -qxF "$BRANCH" <<< "$code" &&
    [ "$(grep -xF -f "$T/root-lines" <<< "$before")" = "$(cat "$T/root-lines")" ]'
check '... and no command substitution, backquote or id decides it' \
  eval '[ -n "$before" ] && not grep -qE "\\\$\(|\`|/usr/bin/id|(^|[^[:alnum:]_])id " <<< "$before"'
check 'XNU_IDENTITY_TEST_DIR is read only inside the branch for a non-root user' \
  eval '[ -n "$hook" ] && [ "$(grep -c XNU_IDENTITY_TEST_DIR <<< "$code")" = "$(grep -c XNU_IDENTITY_TEST_DIR <<< "$hook")" ]'
outside=$(printf '%s\n' "$code" | awk -v b="$BRANCH" '$0 == b { inside = 1; next }
  inside && /^fi$/ { inside = 0; next } !inside' | sed -E 's/(die [0-9]+|echo) "[^"]*"//')
check 'every external tool outside the hook is an absolute path (and scutil, the device, PATH are fixed)' \
  eval 'not grep -En "(^|[^/[:alnum:]_.-])(id|od|head|tail|wc|scutil|cat|dd|tee|tr|sed|awk|grep|cp|mv|rm|mktemp|env|hostname|sysctl)([[:space:]]|\)|$)" <<< "$outside" &&
    grep -qx "SCUTIL=/usr/sbin/scutil" <<< "$outside" && grep -qx "RANDOM_DEV=/dev/random" <<< "$outside" &&
    grep -qx "PATH=/usr/bin:/bin:/usr/sbin:/sbin" <<< "$outside"'

# ---- the sudoers rule
SU="$REPO/tools/cloud/guest/xnu-identity.sudoers"
check 'the sudoers file: one non-comment line, the rule' [ "$(grep -v -e '^#' -e '^[[:space:]]*$' "$SU")" = "$RULE" ]
VISUDO=$(command -v visudo || { [ -x /usr/sbin/visudo ] && echo /usr/sbin/visudo; } || true)
if [ -n "$VISUDO" ]; then
  sed 's/@XNU_USER@/runner/' "$SU" > "$T/sudoers"
  check "visudo -cf accepts it for user runner ($VISUDO)" eval '"$VISUDO" -cf "$T/sudoers" > /dev/null'
else
  echo "note: visudo is not installed: the visudo -cf check is skipped"
fi
check 'shellcheck on the script and this test (when installed)' \
  eval '! command -v shellcheck >/dev/null || shellcheck -x "$XI" "$REPO/tests/scripts/xnu-identity.test.sh"'
finish
