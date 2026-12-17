#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# host-grub.sh LINUX_MEM: (on the host, as root) the two grub settings xnulinux needs, in $GRUB_D (default
# /etc/default/grub.d): 99-xnulinux.cfg puts mem=LINUX_MEM (Linux leaves the RAM above it alone), nokaslr (see
# scripts/vm-install-fki-service.sh) and log_buf_len=128M on Linux's command line; 99-xnulinux-saved.cfg sets
# GRUB_DEFAULT=saved, so host-kernel-switch.sh's grub-set-default and grub-reboot take effect. A file that already holds
# its line is left as it is. What counts is the generated $GRUB_CFG (default /boot/grub/grub.cfg): it has the settings
# when a linux line carries the words mem=LINUX_MEM, nokaslr and log_buf_len=128M and it has the line
# set default="${saved_entry}" (grub writes it only when GRUB_DEFAULT=saved reached it; the bare text saved_entry is
# in every grub.cfg, in the header's savedefault function). When a file was written or
# $GRUB_CFG lacks a setting, update-grub runs once and $GRUB_CFG is checked again; "unchanged" means both files held
# their lines and $GRUB_CFG already had the settings, so a rerun after a failed update-grub runs it again. It never
# restarts the host.
# Exit: 0 (the last line says "unchanged" or "changed: reboot needed"); 1 $GRUB_CFG still lacks a setting after
# update-grub; 2 wrong usage, no $GRUB_D, or something other than a regular file or a symlink at one of the two paths
# (nothing written); otherwise the status of update-grub.
set -euo pipefail
die() { echo "host-grub: $*" >&2; exit 2; }
[ $# = 1 ] && [[ $1 =~ ^[1-9][0-9]*G$ ]] || die "usage: host-grub.sh LINUX_MEM (for example 23G)"
D=${GRUB_D:-/etc/default/grub.d}
CFG=${GRUB_CFG:-/boot/grub/grub.cfg}
[ -d "$D" ] || die "no directory $D"
for f in 99-xnulinux.cfg 99-xnulinux-saved.cfg; do
  [ -L "$D/$f" ] || [ -f "$D/$f" ] || [ ! -e "$D/$f" ] || die "$D/$f is not a regular file"
done
tmp=; trap 'rm -f "$tmp"' EXIT
changed=
put() {	# put FILE LINE: $D/FILE holds exactly LINE, written through a temporary file when it did not
  printf '%s\n' "$2" | cmp -s - "$D/$1" && return
  tmp=$(mktemp "$D/.$1.XXXXXX")
  printf '%s\n' "$2" > "$tmp"
  chmod 0644 "$tmp"
  mv -fT "$tmp" "$D/$1"
  changed=1
}
lacks() {	# lacks MEM: sets miss to what $CFG lacks of the two settings, empty when it has both
  miss=
  [ -f "$CFG" ] || { miss="(a) and (b): there is no $CFG"; return; }
  awk -v m="mem=$1" '$1 == "linux" { a = b = c = 0
      for (i = 2; i <= NF; i++) { if ($i == m) a = 1; if ($i == "nokaslr") b = 1; if ($i == "log_buf_len=128M") c = 1 }
      if (a && b && c) { f = 1; exit } }
    END { exit !f }' "$CFG" || miss="(a) a linux line with mem=$1 nokaslr log_buf_len=128M"
  grep -qE '^[[:space:]]*set default="\$\{saved_entry\}"[[:space:]]*$' "$CFG" || miss="${miss:+$miss and }(b) the saved default (no set default=\"\${saved_entry}\")"
}
put 99-xnulinux.cfg 'GRUB_CMDLINE_LINUX="$GRUB_CMDLINE_LINUX mem='"$1"' nokaslr log_buf_len=128M"'
put 99-xnulinux-saved.cfg 'GRUB_DEFAULT=saved'
lacks "$1"
[ -n "$changed$miss" ] || { echo "host-grub: unchanged"; exit 0; }
update-grub
lacks "$1"
[ -z "$miss" ] || { echo "host-grub: after update-grub, $CFG still lacks $miss (a later file in $D may override ours)" >&2; exit 1; }
echo "host-grub: changed: reboot needed"
