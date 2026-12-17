#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/run-stages.sh on made-up stages and a state directory $T/st. shutdown, sync, systemctl and the
# reboot command ($REBOOT_CMD, the stand-in reboot-rec, which also writes down the done files it saw) only write down
# how they were called; runuser runs the rest of its line; id says uid 0 ($FAKE_UID when set) and knows only the user
# lin; stat says STATE_DIR's owner is uid 0 ($FAKE_OWNER when set) and gives its real mode, so the ownership check
# runs without root; date +%s says $FAKE_NOW when set. Each stage's command writes "cmd NAME" to $T/calls, so the order
# of the calls shows what ran when.
. "$(dirname "$0")/lib.sh"
S=$REPO/tools/cloud/host/run-stages.sh
ST=$T/st
for c in shutdown sync systemctl; do stub $c < /dev/null; done
stub reboot-rec <<'EOF'
echo "reboot-rec saw done: $(ls "$T/st/done" | paste -sd' ' -)" >> "$T/calls"
EOF
stub runuser <<'EOF'
[ "$1" = -u ] && [ "$3" = -- ] || exit 9
shift 3; exec "$@"
EOF
stub id <<'EOF'
case $* in -u) echo "${FAKE_UID:-0}";; "-u lin") echo 1000;; *) echo "id: '$2': no such user" >&2; exit 1;; esac
EOF
stub stat <<'EOF'
[ "$1" = -c ] && [ "$2" = '%u %a' ] && [ $# = 3 ] || exit 9
echo "${FAKE_OWNER:-0} $(/usr/bin/stat -c %a "$3")"
EOF
stub date <<'EOF'
[ -n "${FAKE_NOW:-}" ] && [ "$*" = +%s ] && { echo "$FAKE_NOW"; exit; }
exec /bin/date "$@"
EOF
fresh() { rm -rf "$ST"; mkdir -m 0755 "$ST"; echo $(($(date +%s) + $1 * 60)) > "$ST/deadline"; }	# fresh MINUTES: deadline in MINUTES
stages() { sed "s|@T@|$T|g" > "$T/stages"; }	# stages < LINES: $T/stages, @T@ being $T
run() { : > "$T/calls"; REBOOT_CMD=$T/bin/reboot-rec /bin/bash "$S" "$@" > "$T/out" 2> "$T/err" <<< leaked; s=$?; }
go() { run "$T/stages" "$ST" lin; }
last() { [ "$(tail -n 1 "$T/out")" = "$1" ]; }
ran() { [ "$(sed -n 's/^cmd //p' "$T/calls" | paste -sd' ' -)" = "$*" ]; }	# ran NAME...: the stages' commands, in order
line() { grep -n -E -- "$1" "$T/calls" | head -n 1 | cut -d: -f1; }
before() { local a b; a=$(line "$1"); b=$(line "$2"); [ -n "$a" ] && [ -n "$b" ] && [ "$a" -lt "$b" ]; }
armed() { [ "$(grep -c '^shutdown' "$T/calls")" = 1 ] && called '^shutdown -P \+(89|90)$'; }
headers() { [ "$(grep -cE '^== [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z attempt [0-9]+ ==$' "$ST/log/$1.log")" = "$2" ]; }
has() { [ "$(cat "$1")" = "$2" ]; }
modes() { [ "$(/usr/bin/stat -c %a "$@" | sort -u)" = 644 ]; }	# modes FILE...: each of mode 644

fresh 90; stages <<'EOF'
# three plain stages, the middle one as root

a - echo "cmd a" >> @T@/calls; echo "$XNU_STATE_DIR" > @T@/sd-a; echo out-a
  # an indented comment
b root echo "cmd b" >> @T@/calls; echo "$XNU_STATE_DIR" > @T@/sd-b; cat > @T@/in-b
c - echo "cmd c" >> @T@/calls; cat > @T@/in-c
EOF
go
check 'three plain stages: status 0, a b c ran in that order' eval '[ $s = 0 ] && ran a b c'
check '... the last line says finished (3 stages)' last 'run-stages: finished (3 stages)'
check '... finished, done/a, done/b, done/c written (one line, the seconds)' \
  eval '[ -f "$ST/finished" ] && for n in a b c; do grep -qxE "[0-9]+" "$ST/done/$n" || exit 1; done'
check '... log/a.log has the output and one header' eval 'grep -qx out-a "$ST/log/a.log" && headers a 1 && headers c 1'
check '... a and c went through runuser -u lin' \
  eval 'called "^runuser -u lin -- bash -c echo \"cmd a\"" && called "^runuser -u lin -- bash -c echo \"cmd c\""'
check '... the root stage b did not' not called '^runuser .*cmd b'
check '... shutdown -P +90 armed once, before the first stage ran' eval 'armed && before "^shutdown" "^cmd a$"'
check '... XNU_STATE_DIR set for a runuser stage and a root stage' eval 'has "$T/sd-a" "$ST" && has "$T/sd-b" "$ST"'
check '... a stage reads nothing from stdin' eval '[ -f "$T/in-c" ] && [ ! -s "$T/in-c" ]'
check '... a root stage neither' eval '[ -f "$T/in-b" ] && [ ! -s "$T/in-b" ]'
check '... a stage that returned zero has its attempts count back at 0' eval 'has "$ST/attempts/a" 0 && has "$ST/attempts/b" 0'
check '... done/NAME, attempts/NAME and finished mode 644' modes "$ST/done/a" "$ST/done/c" "$ST/attempts/a" "$ST/finished"
go
check 'a second start: status 0, nothing ran, the last line says finished' eval '[ $s = 0 ] && ran && last "run-stages: finished"'
check '... shutdown -P +90 armed again' armed

fresh 90; stages <<'EOF'
a - echo "cmd a" >> @T@/calls
b reboot echo "cmd b" >> @T@/calls
c - echo "cmd c" >> @T@/calls
EOF
go
check 'a reboot stage in the middle: status 0, a and b ran, c not' eval '[ $s = 0 ] && ran a b'
check '... the reboot command called once, done/b already there, after sync' \
  eval '[ "$(grep -c "^reboot-rec $" "$T/calls")" = 1 ] && called "^reboot-rec saw done: a b$" && before "^sync" "^reboot-rec"'
check '... systemctl not called (REBOOT_CMD set), the last line says reboot after b' \
  eval 'not called "^systemctl" && last "run-stages: reboot after b"'
go
check 'the start after the reboot: status 0, only c ran, armed first' eval '[ $s = 0 ] && ran c && armed && before "^shutdown" "^cmd c$"'
check '... no reboot, the last line says finished (3 stages)' eval 'not called "^reboot-rec" && last "run-stages: finished (3 stages)"'

fresh 90; stages <<'EOF'
a - echo "cmd a" >> @T@/calls
b - echo "cmd b" >> @T@/calls; [ -e @T@/b-ok ] || exit 7
c - echo "cmd c" >> @T@/calls
EOF
go
check 'a failing stage: status 1, a and b ran, c not' eval '[ $s = 1 ] && ran a b'
check '... failed says b 7, no done/b' eval 'has "$ST/failed" "b 7" && [ ! -e "$ST/done/b" ]'
check '... the line names the status and the log' grep -qF "stage b: FAILED (7) after" "$T/err"
check '... and the log path' grep -qF "see $ST/log/b.log" "$T/err"
check '... failed and attempts/b mode 644' modes "$ST/failed" "$ST/attempts/b"
go
check 'a further start: status 1, nothing ran, the failed line printed, armed' \
  eval '[ $s = 1 ] && ran && grep -qF "b 7" "$T/err" && armed'
rm "$ST/failed"; : > "$T/b-ok"; go
check 'failed removed: b runs again, then c; status 0, finished' eval '[ $s = 0 ] && ran b c && last "run-stages: finished (3 stages)"'
check '... log/b.log has one header per attempt (2), attempts/b back at 0' eval 'headers b 2 && has "$ST/attempts/b" 0'

fresh 90; mkdir "$ST/attempts"; echo 2 > "$ST/attempts/b"; go
check 'b with no done file and attempts at the limit: status 1, only a ran' eval '[ $s = 1 ] && ran a'
check '... failed says b attempts' has "$ST/failed" 'b attempts'
check '... the line says to remove failed and attempts/b' grep -qF "remove $ST/failed and $ST/attempts/b to run it again" "$T/err"
go
check '... so does the next start, which runs nothing' \
  eval '[ $s = 1 ] && ran && grep -qF "remove $ST/failed and $ST/attempts/b to run it again" "$T/err"'
rm "$ST/failed" "$ST/attempts/b"; go
check '... both removed: b runs, then c; status 0' eval '[ $s = 0 ] && ran b c'
fresh 90; mkdir "$ST/attempts"; echo 2 > "$ST/attempts/b"; MAX_ATTEMPTS=3 go
check '... with MAX_ATTEMPTS=3 it runs' eval '[ $s = 0 ] && ran a b c'

fresh 90; stages <<'EOF'
b - echo x >> @T@/b-runs; exit 7
EOF
rm -f "$T/b-runs"; go; rm "$ST/failed"; go; rm "$ST/failed"; go
check 'fail, remove failed, fail, remove failed, fail: the command ran three times, failed says b 7' \
  eval '[ $s = 1 ] && [ "$(wc -l < "$T/b-runs")" = 3 ] && has "$ST/failed" "b 7" && has "$ST/attempts/b" 0'

fresh 90; stages <<'EOF'
k root echo "cmd k" >> @T@/calls; kill -KILL $PPID
EOF
{ go; } 2> /dev/null	# no "Killed" notice from this shell
check 'a stage whose runner died under it (it never returned) keeps its count' eval 'ran k && has "$ST/attempts/k" 1'

fresh -1; go
check 'the deadline past: status 1, shutdown -P +1, nothing ran, one line' \
  eval '[ $s = 1 ] && [ "$(grep "^shutdown" "$T/calls")" = "shutdown -P +1" ] && ran && [ "$(wc -l < "$T/err")" -eq 1 ]'

export FAKE_NOW=1000000000
fresh 90; echo 1000000061 > "$ST/deadline"; stages <<'EOF'
a - echo "cmd a" >> @T@/calls
b root echo "cmd b" >> @T@/calls
c - echo "cmd c" >> @T@/calls
EOF
go
check 'a deadline 61 seconds ahead: the minutes rounded up, shutdown -P +2' eval '[ $s = 0 ] && called "^shutdown -P \+2$"'
fresh 90; echo 01000003600 > "$ST/deadline"; go
check 'a deadline with a leading zero, 60 minutes ahead: read as decimal, shutdown -P +60, stages run' \
  eval '[ $s = 0 ] && called "^shutdown -P \+60$" && ran a b c'
fresh 90; echo 1000043200 > "$ST/deadline"; go
check 'a deadline 720 minutes ahead: shutdown -P +720, stages run' eval '[ $s = 0 ] && called "^shutdown -P \+720$" && ran a b c'
unset FAKE_NOW

fresh 90; mkdir -m 0755 "$ST/done"; u=$(umask); umask 000; go; umask "$u"
check 'under umask 000: done/, log/, attempts/ made with mode 0755' \
  eval '[ $s = 0 ] && [ "$(/usr/bin/stat -c %a "$ST/done" "$ST/log" "$ST/attempts" | paste -sd" " -)" = "755 755 755" ]'

fresh 90; printf 'a - echo "cmd a" >> %s/calls\r\n\r\nb root echo "cmd b" >> %s/calls\r\n' "$T" "$T" > "$T/stages"; go
check 'stage lines ending in CR LF: the CR removed, a and b ran, status 0' eval '[ $s = 0 ] && ran a b && [ ! -e "$T/calls"$'"'"'\r'"'"' ]'
fresh 90; printf 'a - echo "cmd a" >> %s/calls\nb - echo "cmd b" >> %s/calls' "$T" "$T" > "$T/stages"; go
check 'a last line without a final newline is a stage: a and b ran' eval '[ $s = 0 ] && ran a b'

fresh 90; exec 8>> "$ST/lock"; flock -n 8; go; exec 8>&-
check 'the lock held by another process: status 3, nothing ran, one line' \
  eval '[ $s = 3 ] && ran && [ "$(wc -l < "$T/err")" -eq 1 ]'

fresh 90; stages <<'EOF'
q - printf '%s|' "two words" '$HOME' "\$X" > @T@/q && echo end >> @T@/q
EOF
go
check 'a command with quotes, $ and &&: status 0, it reached bash unchanged' \
  eval '[ $s = 0 ] && has "$T/q" "two words|\$HOME|\$X|end"'
check '... runuser got it as one argument, as written' grep -Fxq "runuser -u lin -- bash -c $(sed -n 's/^q - //p' "$T/stages")" "$T/calls"

refused() {	# refused ARGUMENTS...: status 2, one line on stderr, no shutdown, nothing created in $ST
  local b; b=$(ls -A "$ST"); run "$@"
  [ $s = 2 ] && not called '^shutdown' && [ "$(wc -l < "$T/err")" -eq 1 ] && [ "$(ls -A "$ST")" = "$b" ]
}
bad() { printf 'a - true\n%s\n' "$1" > "$T/bad"; refused "$T/bad" "$ST" lin; }	# bad LINE: after a good stage
fresh 90; stages <<'EOF'
a - echo "cmd a" >> @T@/calls
EOF
check 'no argument: refused' refused
check 'four arguments: refused' refused "$T/stages" "$ST" lin x
export FAKE_UID=1000; check 'not root: refused' refused "$T/stages" "$ST" lin; unset FAKE_UID
check 'no stages file: refused' refused "$T/none" "$ST" lin
printf '# only\n\n  # comments\n' > "$T/empty"; check 'a stages file without stages: refused' refused "$T/empty" "$ST" lin
check 'a name with a capital: refused' bad 'A - true'
check 'a name starting with -: refused' bad '-a - true'
check 'a name twice: refused' bad 'a - true'
check 'an unknown flag: refused' bad 'b root,sudo true'
check 'an empty flag: refused' bad 'b root, true'
check 'no command: refused' bad 'b reboot'
check 'no flags: refused' bad 'b'
check 'STATE_DIR a file: refused' refused "$T/stages" "$ST/deadline" lin
check 'an unknown user: refused' refused "$T/stages" "$ST" nobody2
echo soon > "$ST/deadline"; check 'deadline not digits: refused' refused "$T/stages" "$ST" lin
: > "$ST/deadline"; check 'deadline empty: refused' refused "$T/stages" "$ST" lin
rm "$ST/deadline"; check 'no deadline: refused' refused "$T/stages" "$ST" lin
export FAKE_NOW=1000000000
echo 1000003600000 > "$ST/deadline"; check 'a deadline in milliseconds: refused' refused "$T/stages" "$ST" lin
echo 12345678901234567890 > "$ST/deadline"; check 'a deadline of 20 digits: refused' refused "$T/stages" "$ST" lin
echo 1000043260 > "$ST/deadline"; check 'a deadline 721 minutes ahead: refused' refused "$T/stages" "$ST" lin
unset FAKE_NOW
fresh 90; chmod 0775 "$ST"; check 'STATE_DIR writable by its group: refused' refused "$T/stages" "$ST" lin
chmod 0757 "$ST"; check 'STATE_DIR writable by others: refused' refused "$T/stages" "$ST" lin
chmod 0755 "$ST"; export FAKE_OWNER=1000; check 'STATE_DIR not owned by root: refused' refused "$T/stages" "$ST" lin
unset FAKE_OWNER
fresh 90; export MAX_ATTEMPTS=0; check 'MAX_ATTEMPTS=0: refused' refused "$T/stages" "$ST" lin; unset MAX_ATTEMPTS
check '... and no refusal ran a stage' not grep -q '^cmd' "$T/calls"

checked() {	# checked LINE: --check on a list with LINE after a good stage refuses it as the three-argument form does
  local e; printf 'a - true\n%s\n' "$1" > "$T/bad"; run "$T/bad" "$ST" lin; e=$(cat "$T/err")
  run --check "$T/bad"
  [ $s = 2 ] && [ -n "$e" ] && [ "$(cat "$T/err")" = "$e" ] && [ ! -s "$T/out" ] && not called '^shutdown'
}
rm -rf "$ST"; stages <<'EOF'
# a list
a - echo "cmd a" >> @T@/calls
b root,reboot echo "cmd b" >> @T@/calls
EOF
export FAKE_UID=1000; run --check "$T/stages"; unset FAKE_UID
check '--check on a good list, not root, no state directory: status 0, the count, nothing ran' \
  eval '[ $s = 0 ] && [ "$(cat "$T/out")" = "run-stages: 2 stages" ] && [ ! -s "$T/err" ] && [ ! -e "$ST" ] && [ ! -s "$T/calls" ]'
fresh 90
for l in 'A - true' '-a - true' 'a - true' 'b root,sudo true' 'b root, true' 'b reboot' 'b'; do
  check "--check on the line '$l': refused with the three-argument form's message" checked "$l"
done
e=$(run "$T/empty" "$ST" lin; cat "$T/err"); run --check "$T/empty"
check '--check on a list without stages: status 2, the same message' eval '[ $s = 2 ] && [ "$(cat "$T/err")" = "$e" ]'
usage() { run "$@"; [ $s = 2 ] && [ "$(wc -l < "$T/err")" = 1 ] && grep -q usage "$T/err" && not called '^shutdown'; }
run --check "$T/none"
check '--check on a missing file: status 2, one line, no shutdown' eval '[ $s = 2 ] && [ "$(wc -l < "$T/err")" = 1 ] && not called "^shutdown"'
check '--check alone: status 2, the usage' usage --check
check '--check with an extra argument: status 2, the usage' usage --check "$T/stages" x
check '--check with the three arguments: status 2, the usage' usage --check "$T/stages" "$ST" lin

check 'no script line calls shutdown -c, rm -r or poweroff' \
  eval '[ -f "$S" ] && ! grep -v "^[[:space:]]*#" "$S" | grep -Eq "shutdown -c|rm -r|poweroff"'
finish
