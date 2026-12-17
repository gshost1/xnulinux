#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# host-kernel-switch.sh DEFAULT_KVER ONCE_KVER: (on the host, as root) make the Linux kernel DEFAULT_KVER grub's saved
# default and ONCE_KVER the kernel of the next boot only, so any later boot comes back on DEFAULT_KVER (the stock 4 KB
# kernel the macOS disk is built on, and the 16 KB kernel the hosted system runs on). Both are entries of grub's
# "Advanced options" submenu, their ids read from $GRUB_CFG (default /boot/grub/grub.cfg). Runs grub-set-default,
# grub-reboot and grub-editenv list. It does not restart the host: the caller does.
# Exit: 0 both set; 2 wrong usage, or the submenu or an entry not found exactly once (no grub command run); otherwise
# the status of the grub command that failed.
set -euo pipefail
die() { echo "host-kernel-switch: $*" >&2; exit 2; }
[ $# = 2 ] && [ -n "$1" ] && [ -n "$2" ] || die "usage: host-kernel-switch.sh DEFAULT_KVER ONCE_KVER"
CFG=${GRUB_CFG:-/boot/grub/grub.cfg}
[ -f "$CFG" ] && [ -r "$CFG" ] || die "cannot read $CFG"

one() {	# one KIND PREFIX: the id of the one KIND (submenu, menuentry) line in $CFG whose id starts with PREFIX
  local line id found=
  while IFS= read -r line || [ -n "$line" ]; do
    line=${line#"${line%%[![:space:]]*}"}
    [[ $line == "$1 "*"\$menuentry_id_option '"* ]] || continue
    id=${line#*"\$menuentry_id_option '"}; id=${id%%"'"*}
    [[ $id == "$2"* ]] || continue
    [ -z "$found" ] || die "more than one $1 with id $2... in $CFG"
    found=$id
  done < "$CFG"
  [ -n "$found" ] || die "no $1 with id $2... in $CFG"
  echo "$found"
}
SUB=$(one submenu gnulinux-advanced-) || exit
E_DEFAULT=$(one menuentry "gnulinux-$1-advanced-") || exit
E_ONCE=$(one menuentry "gnulinux-$2-advanced-") || exit

grub-set-default "$SUB>$E_DEFAULT"
grub-reboot "$SUB>$E_ONCE"
grub-editenv list
echo "host-kernel-switch: default $1, next boot $2"
