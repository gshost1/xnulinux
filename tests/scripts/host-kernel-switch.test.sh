#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# tools/cloud/host/host-kernel-switch.sh on a made-up grub.cfg. grub-set-default, grub-reboot and grub-editenv are
# stand-ins that write down how they were called; grub-set-default fails while $T/set-default-fails exists.
. "$(dirname "$0")/lib.sh"
S=$REPO/tools/cloud/host/host-kernel-switch.sh
U=11111111-2222-3333-4444-555555555555
stub grub-set-default <<'EOF'
[ ! -e "$T/set-default-fails" ] || exit 1
EOF
stub grub-reboot < /dev/null
stub grub-editenv <<'EOF'
echo "next_entry=$*"
EOF
cfg() {	# cfg [SED-EXPRESSION]: $T/grub.cfg, the fixture changed by SED-EXPRESSION
  sed -e "${1:-}" > "$T/grub.cfg" <<'EOF'
menuentry 'Ubuntu' --class ubuntu $menuentry_id_option 'gnulinux-simple-11111111-2222-3333-4444-555555555555' {
submenu 'Advanced options for Ubuntu' $menuentry_id_option 'gnulinux-advanced-11111111-2222-3333-4444-555555555555' {
	menuentry 'Ubuntu, with Linux 7.0.0-1018-generic' --class ubuntu $menuentry_id_option 'gnulinux-7.0.0-1018-generic-advanced-11111111-2222-3333-4444-555555555555' {
	menuentry 'Ubuntu, with Linux 7.0.0-1018-generic (recovery mode)' --class ubuntu $menuentry_id_option 'gnulinux-7.0.0-1018-generic-recovery-11111111-2222-3333-4444-555555555555' {
	menuentry 'Ubuntu, with Linux 7.0.14-16k' --class ubuntu $menuentry_id_option 'gnulinux-7.0.14-16k-advanced-11111111-2222-3333-4444-555555555555' {
	menuentry 'Ubuntu, with Linux 7.0.14-16k (recovery mode)' --class ubuntu $menuentry_id_option 'gnulinux-7.0.14-16k-recovery-11111111-2222-3333-4444-555555555555' {
	menuentry 'Ubuntu, with Linux 7.0.14-16k.old' --class ubuntu $menuentry_id_option 'gnulinux-7.0.14-16k.old-advanced-11111111-2222-3333-4444-555555555555' {
EOF
}
run() { : > "$T/calls"; GRUB_CFG=${CFG:-$T/grub.cfg} /bin/bash "$S" "$@" > "$T/out" 2> "$T/err"; s=$?; }
refused() { [ $s = 2 ] && [ ! -s "$T/calls" ] && [ "$(wc -l < "$T/err")" -eq 1 ]; }

cfg; run 7.0.0-1018-generic 7.0.14-16k
check 'default 7.0.0-1018-generic, next boot 7.0.14-16k: status 0' [ $s = 0 ]
check '... grub-set-default, grub-reboot (the 16k entry, not .old), then grub-editenv list, with exactly these ids' \
  [ "$(cat "$T/calls")" = "grub-set-default gnulinux-advanced-$U>gnulinux-7.0.0-1018-generic-advanced-$U
grub-reboot gnulinux-advanced-$U>gnulinux-7.0.14-16k-advanced-$U
grub-editenv list" ]
check '... and the last line says what was set' \
  [ "$(tail -n 1 "$T/out")" = 'host-kernel-switch: default 7.0.0-1018-generic, next boot 7.0.14-16k' ]

run 7.0.14-16k 7.0.14-16k
check 'the same kernel twice: status 0' [ $s = 0 ]
check '... grub-set-default and grub-reboot both called with its entry' \
  [ "$(grep -c "^grub-[a-z-]* gnulinux-advanced-$U>gnulinux-7.0.14-16k-advanced-$U\$" "$T/calls")" = 2 ]

run 7.0.0-1018-generic 7.0.15-16k
check 'a kernel not in grub.cfg: status 2, one line naming it, no grub command' refused
check '... (the line names 7.0.15-16k)' grep -q '7\.0\.15-16k' "$T/err"

cfg "/'gnulinux-7.0.14-16k-advanced-/d"; run 7.0.0-1018-generic 7.0.14-16k
check 'only the .old entry of 7.0.14-16k: refused, no grub command' refused

cfg '/^submenu/d'; run 7.0.0-1018-generic 7.0.14-16k
check 'no submenu line: refused, no grub command' refused

cfg; run 7.0.0-1018-generic
check 'the second argument missing: refused' refused
run 7.0.0-1018-generic ''
check 'the second argument empty: refused' refused
CFG=$T/no-such-grub.cfg run 7.0.0-1018-generic 7.0.14-16k
check 'an unreadable GRUB_CFG: refused' refused

cfg '/gnulinux-7.0.14-16k-advanced-/p'; run 7.0.0-1018-generic 7.0.14-16k
check 'the same entry line twice: refused, no grub command' refused

cfg; : > "$T/set-default-fails"; run 7.0.0-1018-generic 7.0.14-16k; rm "$T/set-default-fails"
check 'grub-set-default failing: status not 0' [ $s != 0 ]
check '... and grub-reboot not called' not called '^grub-reboot'

check 'the script calls no reboot, systemctl or shutdown (grub-reboot aside)' \
  eval '[ -f "$S" ] && ! grep -v "^[[:space:]]*#" "$S" | grep -Eq "(^|[^-[:alnum:]_])reboot([[:space:]]|\$)|systemctl|shutdown"'
finish
