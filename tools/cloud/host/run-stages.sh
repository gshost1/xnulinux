#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# run-stages.sh STAGES_FILE STATE_DIR RUN_USER: (on the host, as root) run the build's stages in order, one at a time,
# across the reboots some of them need; started again at every boot, it goes on with the first stage not done yet.
# run-stages.sh --check STAGES_FILE: (as anyone) only read and check STAGES_FILE as below, run and write nothing, and
# print run-stages: N stages; exit 0, or 2 with the message the three-argument form would refuse it with.
# STAGES_FILE holds one stage per line, NAME FLAGS COMMAND... (lines starting with # and empty lines are skipped): NAME
# [a-z0-9][a-z0-9-]*, unique; FLAGS - or a comma list of root (COMMAND runs as root, otherwise as RUN_USER through
# runuser) and reboot (the host restarts with $REBOOT_CMD, default systemctl reboot, once the stage succeeded);
# COMMAND, the rest of the line, runs under bash -c with stdin /dev/null, its output appended to its log and
# XNU_STATE_DIR=STATE_DIR exported. A trailing carriage return is removed from every line. STATE_DIR, an existing
# directory owned by root and not writable by group or others (else a stage could mark stages done or plant a symlink
# root appends to), holds: deadline (written by whoever starts the build: one line, the epoch second at which the host
# must power itself off, at most 720 minutes ahead), done/NAME (the stage's seconds), log/NAME.log (a header line with
# the UTC time and the attempt number before each attempt), attempts/NAME (how often the stage was started without
# returning, set back to 0 when it returns; above $MAX_ATTEMPTS, default 2, it fails without running, so a stage that
# takes the host down every time does not loop for ever), failed (NAME STATUS, or NAME attempts), finished and lock
# (one runner at a time); done/, log/ and attempts/ are made with mode 0755, and done/NAME, attempts/NAME, failed and
# finished get mode 0644: readable by everyone, written only by root.
# At every start, before anything else runs, it arms shutdown -P for the deadline, since a reboot drops an armed
# shutdown; it never cancels the shutdown it armed. After a failure it runs nothing until a person removes
# STATE_DIR/failed (and, after NAME attempts, STATE_DIR/attempts/NAME). Every stage must be safe to run twice: a stage
# that was running when the host went down is run again. The runner never deletes logs or state.
# Exit: 0 finished, or rebooting after a reboot stage; 1 a stage failed, its attempts are used up, or the deadline is
# already past (shutdown -P +1 armed, no stage run); 2 refused: wrong usage, not root, a STAGES_FILE unreadable, without
# stages or with a bad line, no directory STATE_DIR or not root's alone, no user RUN_USER, no deadline, not digits,
# more than 12 digits or more than 720 minutes ahead (nothing run, nothing written); 3 another runner holds the lock;
# otherwise the status of shutdown or $REBOOT_CMD when it failed.
set -euo pipefail
die() { echo "run-stages: $*" >&2; exit 2; }
U="usage: run-stages.sh STAGES_FILE STATE_DIR RUN_USER, or run-stages.sh --check STAGES_FILE"
if [ "${1-}" = --check ]; then [ $# = 2 ] || die "$U"; F=$2 CHECK=1
else [ $# = 3 ] || die "$U"; F=$1 ST=$2 RU=$3 CHECK=; fi
MAX=${MAX_ATTEMPTS:-2}
REBOOT_CMD=${REBOOT_CMD:-systemctl reboot}
[ -n "$CHECK" ] || [ "$(id -u)" = 0 ] || die "not root"
[ -f "$F" ] && [ -r "$F" ] || die "cannot read $F"
names=() flags=() cmds=() seen=' ' n=0
while IFS= read -r line || [ -n "$line" ]; do
  n=$((n + 1)) line=${line%$'\r'}
  read -r name fl cmd <<< "$line"
  [ -n "$name" ] && [[ $name != '#'* ]] || continue
  [[ $name =~ ^[a-z0-9][a-z0-9-]*$ ]] || die "$F:$n: bad stage name $name"
  [[ $seen != *" $name "* ]] || die "$F:$n: stage $name twice"
  [[ $fl =~ ^(-|(root|reboot)(,(root|reboot))*)$ ]] || die "$F:$n: bad flags '$fl' (- or a comma list of root, reboot)"
  [ -n "$cmd" ] || die "$F:$n: stage $name has no command"
  seen+="$name " names+=("$name") flags+=(",$fl,") cmds+=("$cmd")
done < "$F"
[ ${#names[@]} -gt 0 ] || die "no stage in $F"
[ -z "$CHECK" ] || { echo "run-stages: ${#names[@]} stages"; exit 0; }
[ -d "$ST" ] || die "no directory $ST"
read -r owner mode <<< "$(stat -c '%u %a' "$ST")"
[ "$owner" = 0 ] && [ $((8#$mode & 8#022)) = 0 ] || die "$ST is not owned by root or is writable by group or others"
id -u "$RU" > /dev/null 2>&1 || die "no user $RU"
[ -f "$ST/deadline" ] && deadline=$(< "$ST/deadline") && [[ $deadline =~ ^[0-9]+$ ]] ||
  die "no deadline in $ST/deadline (one line, the epoch second to power off at)"
[ ${#deadline} -le 12 ] && left=$((10#$deadline - $(date +%s))) && [ "$left" -le $((720 * 60)) ] ||
  die "the deadline $deadline in $ST/deadline is more than 720 minutes ahead (epoch seconds, not milliseconds?)"
[[ $MAX =~ ^[1-9][0-9]*$ ]] || die "MAX_ATTEMPTS $MAX is not a number above 0"

exec 9>> "$ST/lock"
flock -n 9 || { echo "run-stages: another runner holds $ST/lock" >&2; exit 3; }
if [ "$left" -le 0 ]; then
  shutdown -P +1
  echo "run-stages: the deadline $deadline is past: powering off in a minute, no stage run" >&2
  exit 1
fi
shutdown -P +$(((left + 59) / 60))
[ ! -e "$ST/finished" ] || { echo "run-stages: finished"; exit 0; }
if [ -e "$ST/failed" ]; then
  f=$(< "$ST/failed") r=$ST/failed; [[ $f != *' attempts' ]] || r+=" and $ST/attempts/${f%% *}"
  echo "run-stages: failed: $f (remove $r to run it again)" >&2; exit 1
fi

tmp=; trap 'rm -f "$tmp"' EXIT
put() {	# put FILE LINE: FILE holds LINE, written through a temporary file
  tmp=$(mktemp "$(dirname "$1")/.$(basename "$1").XXXXXX")
  printf '%s\n' "$2" > "$tmp"
  chmod 0644 "$tmp"
  mv -fT "$tmp" "$1"; tmp=
}
(umask 022 && mkdir -p "$ST/done" "$ST/log" "$ST/attempts")
export XNU_STATE_DIR=$ST
for i in "${!names[@]}"; do
  name=${names[i]} log=$ST/log/${names[i]}.log
  if [ -e "$ST/done/$name" ]; then echo "stage $name: done before"; continue; fi
  a=0; [ ! -e "$ST/attempts/$name" ] || a=$(< "$ST/attempts/$name")
  [[ $a =~ ^[0-9]+$ ]] || { echo "run-stages: $ST/attempts/$name holds '$a', not a count" >&2; exit 1; }
  a=$((a + 1)); put "$ST/attempts/$name" $a
  if [ $a -gt "$MAX" ]; then
    put "$ST/failed" "$name attempts"
    echo "stage $name: FAILED, started $((a - 1)) times already (MAX_ATTEMPTS $MAX), see $log;" \
      "remove $ST/failed and $ST/attempts/$name to run it again" >&2
    exit 1
  fi
  echo "== $(date -u +%Y-%m-%dT%H:%M:%SZ) attempt $a ==" >> "$log"
  t=$SECONDS s=0
  if [[ ${flags[i]} == *,root,* ]]; then bash -c "${cmds[i]}" < /dev/null >> "$log" 2>&1 9>&- || s=$?
  else runuser -u "$RU" -- bash -c "${cmds[i]}" < /dev/null >> "$log" 2>&1 9>&- || s=$?; fi
  t=$((SECONDS - t))
  put "$ST/attempts/$name" 0
  if [ $s != 0 ]; then
    put "$ST/failed" "$name $s"
    echo "stage $name: FAILED ($s) after $t s, see $log" >&2
    exit 1
  fi
  put "$ST/done/$name" $t
  echo "stage $name: ok in $t s"
  if [[ ${flags[i]} == *,reboot,* ]]; then sync; $REBOOT_CMD; echo "run-stages: reboot after $name"; exit 0; fi
done
put "$ST/finished" "${#names[@]} stages"
echo "run-stages: finished (${#names[@]} stages)"
