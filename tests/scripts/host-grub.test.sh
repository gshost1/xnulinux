#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/host-grub.sh on a made-up /etc/default/grub.d ($T/grub.d) and /boot/grub/grub.cfg ($T/grub.cfg).
# update-grub is a stand-in that writes down that it was called and, like the real one, writes $GRUB_CFG from the two
# files in $GRUB_D: a linux line with what 99-xnulinux.cfg adds to GRUB_CMDLINE_LINUX, and set default="${saved_entry}"
# only when 99-xnulinux-saved.cfg says GRUB_DEFAULT=saved. It fails (exit 5) while $T/update-grub-fails exists and
# leaves out the mem= words or the saved default while $T/update-grub-loses-mem or $T/update-grub-loses-saved exists.
# sudo, reboot, systemctl and shutdown are stand-ins too, so a call of one is seen and never made.
. "$(dirname "$0")/lib.sh"
S=$REPO/tools/cloud/host/host-grub.sh
D=$T/grub.d
C=$T/grub.cfg
stub update-grub <<'EOF2'
[ ! -e "$T/update-grub-fails" ] || exit 5
c=$(sed -n 's/^GRUB_CMDLINE_LINUX="\$GRUB_CMDLINE_LINUX \(.*\)"$/\1/p' "$GRUB_D/99-xnulinux.cfg")
[ ! -e "$T/update-grub-loses-mem" ] || c=
{ if grep -qx GRUB_DEFAULT=saved "$GRUB_D/99-xnulinux-saved.cfg" && [ ! -e "$T/update-grub-loses-saved" ]; then
    echo 'set default="${saved_entry}"'
  fi
  printf 'function savedefault {\n  saved_entry="${chosen}"\n  save_env saved_entry\n}\n'	# grub's header has this text with any default
  echo "menuentry 'Ubuntu' {"
  printf '\tlinux\t/boot/vmlinuz-7.0.0-generic root=UUID=0000 ro %s\n' "$c"
  echo '}'
} > "$GRUB_CFG"
EOF2
for c in sudo reboot systemctl shutdown; do stub $c < /dev/null; done
run() { : > "$T/calls"; GRUB_D=${DIR:-$D} GRUB_CFG=$C /bin/bash "$S" "$@" > "$T/out" 2> "$T/err"; s=$?; cat "$T/calls" >> "$T/all-calls"; }
want() {	# want MEM: $T/want.cfg and $T/want-saved.cfg, the two files as they must be
  printf 'GRUB_CMDLINE_LINUX="$GRUB_CMDLINE_LINUX mem=%s nokaslr log_buf_len=128M"\n' "$1" > "$T/want.cfg"
  printf 'GRUB_DEFAULT=saved\n' > "$T/want-saved.cfg"
}
holds() { cmp -s "$T/want.cfg" "$D/99-xnulinux.cfg" && cmp -s "$T/want-saved.cfg" "$D/99-xnulinux-saved.cfg"; }
last() { [ "$(tail -n 1 "$T/out")" = "$1" ]; }
updates() { [ "$(grep -c '^update-grub' "$T/calls")" = "$1" ]; }
mode644() { [ "$(ls -l "$1" | cut -c1-10)" = -rw-r--r-- ]; }
only_ours() { [ "$(LC_ALL=C ls -A "$D")" = "99-xnulinux-saved.cfg
99-xnulinux.cfg" ]; }

mkdir "$D"; want 23G; run 23G
check 'an empty grub.d, 23G: status 0' [ $s = 0 ]
check '... both files hold exactly the wanted lines' holds
check '... update-grub called once' updates 1
check '... the last line says a reboot is needed' last 'host-grub: changed: reboot needed'
check '... both files mode 0644' eval 'mode644 "$D/99-xnulinux.cfg" && mode644 "$D/99-xnulinux-saved.cfg"'
check '... no temporary file left' only_ours

run 23G
check 'the same again: status 0, the last line says unchanged' eval '[ $s = 0 ] && last "host-grub: unchanged"'
check '... update-grub not called' updates 0
check '... both files byte-identical' holds
check '... no temporary file left' only_ours

want 15G; run 15G
check '15G: status 0, the last line says a reboot is needed' eval '[ $s = 0 ] && last "host-grub: changed: reboot needed"'
check '... the cfg line says mem=15G, the saved file the same bytes' holds
check '... update-grub called once' updates 1
check '... no temporary file left' only_ours

E=$T/empty; mkdir "$E"
refused() {	# refused ARGUMENTS...: status 2, one line on stderr, no update-grub, nothing written
  DIR=$E run "$@"; [ $s = 2 ] && [ ! -s "$T/calls" ] && [ "$(wc -l < "$T/err")" -eq 1 ] && [ -z "$(ls -A "$E")" ]
}
check 'no argument: refused' refused
check '23: refused' refused 23
check '23g: refused' refused 23g
check '0G: refused' refused 0G
check '"23G; reboot": refused' refused '23G; reboot'
check 'two arguments: refused' refused 23G 15G
DIR=$T/no-such-dir run 23G
check 'GRUB_D a missing directory: status 2, one line, no update-grub, no directory made' \
  eval '[ $s = 2 ] && [ ! -s "$T/calls" ] && [ "$(wc -l < "$T/err")" -eq 1 ] && [ ! -e "$T/no-such-dir" ]'

: > "$T/update-grub-fails"; run 31G; rm "$T/update-grub-fails"
check 'update-grub failing (exit 5): status 5, the status of update-grub' [ $s = 5 ]
check '... and no "changed" line' not grep -q 'host-grub: changed' "$T/out"
check '... no temporary file left' only_ours
want 31G; run 31G
check 'the same again after the failure: status 0, the last line says a reboot is needed' \
  eval '[ $s = 0 ] && last "host-grub: changed: reboot needed"'
check '... update-grub called again' updates 1
check '... both files hold the 31G lines' holds

want 23G; run 23G; rm "$C"; run 23G
check 'files right, no grub.cfg: status 0, the last line says a reboot is needed' \
  eval '[ $s = 0 ] && last "host-grub: changed: reboot needed"'
check '... update-grub called once' updates 1
check '... grub.cfg written' [ -f "$C" ]

cfg() {	# cfg MEM: a grub.cfg as update-grub writes it, with mem=MEM and the saved default
  printf 'set default="${saved_entry}"\nmenuentry x {\n\tlinux\t/boot/vmlinuz root=UUID=0000 ro mem=%s nokaslr log_buf_len=128M\n}\n' "$1" > "$C"
}
cfg 15G; run 23G
check 'files right, grub.cfg with mem=15G: status 0, the last line says a reboot is needed' \
  eval '[ $s = 0 ] && last "host-grub: changed: reboot needed"'
check '... update-grub called once' updates 1
cfg 230G; run 23G
check 'files right, grub.cfg with mem=230G (not the whole word mem=23G): the last line says a reboot is needed' \
  eval '[ $s = 0 ] && last "host-grub: changed: reboot needed"'
check '... update-grub called once' updates 1

lost() {	# lost WHAT: update-grub leaves WHAT out of grub.cfg, on a run that finds the files right
  cfg 15G; : > "$T/update-grub-loses-$1"; run 23G; rm "$T/update-grub-loses-$1"
  [ $s = 1 ] && [ "$(grep -c '^update-grub' "$T/calls")" = 1 ] && [ "$(wc -l < "$T/err")" -eq 1 ] &&
    grep -q 'override' "$T/err" && not grep -q 'host-grub: changed' "$T/out"
}
check 'update-grub leaves out the saved default: status 1, one line on stderr' lost saved
check '... it names the saved default and not the mem= line' eval 'grep -q "saved default" "$T/err" && not grep -q "mem=" "$T/err"'
check 'update-grub leaves out the mem= words: status 1, one line on stderr' lost mem
check '... it names the mem= line and not the saved default' eval 'grep -q "mem=23G" "$T/err" && not grep -q "saved default" "$T/err"'

run 23G
check 'a good run after that: status 0, the last line says a reboot is needed' \
  eval '[ $s = 0 ] && last "host-grub: changed: reboot needed"'
run 23G
check 'after a full good run, the same again: status 0, the last line says unchanged' \
  eval '[ $s = 0 ] && last "host-grub: unchanged"'
check '... update-grub not called' updates 0
run 23G
check '... and again: unchanged, update-grub not called' eval 'last "host-grub: unchanged" && updates 0'

F=$T/dir-target; mkdir -p "$F/99-xnulinux-saved.cfg"
DIR=$F run 23G
check 'a directory at 99-xnulinux-saved.cfg: status 2, one line, no update-grub' \
  eval '[ $s = 2 ] && [ ! -s "$T/calls" ] && [ "$(wc -l < "$T/err")" -eq 1 ]'
check '... nothing written' eval '[ "$(ls -A "$F")" = 99-xnulinux-saved.cfg ] && [ -z "$(ls -A "$F/99-xnulinux-saved.cfg")" ]'
check 'no run called sudo, reboot, systemctl or shutdown' not grep -Eq '^(sudo|reboot|systemctl|shutdown)( |$)' "$T/all-calls"
finish
