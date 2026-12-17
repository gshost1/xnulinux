#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/guest/xnu-mode on stand-ins for launchctl (a disabled list per domain in $T/launchd), defaults (one file of
# key=value per plist), pgrep and id: what headless and desktop turn on and off, running each twice, status as launchd's
# disabled list has it (both spellings of "off", a tuned desktop disk, a half-switched one), the root check, failures that
# must stop, a STATE file that is read but never run, STATE readable whatever the umask and status with STATE unreadable,
# the factory's STATE, and the disk factory's copy of the lists.
. "$(dirname "$0")/lib.sh"
XM="$REPO/tools/cloud/guest/xnu-mode"
export XNU_MODE_STATE=$T/db/xnu-mode.state XNU_MODE_LOGINWINDOW=$T/prefs/loginwindow
mkdir -p "$T/launchd" "$T/prefs"

# $T/launchctl-true: print-disabled says "=> true" instead of "=> disabled"; $T/launchctl-fail: the label (or
# print-disabled) launchctl refuses
stub launchctl <<'EOF'
case $1 in
  enable|disable) [ "$2" != "$(cat "$T/launchctl-fail" 2>/dev/null)" ] || { echo "launchctl: refused $2" >&2; exit 1; }
    d=${2%/*}; l=${2##*/}; f=$T/launchd/$(echo "$d" | tr / _)
    touch "$f"; grep -v "^$l " "$f" > "$f.new"; echo "$l $1d" >> "$f.new"; mv "$f.new" "$f";;
  print-disabled) [ "$(cat "$T/launchctl-fail" 2>/dev/null)" != print-disabled ] || exit 112
    f=$T/launchd/$(echo "$2" | tr / _)
    echo "disabled services = {"
    [ -f "$f" ] && while read -r l s; do
      [ -e "$T/launchctl-true" ] && { [ "$s" = disabled ] && s=true || s=false; }
      printf '\t"%s" => %s\n' "$l" "$s"
    done < "$f"
    echo "}";;
  *) exit 64;;
esac
EOF
stub defaults <<'EOF'
f=$T/prefs/$(basename "$2")
case $1 in
  read) [ -f "$f" ] && v=$(grep "^$3=" "$f") && echo "${v#*=}";;
  write) touch "$f"; grep -v "^$3=" "$f" > "$f.new"; echo "$3=$5" >> "$f.new"; mv "$f.new" "$f";;
  delete) [ -f "$f" ] && grep -q "^$3=" "$f" && { grep -v "^$3=" "$f" > "$f.new"; mv "$f.new" "$f"; };;
esac
EOF
stub pgrep <<'EOF'
exit 1
EOF
stub id <<'EOF'
cat "$T/uid"
EOF

SERVICES=$(sed -n '/^SERVICES=(/,/^)/p' "$XM" | grep -o 'system/[A-Za-z0-9._-]*')
TUNED=$(sed -n 's/^TUNED=(\(.*\))$/\1/p' "$XM")
NS=$(echo "$SERVICES" | wc -l | tr -d ' ')
# the script runs under the bash that runs this test (run it with macOS's /bin/bash 3.2 to test that one)
xm() { "$BASH" "$XM" "$@" > "$T/out" 2> "$T/err"; }
state_of() {	# state_of DOMAIN/LABEL: disabled, enabled or unset
  local s; s=$(grep "^${1##*/} " "$T/launchd/$(echo "${1%/*}" | tr / _)" 2>/dev/null | cut -d' ' -f2); echo "${s:-unset}"
}
only() {	# only STATE LABEL...: each label is in STATE
  local s=$1 l; shift
  for l in "$@"; do [ "$(state_of "$l")" = "$s" ] || { echo "  $l is $(state_of "$l"), not $s" >&2; return 1; }; done
}
# shellcheck disable=SC2086
headless_ok() { only disabled $SERVICES && [ ! -s "$T/prefs/loginwindow" ]; }
# shellcheck disable=SC2086
desktop_ok() { only enabled $SERVICES && grep -qx autoLoginUser=xnu "$T/prefs/loginwindow" && grep -qx autoLoginUserUID=501 "$T/prefs/loginwindow"; }
status_is() { xm status && grep -q "^mode=$1 .* state=$2 disabled=$3/$NS$" "$T/out"; }
snap() { cat "$T/launchd"/* "$T/prefs/loginwindow" "$XNU_MODE_STATE" 2>/dev/null; }
fresh() {	# a desktop disk with the automatic login of user xnu, no STATE, run as root
  rm -rf "${T:?}/launchd"/* "${T:?}/db" "$T/launchctl-true" "$T/launchctl-fail" "$T"/pwned*
  printf 'autoLoginUser=xnu\nautoLoginUserUID=501\n' > "$T/prefs/loginwindow"; echo 0 > "$T/uid"
}

check "SERVICES has $NS labels, TUNED two of them" eval '[ "$NS" -gt 20 ] && [ "$(echo $TUNED | wc -w)" = 2 ] &&
  for t in $TUNED; do echo "$SERVICES" | grep -qx "$t" || exit 1; done'

# ---- headless and desktop
fresh; xm status
check 'status of a desktop disk without STATE: mode=desktop, the fields scripts read' \
  grep -q "^mode=desktop WindowServer_disabled=0 WindowServer_pid=<not running> autoLoginUser=xnu procs=[0-9]* state=none disabled=0/$NS$" "$T/out"
xm headless; s=$?
check 'headless: every service off, no automatic login' eval '[ $s = 0 ] && headless_ok'
check '... STATE: the mode and the login as it was' [ "$(cat "$XNU_MODE_STATE")" = "$(printf 'MODE=headless\nAUTO_LOGIN_USER=xnu\nAUTO_LOGIN_UID=501')" ]
check '... the message as before' grep -qx "xnu-mode: set to headless ($NS services disabled; reboot required)" "$T/out"
check '... status: mode=headless, WindowServer off' eval "status_is headless headless $NS && grep -q 'WindowServer_disabled=1 ' \"\$T/out\""
check "... the mode as scripts read it (sed's last 'mode=')" [ "$(sed -n 's/.*mode=\([a-z]*\).*/\1/p' "$T/out")" = headless ]
one=$(snap); xm headless; two=$(snap)
check '... headless again changes nothing' [ "$one" = "$two" ]
xm desktop; s=$?
check 'desktop after it: every service on, the recorded login back' eval '[ $s = 0 ] && desktop_ok'
check '... the message as before, STATE MODE=desktop' eval 'grep -qx "xnu-mode: set to desktop (services re-enabled; reboot required)" "$T/out" &&
  [ "$(cat "$XNU_MODE_STATE")" = "$(printf "MODE=desktop\nAUTO_LOGIN_USER=xnu\nAUTO_LOGIN_UID=501")" ]'
check '... status: mode=desktop' status_is desktop desktop 0
one=$(snap); xm desktop; two=$(snap)
check '... desktop again changes nothing' [ "$one" = "$two" ]
fresh; xm desktop; s=$?
check 'desktop without STATE: every service on, no STATE written' eval '[ $s = 0 ] && desktop_ok && [ ! -e "$XNU_MODE_STATE" ]'

# ---- status from launchd's list
fresh; xm headless; touch "$T/launchctl-true"; xm status
check 'status: "=> true" counts as off too (WindowServer_disabled=1, headless)' \
  eval "grep -q '^mode=headless WindowServer_disabled=1 ' \"\$T/out\" && grep -q 'disabled=$NS/$NS\$' \"\$T/out\""
fresh; for t in $TUNED; do launchctl disable "$t"; done; xm status
check 'status: a tuned desktop disk (the two TUNED off) is desktop' grep -q "^mode=desktop .* disabled=2/$NS$" "$T/out"
fresh; xm headless; launchctl enable system/com.apple.dasd; xm status
check 'status: headless but one service on again: mixed, not desktop' grep -q "^mode=mixed WindowServer_disabled=1 .* state=headless disabled=$((NS - 1))/$NS$" "$T/out"
fresh; launchctl disable system/com.apple.WindowServer; xm status
check 'status: only WindowServer off: mixed' grep -q "^mode=mixed WindowServer_disabled=1 .* disabled=1/$NS$" "$T/out"
fresh; xm headless; echo 501 > "$T/uid"; xm status; s=$?
check 'status needs no root' eval '[ $s = 0 ] && grep -q "^mode=headless " "$T/out"'
fresh; xm headless; chmod 000 "$XNU_MODE_STATE"; echo 501 > "$T/uid"; xm status; s=$?; chmod 644 "$XNU_MODE_STATE"
if [ "$(/usr/bin/id -u)" = 0 ]; then
  check 'status as a user with mode-000 STATE (this run is root, so still readable): state=headless' eval '[ $s = 0 ] && [ ! -s "$T/err" ] && grep -q " state=headless " "$T/out"'
else
  check 'status as a user with unreadable STATE: rc 0, empty stderr, state=none' eval '[ $s = 0 ] && [ ! -s "$T/err" ] && grep -q " state=none " "$T/out"'
fi
fresh; ( umask 077; xm headless ); s=$?
check 'headless under umask 077 leaves STATE readable by every user' eval '[ $s = 0 ] && [ "$(ls -l "$XNU_MODE_STATE" | cut -c1-10)" = -rw-r--r-- ]'
fresh; echo system/com.apple.dasd > "$T/launchctl-fail"; ( umask 077; xm headless ); s=$?
check 'the first STATE write under umask 077 is readable even when launchctl then refuses' eval '[ $s = 1 ] && [ -f "$XNU_MODE_STATE" ] && [ "$(ls -l "$XNU_MODE_STATE" | cut -c1-10)" = -rw-r--r-- ]'
fresh; echo print-disabled > "$T/launchctl-fail"; xm status; s=$?
check 'status: launchctl print-disabled failing is an error, not a mode' eval '[ $s = 1 ] && grep -q "print-disabled system failed" "$T/err" && [ ! -s "$T/out" ]'

# ---- root, and failures that stop
fresh; echo 501 > "$T/uid"; xm headless; s=$?
check 'headless as a user: refused (exit 1), nothing changed' eval '[ $s = 1 ] && grep -q "run it as root" "$T/err" &&
  [ -z "$(ls "$T/launchd")" ] && [ ! -e "$XNU_MODE_STATE" ] && grep -qx autoLoginUser=xnu "$T/prefs/loginwindow"'
fresh; xm headless; echo 501 > "$T/uid"; one=$(snap); xm desktop; s=$?; two=$(snap)
check 'desktop as a user: refused, nothing changed' eval '[ $s = 1 ] && grep -q "run it as root" "$T/err" && [ "$one" = "$two" ]'
fresh; echo system/com.apple.dasd > "$T/launchctl-fail"; xm headless; s=$?
check 'headless: a label launchctl refuses is named, exit 1, MODE not headless, login kept' \
  eval '[ $s = 1 ] && grep -q "launchctl disable failed for: system/com.apple.dasd" "$T/err" &&
    ! grep -q MODE=headless "$XNU_MODE_STATE" && grep -qx autoLoginUser=xnu "$T/prefs/loginwindow"'

# ---- STATE is data
fresh; mkdir -p "$T/db"
printf '# by hand\nMODE=$(touch %s/pwned1)\n\nAUTO_LOGIN_USER=x; touch %s/pwned2\nAUTO_LOGIN_UID=501\n' "$T" "$T" > "$XNU_MODE_STATE"
xm desktop; s=$?
check 'desktop reads STATE without running it' eval '[ $s = 0 ] && [ -z "$(ls "$T" | grep pwned)" ] &&
  grep -qx "autoLoginUser=x; touch $T/pwned2" "$T/prefs/loginwindow"'
check '... and keeps its other lines as they were' \
  [ "$(cat "$XNU_MODE_STATE")" = "$(printf '# by hand\nMODE=desktop\n\nAUTO_LOGIN_USER=x; touch %s/pwned2\nAUTO_LOGIN_UID=501' "$T")" ]
# the disk factory's headless disk: every service off, STATE with empty login fields
fresh; xm headless; mkdir -p "$T/db"; printf 'MODE=headless\nAUTO_LOGIN_USER=\nAUTO_LOGIN_UID=\n' > "$XNU_MODE_STATE"; rm -f "$T/prefs/loginwindow"
check "a factory headless disk: status headless" status_is headless headless "$NS"
xm desktop; s=$?
check '... desktop: services on, no login made up, MODE=desktop' eval '[ $s = 0 ] && only enabled $SERVICES &&
  [ ! -s "$T/prefs/loginwindow" ] && head -1 "$XNU_MODE_STATE" | grep -qx MODE=desktop'

# ---- usage
xm bogus; s=$?
check 'a bad argument: usage on stderr, exit 2' eval '[ $s = 2 ] && grep -qx "usage: xnu-mode {headless|desktop|status}" "$T/err" && [ ! -s "$T/out" ]'

# ---- the disk factory (tools/cloud/vm/disk_linux.py) writes the same lists into a disk's launchd database
py() { python3 -c 'import importlib.util as u, sys
s = u.spec_from_file_location("disk_linux", sys.argv[1]); m = u.module_from_spec(s); s.loader.exec_module(m)
exec(sys.argv[2])' "$REPO/tools/cloud/vm/disk_linux.py" "$@"; }
check "disk_linux.py's HEADLESS_SYSTEM is xnu-mode's SERVICES" [ "$(py 'print("\n".join("system/" + l for l in m.HEADLESS_SYSTEM))')" = "$SERVICES" ]
check "xnu-mode's TUNED is SERVICES' part of disk_linux.py's TUNE_SYSTEM" \
  [ "$(py 'print(" ".join("system/" + l for l in m.HEADLESS_SYSTEM if l in m.TUNE_SYSTEM))')" = "$TUNED" ]
check 'shellcheck (when installed)' eval '! command -v shellcheck >/dev/null || shellcheck "$XM"'
finish
