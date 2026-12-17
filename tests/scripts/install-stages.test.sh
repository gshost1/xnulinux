#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/install-stages.sh with STAGES_PREFIX $T/p, so the state directory is $T/p/var/lib/xnu-stages and the
# unit $T/p/etc/systemd/system/xnu-stages.service. systemctl, shutdown and chown only write down how they were called;
# shutdown also writes down how many files there were under $T/p when it was called, and returns $FAKE_SHUTDOWN
# (default 0); systemctl returns 5 when its first argument is $FAKE_SYSTEMCTL_FAIL; id says uid 0 ($FAKE_UID when set)
# and knows only the user lin (any user when $FAKE_ANY_USER is set); stat -c %u says 0 ($FAKE_OWNER when set, 1000 for
# the file $FAKE_OTHER), so the ownership checks run without root; date +%s says $FAKE_NOW when set.
. "$(dirname "$0")/lib.sh"
S=$REPO/tools/cloud/host/install-stages.sh
P=$T/p ST=$T/p/var/lib/xnu-stages LIB=$T/p/usr/local/lib/xnu-stages UNIT=$T/p/etc/systemd/system/xnu-stages.service
export STAGES_PREFIX=$P
stub chown < /dev/null
stub shutdown <<'EOF'
echo "shutdown saw $(find "$T/p" -type f | wc -l | tr -d ' ') files" >> "$T/calls"
exit "${FAKE_SHUTDOWN:-0}"
EOF
stub systemctl <<'EOF'
[ "$1" != "${FAKE_SYSTEMCTL_FAIL:-}" ] || exit 5
EOF
stub id <<'EOF'
[ -z "${FAKE_ANY_USER:-}" ] || [ $# != 2 ] || { echo 1000; exit; }
case $* in -u) echo "${FAKE_UID:-0}";; "-u lin") echo 1000;; *) echo "id: '$2': no such user" >&2; exit 1;; esac
EOF
stub stat <<'EOF'
[ "$1" = -c ] && [ "$2" = %u ] && [ $# = 3 ] && [ "$3" = "${FAKE_OTHER:-}" ] && { echo 1000; exit; }
[ "$1" = -c ] && [ "$2" = %u ] && [ $# = 3 ] && { echo "${FAKE_OWNER:-0}"; exit; }
exec /usr/bin/stat "$@"
EOF
stub date <<'EOF'
[ -n "${FAKE_NOW:-}" ] && [ "$*" = +%s ] && { echo "$FAKE_NOW"; exit; }
exec /bin/date "$@"
EOF
printf 'a - make all\nb root,reboot make install\n' > "$T/stages"
fresh() { rm -rf "$P"; mkdir -p "$P/var/lib" "$P/usr/local/lib" "$P/etc/systemd/system"; }
run() {
  : > "$T/calls"; PATH=${RUNPATH:-$PATH} /bin/bash "$S" "$@" > "$T/out" 2> "$T/err" <<< leaked; s=$?
  find "$P" -name '.*' >> "$T/leftover"
}
go() { run "$T/stages" lin 90 "$@"; }
last() { [ "$(tail -n 1 "$T/out")" = "$1" ]; }
one() { [ "$(wc -l < "$T/err")" -eq 1 ] && [ ! -s "$T/out" ]; }
sd() { [ "$(grep '^shutdown -' "$T/calls" | paste -sd'|' -)" = "$1" ]; }	# sd 'shutdown -P +N': the one shutdown call
sc() { [ "$(grep '^systemctl' "$T/calls" | paste -sd'|' -)" = "$1" ]; }	# sc 'CALL|CALL...': the systemctl calls
files() { find "$P" | sort; }
inodes() { /usr/bin/stat -c %i "$ST/deadline" "$ST/stages" "$UNIT" "$LIB/run-stages.sh" | paste -sd' ' -; }
mode() { [ "$(/usr/bin/stat -c %a "$1")" = "$2" ]; }
SC='systemctl daemon-reload|systemctl enable xnu-stages.service|systemctl start --no-block xnu-stages.service'
: > "$T/leftover"

fresh; t0=$(date +%s); go; t1=$(date +%s); d=$(cat "$ST/deadline")
check 'a first install: status 0, the last line says started with the deadline' \
  last "install-stages: started (deadline $d; journalctl -u xnu-stages -f)"
check '... status 0' eval '[ $s = 0 ]'
check '... shutdown -P +90 armed once, when no file existed yet, before any chown or systemctl' \
  eval 'sd "shutdown -P +90" && [ "$(grep -E "^(shutdown|chown|systemctl)" "$T/calls" | head -n 2 | paste -sd"|" -)" = "shutdown -P +90|shutdown saw 0 files" ]'
check '... deadline one line, now + 90 minutes' \
  eval '[ "$(wc -l < "$ST/deadline")" = 1 ] && [ "$d" -ge $((t0 + 5400)) ] && [ "$d" -le $((t1 + 5400)) ]'
check '... stages a copy of STAGES_FILE, mode 644' eval 'cmp -s "$T/stages" "$ST/stages" && mode "$ST/stages" 644'
check '... the runner a copy of run-stages.sh, mode 755' \
  eval 'cmp -s "$REPO/tools/cloud/host/run-stages.sh" "$LIB/run-stages.sh" && mode "$LIB/run-stages.sh" 755'
check '... the unit and deadline mode 644, both directories 755' \
  eval 'mode "$UNIT" 644 && mode "$ST/deadline" 644 && mode "$ST" 755 && mode "$LIB" 755'
check '... every file written given to root' \
  eval '[ "$(grep -c "^chown 0:0 .*/\.\(deadline\|stages\|run-stages\.sh\|xnu-stages\.service\)\.[A-Za-z0-9]\{6\}$" "$T/calls")" = 4 ]'
check '... daemon-reload, enable, start --no-block, in that order' sc "$SC"
cat > "$T/unit" <<'EOF'
[Unit]
Description=xnulinux build stages
Wants=network-online.target systemd-logind.service
After=network-online.target systemd-logind.service dbus.service

[Service]
Type=exec
ExecStart=/usr/local/lib/xnu-stages/run-stages.sh /var/lib/xnu-stages/stages /var/lib/xnu-stages lin

[Install]
WantedBy=multi-user.target
EOF
check '... the unit file text, real paths and the user, no prefix, after systemd-logind' cmp -s "$T/unit" "$UNIT"
check '... the prefix appears nowhere in the unit' not grep -qF "$P" "$UNIT"
if command -v systemd-analyze > /dev/null; then
  mkdir "$T/sa"; cp "$UNIT" "$T/sa/"
  systemd-analyze verify "$T/sa/xnu-stages.service" > "$T/sa/out" 2>&1
  check '... systemd-analyze verify: no complaint other than the missing runner' \
    eval '! grep -v "^$" "$T/sa/out" | grep -qvF "xnu-stages.service: Command /usr/local/lib/xnu-stages/run-stages.sh is not executable"'
fi

export FAKE_NOW=1000000000
fresh; go
check 'an install at 1000000000: deadline 1000005400, shutdown -P +90' \
  eval '[ $s = 0 ] && [ "$(cat "$ST/deadline")" = 1000005400 ] && sd "shutdown -P +90"'
cp "$ST/deadline" "$T/deadline"; i=$(inodes)
FAKE_NOW=1000000061 go
check 'a rerun 61 seconds later: status 0, shutdown -P +89 (the minutes left, rounded up)' eval '[ $s = 0 ] && sd "shutdown -P +89"'
check '... deadline kept byte for byte' cmp -s "$T/deadline" "$ST/deadline"
check '... no file written again (same inodes, nothing given to root)' eval '[ "$(inodes)" = "$i" ] && not called "^chown"'
check '... systemctl called as before' sc "$SC"
check '... the last line says started with the same deadline' \
  last 'install-stages: started (deadline 1000005400; journalctl -u xnu-stages -f)'
{ cat "$REPO/tools/cloud/host/run-stages.sh"; echo '# changed'; } > "$T/runner2"
RUN_STAGES=$T/runner2 FAKE_NOW=1000000061 go
check 'a rerun with another runner: status 0, the runner copy replaced, the other files left' \
  eval '[ $s = 0 ] && cmp -s "$T/runner2" "$LIB/run-stages.sh" && mode "$LIB/run-stages.sh" 755 &&
    [ "$(inodes | cut -d" " -f1-3)" = "$(echo "$i" | cut -d" " -f1-3)" ]'
i=$(inodes)
FAKE_NOW=1000005400 go
check 'a rerun at the deadline: status 1, shutdown -P +1, one line, no systemctl, nothing written' \
  eval '[ $s = 1 ] && sd "shutdown -P +1" && one && sc "" && [ "$(inodes)" = "$i" ] && cmp -s "$T/deadline" "$ST/deadline"'
FAKE_NOW=1000009999 go
check 'a rerun after the deadline: status 1, shutdown -P +1' eval '[ $s = 1 ] && sd "shutdown -P +1" && one'
echo soon > "$ST/deadline"; i=$(inodes); go
check 'a deadline not digits: status 1, shutdown -P +90 armed, one line, nothing written, no systemctl' \
  eval '[ $s = 1 ] && sd "shutdown -P +90" && one && [ "$(inodes)" = "$i" ] && [ "$(cat "$ST/deadline")" = soon ] && sc ""'
echo 1000043260 > "$ST/deadline"; go
check 'a deadline 721 minutes ahead: status 1, shutdown -P +90 armed' eval '[ $s = 1 ] && sd "shutdown -P +90" && one'
echo 0001000003600 > "$ST/deadline"; i=$(inodes); go
check 'a deadline of 13 digits, 60 minutes ahead as a number: status 1, shutdown -P +90, nothing written' \
  eval '[ $s = 1 ] && sd "shutdown -P +90" && one && [ "$(inodes)" = "$i" ] && sc ""'
unset FAKE_NOW

fresh; go; i=$(inodes); printf 'a - make other\n' > "$T/stages2"; run "$T/stages2" lin 90
check 'another stage list over an installed one: status 1, the line says so' \
  eval '[ $s = 1 ] && one && grep -qxF "install-stages: the installed stage list differs: remove $ST/stages to replace it" "$T/err"'
check '... armed, the installed list and every file left alone, no systemctl' \
  eval 'sd "shutdown -P +90" && cmp -s "$T/stages" "$ST/stages" && [ "$(inodes)" = "$i" ] && sc ""'
rm "$ST/deadline"; run "$T/stages2" lin 90
check '... with no deadline: refused the same, and no deadline written' eval '[ $s = 1 ] && [ ! -e "$ST/deadline" ]'

fresh; go; i=$(inodes)
for f in "$ST/stages" "$LIB/run-stages.sh" "$UNIT"; do
  n=${f##*/}; mkdir -p "$T/planted"; cp "$f" "$T/planted/$n"; chmod 0600 "$T/planted/$n"; cp "$T/planted/$n" "$T/planted/$n.ref"
  o=$(/usr/bin/stat -c '%i %a' "$T/planted/$n"); m=$(/usr/bin/stat -c %a "$f")
  rm "$f"; ln -s "$T/planted/$n" "$f"; go
  check "$n a symlink to a file with the same content: status 0, replaced by a regular file with mode $m" \
    eval '[ $s = 0 ] && [ -f "$f" ] && [ ! -L "$f" ] && mode "$f" "$m" && cmp -s "$T/planted/$n.ref" "$f"'
  check '... the file it pointed to untouched' \
    eval '[ "$(/usr/bin/stat -c "%i %a" "$T/planted/$n")" = "$o" ] && cmp -s "$T/planted/$n.ref" "$T/planted/$n"'
  i=$(/usr/bin/stat -c %i "$f"); chmod 0600 "$f"; go
  check "... the same content with mode 600: rewritten with mode $m" \
    eval '[ $s = 0 ] && mode "$f" "$m" && [ "$(/usr/bin/stat -c %i "$f")" != "$i" ]'
  i=$(/usr/bin/stat -c %i "$f"); FAKE_OTHER=$f go
  check '... the same content and mode, owned by another user: rewritten and given to root' \
    eval '[ $s = 0 ] && [ "$(/usr/bin/stat -c %i "$f")" != "$i" ] && called "^chown 0:0 .*/\.$n\.[A-Za-z0-9]{6}$"'
done
i=$(inodes); go
check 'a rerun after those: no file written again (same inodes, nothing given to root)' \
  eval '[ $s = 0 ] && [ "$(inodes)" = "$i" ] && not called "^chown"'
for f in "$LIB/run-stages.sh" "$UNIT"; do
  rm "$f"; mkdir "$f"; go
  check "${f##*/} a directory: status 1, the line says so, no systemctl" \
    eval '[ $s = 1 ] && one && grep -qxF "install-stages: $f is a directory" "$T/err" && sc ""'
  rmdir "$f"; go
done
rm "$ST/stages"; mkdir "$ST/stages"; go
check 'stages a directory: status 1, the line says so, no systemctl' \
  eval '[ $s = 1 ] && one && grep -qxF "install-stages: $ST/stages is a directory" "$T/err" && sc ""'

fresh; printf 'a - make all
A - make other
' > "$T/badstages"; b=$(files); run "$T/badstages" lin 90
check 'a stage list the runner refuses: status 2, no shutdown, nothing created' \
  eval '[ $s = 2 ] && not called "^shutdown" && [ "$(files)" = "$b" ] && [ ! -s "$T/out" ]'
check '... the runner'"'"'s line, then the installer'"'"'s' \
  eval '[ "$(cat "$T/err")" = "run-stages: $T/badstages:2: bad stage name A
install-stages: the stage list is refused" ]'

fresh; go --no-start; d=$(cat "$ST/deadline")
check '--no-start: status 0, daemon-reload and enable, no start' \
  eval '[ $s = 0 ] && sc "systemctl daemon-reload|systemctl enable xnu-stages.service"'
check '... the last line says installed, not started' last "install-stages: installed, not started (deadline $d)"

fresh; b=$(files); FAKE_SHUTDOWN=4 go
check 'a failing shutdown: its status, nothing written, no systemctl' eval '[ $s = 4 ] && [ "$(files)" = "$b" ] && sc ""'
fresh; FAKE_SYSTEMCTL_FAIL=daemon-reload go
check 'a failing daemon-reload: its status, no enable or start' eval '[ $s = 5 ] && sc "systemctl daemon-reload"'
fresh; FAKE_SYSTEMCTL_FAIL=start go
check 'a failing start: its status' eval '[ $s = 5 ] && sc "$SC"'

fresh; mkdir "$T/elsewhere"; ln -s "$T/elsewhere" "$ST"; go
check 'the state directory a symlink: status 1, one line, armed, nothing written there, no systemctl' \
  eval '[ $s = 1 ] && one && sd "shutdown -P +90" && [ -z "$(ls -A "$T/elsewhere")" ] && sc ""'
fresh; : > "$ST"; go
check 'the state directory a file: status 1' eval '[ $s = 1 ] && one'
fresh; mkdir -p "$T/elsewhere2"; ln -s "$T/elsewhere2" "$LIB"; go
check 'the runner directory a symlink: status 1, nothing written there' \
  eval '[ $s = 1 ] && one && [ -z "$(ls -A "$T/elsewhere2")" ] && sc ""'
fresh; FAKE_OWNER=1000 go
check 'a directory not owned by root: status 1' eval '[ $s = 1 ] && one && sc ""'
fresh; mkdir -m 0700 "$ST"; go
check 'a state directory with mode 700: set to 755' eval '[ $s = 0 ] && mode "$ST" 755'

refused() {	# refused ARGUMENTS...: status 2, one line on stderr, no shutdown, nothing created under $T/p
  local b; b=$(files); run "$@"
  [ $s = 2 ] && one && not called '^shutdown' && [ "$(files)" = "$b" ]
}
only() {	# only NAME: a directory for PATH with the commands the installer uses, NAME left out
  local c; rm -rf "$T/only"; mkdir "$T/only"
  for c in id stat date mktemp cat cmp chown chmod mv rm mkdir dirname basename systemctl shutdown; do
    [ $c = "$1" ] || ln -s "$(command -v $c)" "$T/only/$c"
  done
}
fresh
check 'no argument: refused' refused
check 'two arguments: refused' refused "$T/stages" lin
check 'a fourth argument other than --no-start: refused' refused "$T/stages" lin 90 --start
check 'five arguments: refused' refused "$T/stages" lin 90 --no-start x
export FAKE_UID=1000; check 'not root: refused' refused "$T/stages" lin 90; unset FAKE_UID
check 'no stages file: refused' refused "$T/none" lin 90
check 'a directory for the stages file: refused' refused "$HOME" lin 90
check 'a user name with a capital: refused' refused "$T/stages" Lin 90
check 'a user name starting with a digit: refused' refused "$T/stages" 1lin 90
check 'an unknown user: refused' refused "$T/stages" nobody2 90
export FAKE_ANY_USER=1
check 'the id stand-in accepting any user' eval 'id -u "a b" > /dev/null && id -u -x > /dev/null'
nouser() {	# nouser NAME: refused, nothing armed or created, the one message naming NAME
  local b; b=$(files); run "$T/stages" "$1" 90
  [ $s = 2 ] && not called '^shutdown' && [ "$(files)" = "$b" ] && [ "$(cat "$T/err")" = "install-stages: no user $1" ]
}
for u in 'a b' -x 'a%b' $'a\nb'; do check "the user name $(printf %q "$u"), which id accepts: refused" nouser "$u"; done
unset FAKE_ANY_USER
for m in 0 090 721 1000 x '' -5 1e2; do check "MINUTES '$m': refused" refused "$T/stages" lin "$m"; done
only systemctl; RUNPATH=$T/only; check 'no systemctl on PATH: refused' refused "$T/stages" lin 90
only shutdown; RUNPATH=$T/only; check 'no shutdown on PATH: refused' refused "$T/stages" lin 90
only none; RUNPATH=$T/only; check '... (with both on that PATH it installs)' eval 'go; [ $s = 0 ]'
RUNPATH=; fresh
export RUN_STAGES=$T/none; check 'no runner source: refused' refused "$T/stages" lin 90; unset RUN_STAGES

check 'no temporary file left after any case' eval '[ ! -s "$T/leftover" ]'
check 'no script line calls shutdown -c, rm -r or poweroff' \
  eval '[ -f "$S" ] && ! grep -v "^[[:space:]]*#" "$S" | grep -Eq "shutdown -c|rm -r|poweroff"'
finish
