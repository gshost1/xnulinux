#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# install-stages.sh STAGES_FILE RUN_USER MINUTES [--no-start]: (on the host, as root) put run-stages.sh under systemd,
# so the build's stages go on after every reboot, with the host powering itself off at most MINUTES (1..720) from the
# first install. Before anything is written it arms shutdown -P: +MINUTES when there is no deadline yet, otherwise
# for what is left of the deadline, rounded up to the minute; it never cancels a shutdown. It then makes
# /var/lib/xnu-stages (the runner's STATE_DIR) and /usr/local/lib/xnu-stages, each a real directory of root's with
# mode 0755, and writes there: deadline (one line, the epoch second to power off at; kept when it exists, so a rerun
# never moves the power-off further away), stages (a copy of STAGES_FILE, mode 0644; refused when one with other
# content is already there), the runner copy run-stages.sh (mode 0755, from $RUN_STAGES, default run-stages.sh next to
# this script, replaced when it differs), and the unit /etc/systemd/system/xnu-stages.service (mode 0644), ordered
# after systemd-logind, which shutdown -P +N needs, and of Type=exec, since a oneshot would hold the boot's targets
# (and whatever is ordered after them) for the whole build. The unit starts the runner at every boot, also after it
# finished, since the runner arms the power-off again. Then systemctl daemon-reload, enable and, unless --no-start,
# start --no-block. Before anything is armed STAGES_FILE is checked with the runner source's --check. Every file
# but deadline is written through a temporary file in its directory and mv -fT (which replaces a symlink, never writes
# through it), unless it already is a regular file of root's, not a symlink, with its mode and content, so a rerun
# with everything in place writes no file and still arms the power-off and runs systemctl.
# $STAGES_PREFIX (default empty), for the tests only, goes in front of every path written; never inside the unit.
# Exit: 0 installed (and started); 1 the deadline is past (shutdown -P +1 armed, nothing written) or not an epoch
# second within 720 minutes (shutdown -P +MINUTES armed, nothing written), a directory is a symlink, not a directory
# or not root's, the installed stage list differs, or a file to write is a directory; 2 refused: wrong usage, not
# root, a STAGES_FILE unreadable, a RUN_USER not a user name or unknown, MINUTES not 1..720 without a leading zero, no
# systemctl or shutdown on PATH, the runner source unreadable, a stage list the runner refuses (nothing armed, nothing
# written); otherwise the status of shutdown or systemctl when it failed.
set -euo pipefail
die() { echo "install-stages: $*" >&2; exit 2; }
fail() { echo "install-stages: $*" >&2; exit 1; }
[ $# = 3 ] || { [ $# = 4 ] && [ "$4" = --no-start ]; } ||
  die "usage: install-stages.sh STAGES_FILE RUN_USER MINUTES [--no-start]"
F=$1 RU=$2 M=$3 START=1; [ $# = 3 ] || START=
P=${STAGES_PREFIX:-}
ST=/var/lib/xnu-stages LIB=/usr/local/lib/xnu-stages UNIT=/etc/systemd/system/xnu-stages.service
SRC=${RUN_STAGES:-$(dirname "$0")/run-stages.sh}
[ "$(id -u)" = 0 ] || die "not root"
[ -f "$F" ] && [ -r "$F" ] || die "cannot read $F"
[[ $RU =~ ^[a-z_][a-z0-9_-]*$ ]] && id -u "$RU" > /dev/null 2>&1 || die "no user $RU"
[[ $M =~ ^[1-9][0-9]*$ ]] && [ ${#M} -le 3 ] && [ "$M" -le 720 ] || die "MINUTES $M is not a number from 1 to 720"
for c in systemctl shutdown; do command -v $c > /dev/null || die "no $c on PATH"; done
[ -f "$SRC" ] && [ -r "$SRC" ] || die "cannot read the runner $SRC"
"$BASH" "$SRC" --check "$F" > /dev/null || die "the stage list is refused"

now=$(date +%s)
if [ ! -e "$P$ST/deadline" ]; then
  deadline=$((now + M * 60)); shutdown -P +"$M" || exit
else
  deadline=$(< "$P$ST/deadline")
  if ! [[ $deadline =~ ^[0-9]+$ ]] || [ ${#deadline} -gt 12 ] || [ $((10#$deadline - now)) -gt $((720 * 60)) ]; then
    shutdown -P +"$M" || exit
    fail "$P$ST/deadline holds '$deadline', not an epoch second within 720 minutes: remove it to install again"
  fi
  left=$((10#$deadline - now))
  if [ $left -le 0 ]; then
    shutdown -P +1 || exit
    fail "the deadline $deadline in $P$ST/deadline is past: powering off in a minute, nothing installed"
  fi
  shutdown -P +$(((left + 59) / 60)) || exit
fi

tmp=; trap 'rm -f "$tmp"' EXIT
dir() {	# dir DIR: DIR, made if missing, is a real directory of root's with mode 0755
  { [ -e "$1" ] || [ -L "$1" ] || (umask 022 && mkdir -p "$1"); } && [ -d "$1" ] && [ ! -L "$1" ] &&
    [ "$(stat -c %u "$1")" = 0 ] && chmod 0755 "$1" ||
    fail "$1 is not a directory of root's (a symlink, a file or another owner)"
}
put() {	# put FILE MODE < CONTENT: FILE, a regular file of root's with MODE, holds CONTENT; not written again when it is
  [ ! -d "$1" ] || [ -L "$1" ] || fail "$1 is a directory"
  tmp=$(mktemp "$(dirname "$1")/.$(basename "$1").XXXXXX")
  cat > "$tmp"
  if [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -c %u "$1")" = 0 ] && [ "$(stat -c %a "$1")" = "${2#0}" ] &&
    cmp -s "$tmp" "$1"; then rm -f "$tmp"
  else chown 0:0 "$tmp"; chmod "$2" "$tmp"; mv -fT "$tmp" "$1"; fi
  tmp=
}
dir "$P$ST"; dir "$P$LIB"
[ ! -f "$P$ST/stages" ] || cmp -s "$F" "$P$ST/stages" ||
  fail "the installed stage list differs: remove $P$ST/stages to replace it"
[ -e "$P$ST/deadline" ] || put "$P$ST/deadline" 0644 <<< "$deadline"
put "$P$ST/stages" 0644 < "$F"
put "$P$LIB/run-stages.sh" 0755 < "$SRC"
put "$P$UNIT" 0644 <<EOF
[Unit]
Description=xnulinux build stages
Wants=network-online.target systemd-logind.service
After=network-online.target systemd-logind.service dbus.service

[Service]
Type=exec
ExecStart=$LIB/run-stages.sh $ST/stages $ST $RU

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload || exit
systemctl enable xnu-stages.service || exit
if [ -z "$START" ]; then echo "install-stages: installed, not started (deadline $deadline)"; exit 0; fi
systemctl start --no-block xnu-stages.service || exit
echo "install-stages: started (deadline $deadline; journalctl -u xnu-stages -f)"
