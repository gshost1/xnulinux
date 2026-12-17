#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Mutation check for xpd-lockfilter.sh: apply the series' lock_ticket.c hunks to an unpatched XNU tree's file, break
# the XPD lock filter in one place at a time, and run the test on each mutant through a scratch copy of xnu-patches/
# whose only lock_ticket.c patch is that mutant. One line per mutant, "caught" or "SURVIVED"; a mutant counts as caught
# only when the test compiled and ran and reported failed checks. Exits 1 if any survives. Under a minute.
#   tests/xnu-patches/xpd-lockfilter-mutants.sh XNU_BASE [REPO]     CC names the compiler (cc)
set -eu
here=$(cd "$(dirname "$0")" && pwd)
if [ $# -lt 1 ]; then
	echo "usage: $0 XNU_BASE [REPO]" >&2
	exit 2
fi
base=$(cd "$1" && pwd)
repo=$(cd "${2:-$here/../..}" && pwd)
[ -f "$base/osfmk/kern/lock_ticket.c" ] || { echo "$base/osfmk/kern/lock_ticket.c: missing" >&2; exit 2; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/xnu/osfmk/kern"
cp "$base/osfmk/kern/lock_ticket.c" "$tmp/xnu/osfmk/kern/lock_ticket.c"
for p in "$repo"/xnu-patches/[0-9]*.patch; do
	if grep -q '^diff --git a/osfmk/kern/lock_ticket.c ' "$p"; then
		(cd "$tmp/xnu" && git apply --include=osfmk/kern/lock_ticket.c "$p")
	fi
done
python3 - "$base/osfmk/kern/lock_ticket.c" "$tmp/xnu/osfmk/kern/lock_ticket.c" "$tmp" <<'PY'
import difflib
import os
import sys

base_path, patched_path, out = sys.argv[1:4]
base = open(base_path, encoding="utf-8").read()
patched = open(patched_path, encoding="utf-8").read()

HELD_SET = "\ttlock->lck_ticket_padding |= LCK_TICKET_XPD_PAD_HELD;\n"
SALT_LOAD = "\tsalt = linux64_xpd_token_salt;\n"
SALT_CHECK = (SALT_LOAD +
              "\tif (salt == 0 || linux64_xpd_ring() == 0) {\n"
              "\t\treturn;\n"
              "\t}\n")
REL_NOPREEMPT = ("\tlck_ticket_xpd_emit_rel(XPD_K_LOCK_REL, tlock);\n"
                 "\thw_lck_ticket_unlock_internal_nopreempt(&tlock->tu, memory_order_release);\n")
REL_UNLOCK = ("\tlck_ticket_xpd_emit_rel(XPD_K_LOCK_REL, tlock);\n"
              "\thw_lck_ticket_unlock_internal(&tlock->tu);\n")
TRY_ACQ = ("\tlck_ticket_xpd_emit_acq(XPD_K_LOCK_ACQ, tlock, 0);\n"
           "\tlck_grp_ticket_update_held(&tlock->tu LCK_GRP_ARG(grp));\n"
           "\treturn true;\n")

# name, what it breaks, text in the patched file (must occur exactly once), replacement
mutants = [
    ("M1", "unfiltered REL in lck_ticket_unlock_nopreempt",
     REL_NOPREEMPT, REL_NOPREEMPT.replace("lck_ticket_xpd_emit_rel(XPD_K_LOCK_REL, tlock)",
                                          "lck_ticket_xpd_emit(XPD_K_LOCK_REL, tlock, 0)")),
    ("M2", "PAD_HELD is not cleared on release",
     "\ttlock->lck_ticket_padding &= ~LCK_TICKET_XPD_PAD_HELD;\n", ""),
    ("M3", "PAD_HELD set before the salt/ring check",
     SALT_CHECK + HELD_SET, HELD_SET + SALT_CHECK),
    ("M4", "REL ignores PAD_HELD",
     "\tif (!(tlock->lck_ticket_padding & LCK_TICKET_XPD_PAD_HELD)) {\n\t\treturn;\n\t}\n", ""),
    ("M5", "workq is tagged under mask 0",
     "if ((lck_ticket_xpd_mask & 1u) && grp != LCK_GRP_NULL &&", "if (grp != LCK_GRP_NULL &&"),
    ("M6", "every group is tagged",
     "grp != LCK_GRP_NULL &&\n\t    strcmp(grp->lck_grp_name, \"workq\") == 0)", "grp != LCK_GRP_NULL)"),
    ("M7", "contended ACQ with a1=0",
     "lck_ticket_xpd_emit_acq(XPD_K_LOCK_ACQ, tlock, 1);", "lck_ticket_xpd_emit_acq(XPD_K_LOCK_ACQ, tlock, 0);"),
    ("M8", "REL emitted after the release store in lck_ticket_unlock",
     REL_UNLOCK, "".join(reversed(REL_UNLOCK.splitlines(keepends=True)))),
    ("M9", "waited acquire not emitted for an untagged lock",
     "if (a1 == 0 && !(tlock->lck_ticket_padding & LCK_TICKET_XPD_PAD_TRACE) &&",
     "if (!(tlock->lck_ticket_padding & LCK_TICKET_XPD_PAD_TRACE) &&"),
    ("M10", "mask 2 does not trace every lock",
     " &&\n\t    !(lck_ticket_xpd_mask & 2u)) {", ") {"),
    ("M11", "PAD_HELD set even when no ring is attached",
     "if (salt == 0 || linux64_xpd_ring() == 0) {", "if (salt == 0) {"),
    ("M12", "REL after the release store in lck_ticket_unlock_nopreempt",
     REL_NOPREEMPT, "".join(reversed(REL_NOPREEMPT.splitlines(keepends=True)))),
    ("M13", "unfiltered ACQ in lck_ticket_lock_try_internal",
     TRY_ACQ, TRY_ACQ.replace("lck_ticket_xpd_emit_acq(XPD_K_LOCK_ACQ, tlock, 0)",
                              "lck_ticket_xpd_emit(XPD_K_LOCK_ACQ, tlock, 0)")),
    ("M14", "xpd_locks boot-arg ignored",
     "\tPE_parse_boot_argn(\"xpd_locks\", &lck_ticket_xpd_mask, sizeof(lck_ticket_xpd_mask));\n", ""),
    ("M15", "default mask 2",
     "static uint32_t lck_ticket_xpd_mask = 1u;", "static uint32_t lck_ticket_xpd_mask = 2u;"),
    ("M16", "ACQ consumes a ring sequence number when the salt is 0",
     SALT_CHECK + HELD_SET, SALT_CHECK.replace(SALT_LOAD, SALT_LOAD +
         "\tif (salt == 0 && linux64_xpd_ring()) linux64_xpd_ring()->seq++;\n") + HELD_SET),
    ("M17", "ACQ dropped once the ring holds 4 records",
     SALT_CHECK + HELD_SET, SALT_CHECK.replace(SALT_LOAD, SALT_LOAD +
         "\tif (linux64_xpd_ring() && linux64_xpd_ring()->head >= 4) return;\n") + HELD_SET),
]

bad = [name for name, _, old, _ in mutants if patched.count(old) != 1]
if bad:
    print("mutants that no longer match the patched lock_ticket.c exactly once: " + ", ".join(bad))
    sys.exit(1)
patches = os.path.join(out, "patches")
os.makedirs(patches)
with open(os.path.join(out, "mutants.txt"), "w", encoding="utf-8") as listing:
    for name, what, old, new in [("M0", "unmutated", "", "")] + mutants:
        mutant = patched.replace(old, new, 1) if old else patched
        diff = difflib.unified_diff(base.splitlines(keepends=True), mutant.splitlines(keepends=True),
                                    "a/osfmk/kern/lock_ticket.c", "b/osfmk/kern/lock_ticket.c")
        with open(os.path.join(patches, name + ".patch"), "w", encoding="utf-8") as patch:
            patch.write("diff --git a/osfmk/kern/lock_ticket.c b/osfmk/kern/lock_ticket.c\n" + "".join(diff))
        listing.write(name + "\t" + what + "\n")
PY
survived=0
while IFS=$'\t' read -r name what; do
	mrepo="$tmp/repo-$name"
	mkdir -p "$mrepo/xnu-patches"
	ln -s "$repo/xnu-patches/include" "$mrepo/xnu-patches/include"
	cp "$tmp/patches/$name.patch" "$mrepo/xnu-patches/0001-mutant.patch"
	rc=0
	bash "$here/xpd-lockfilter.sh" "$base" "$mrepo" >"$tmp/$name.log" 2>&1 || rc=$?
	ran=$(grep -E '^[0-9]+ of [0-9]+ checks failed$' "$tmp/$name.log" || true)
	if [ "$name" = M0 ]; then
		if [ "$rc" -ne 0 ]; then
			echo "M0 (unmutated) fails the test, so no mutant result means anything:"
			cat "$tmp/$name.log"
			exit 2
		fi
		echo "M0   passes   unmutated ($ran)"
	elif [ -z "$ran" ]; then
		echo "$name did not build or run, so it says nothing about the test:"
		cat "$tmp/$name.log"
		exit 2
	elif [ "$rc" -ne 0 ] && [ "${ran%% *}" -gt 0 ]; then
		printf '%-4s caught   %s (%s; first: %s)\n' "$name" "$what" "$ran" \
			"$(grep -m1 '^FAIL' "$tmp/$name.log" | cut -c7-)"
	else
		printf '%-4s SURVIVED %s\n' "$name" "$what"
		survived=$((survived + 1))
	fi
done <"$tmp/mutants.txt"
echo "$survived mutant(s) survived"
[ "$survived" -eq 0 ]
