#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# The ticket-lock XPD filter as patch 0032 writes it into osfmk/kern/lock_ticket.c: apply the series' hunks for that
# file to an unpatched XNU tree's file, compile its helpers, lck_ticket_init and every lock/unlock site verbatim with
# user-space stubs, and run the mask/group/path matrix against the real xpd.h ring: the records, the padding word while
# the lock is held, and what is already done when the release store happens. A missing filter piece fails the run but
# does not stop it, so older code fails on its behaviour too. A few seconds.
#   tests/xnu-patches/xpd-lockfilter.sh XNU_BASE [REPO]     CC names the compiler (cc)
set -eu
here=$(cd "$(dirname "$0")" && pwd)
if [ $# -lt 1 ]; then
	echo "usage: $0 XNU_BASE [REPO]" >&2
	exit 2
fi
base=$(cd "$1" && pwd)
repo=$(cd "${2:-$here/../..}" && pwd)
for f in "$base/osfmk/kern/lock_ticket.c" "$base/osfmk/kern/ticket_lock.h"; do
	[ -f "$f" ] || { echo "$f: missing" >&2; exit 2; }
done
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/xnu/osfmk/kern"
cp "$base/osfmk/kern/lock_ticket.c" "$tmp/xnu/osfmk/kern/lock_ticket.c"
applied=0
for p in "$repo"/xnu-patches/[0-9]*.patch; do
	if grep -q '^diff --git a/osfmk/kern/lock_ticket.c ' "$p"; then
		(cd "$tmp/xnu" && git apply --include=osfmk/kern/lock_ticket.c "$p")
		echo "applied $(basename "$p")"
		applied=$((applied + 1))
	fi
done
[ "$applied" -gt 0 ] || { echo "FAIL  no series patch touches osfmk/kern/lock_ticket.c"; exit 1; }
src_rc=0
python3 - "$base" "$tmp/xnu/osfmk/kern/lock_ticket.c" "$tmp/xpd_lockfilter_fragment.h" <<'PY' || src_rc=$?
import re
import sys

base, patched_path, fragment_path = sys.argv[1:4]
text = open(patched_path, encoding="utf-8").read()
base_header = open(base + "/osfmk/kern/ticket_lock.h", encoding="utf-8").read()
base_lock = open(base + "/osfmk/kern/lock_ticket.c", encoding="utf-8").read()
errors = []

layout = re.search(
    r"uint32_t\s+__lck_ticket_unused\s*:\s*24;\s*"
    r"uint32_t\s+lck_ticket_type\s*:\s*8;\s*"
    r"uint32_t\s+lck_ticket_padding;\s*"
    r"hw_lck_ticket_t\s+tu;",
    base_header,
)
if not layout:
    errors.append("base ticket_lock.h does not put lck_ticket_padding in its own word before tu")
padding_writes = [
    line.strip() for line in base_lock.splitlines()
    if re.search(r"lck_ticket_padding\s*(?:=|\|=|&=|\+\+|--)", line)
]
if padding_writes:
    errors.append("base lock_ticket.c writes lck_ticket_padding: " + "; ".join(padding_writes))


def function_span(src, name):
    match = re.search(r"(?m)^" + re.escape(name) + r"\s*\(", src)
    if not match:
        return None
    opening = src.index("{", match.end())
    depth = 0
    for pos in range(opening, len(src)):
        if src[pos] == "{":
            depth += 1
        elif src[pos] == "}":
            depth -= 1
            if depth == 0:
                return match.start(), pos + 1
    raise ValueError(name + ": unbalanced braces")


def full_span(name):
    span = function_span(text, name)
    if span is None:
        return None
    start, end = span
    start = text.rfind("\n", 0, start) + 1
    while start > 0:
        previous_end = start - 1
        previous_start = text.rfind("\n", 0, previous_end) + 1
        line = text[previous_start:previous_end]
        if not line.strip() or line.startswith("#"):
            break
        start = previous_start
    return start, end


# Pieces of the filter; a missing one is a failure, and a stand-in is compiled for it so that the behaviour matrix
# still runs against the code that lacks it.
standins = []
if not re.search(r"(?m)^#define\s+LCK_TICKET_XPD_PAD_TRACE\b", text):
    errors.append("patched lock_ticket.c does not define LCK_TICKET_XPD_PAD_TRACE")
    standins.append("#define LCK_TICKET_XPD_PAD_TRACE 1u")
if not re.search(r"(?m)^#define\s+LCK_TICKET_XPD_PAD_HELD\b", text):
    errors.append("patched lock_ticket.c does not define LCK_TICKET_XPD_PAD_HELD")
    standins.append("#define LCK_TICKET_XPD_PAD_HELD 2u")
if not re.search(r"(?m)^static\s+uint32_t\s+lck_ticket_xpd_mask\b", text):
    errors.append("patched lock_ticket.c does not define lck_ticket_xpd_mask")
    standins.append("static uint32_t lck_ticket_xpd_mask;")
if function_span(text, "lck_ticket_xpd_init") is None:
    errors.append("patched lock_ticket.c does not define lck_ticket_xpd_init")
    standins.append("static void lck_ticket_xpd_init(void) {}\nSTARTUP(LOCKS, STARTUP_RANK_FIRST, lck_ticket_xpd_init);")
elif not re.search(r"STARTUP\s*\(\s*LOCKS\s*,\s*STARTUP_RANK_FIRST\s*,\s*lck_ticket_xpd_init\s*\)", text):
    errors.append("xpd_locks is not parsed at STARTUP(LOCKS, STARTUP_RANK_FIRST)")
for helper in ("lck_ticket_xpd_emit_acq", "lck_ticket_xpd_emit_rel"):
    if function_span(text, helper) is None:
        errors.append("patched lock_ticket.c does not define " + helper)

# The helpers run as they are, from the first filter definition to the last helper; then lck_ticket_init and every
# site that takes or drops a ticket lock, so the matrix drives the real call sites and their order.
helpers = [full_span(name) for name in ("lck_ticket_xpd_token", "lck_ticket_xpd_emit",
                                        "lck_ticket_xpd_emit_acq", "lck_ticket_xpd_emit_rel")]
sites = ["lck_ticket_init", "lck_ticket_contended", "lck_ticket_lock_internal", "lck_ticket_lock_try_internal",
         "lck_ticket_unlock_nopreempt", "lck_ticket_unlock"]
fatal = [name for name, span in zip(("lck_ticket_xpd_token", "lck_ticket_xpd_emit"), helpers[:2]) if span is None]
fatal += [name for name in sites if function_span(text, name) is None]
if fatal:
    for error in errors:
        print("FAIL  " + error)
    print("FAIL  patched lock_ticket.c has no definition of " + ", ".join(fatal) + "; nothing to run")
    sys.exit(1)

helper_start = min(span[0] for span in helpers if span)
first_define = re.search(r"(?m)^#define\s+LCK_TICKET_XPD_PAD_", text)
if first_define and first_define.start() < helper_start:
    helper_start = first_define.start()
helper_end = max(span[1] for span in helpers if span)
fragment = "\n".join(standins) + "\n" + text[helper_start:helper_end] + "\n"
for name in sites:
    start, end = full_span(name)
    fragment += "\n" + text[start:end] + "\n"
with open(fragment_path, "w", encoding="utf-8") as output:
    output.write(fragment)

if errors:
    for error in errors:
        print("FAIL  " + error)
    sys.exit(3)
print("ok    filter pieces, STARTUP rank and padding layout")
PY
case $src_rc in
0 | 3) ;;
*) exit "$src_rc" ;;
esac
"${CC:-cc}" -std=c11 -O2 -Wall -Wextra -Werror -I"$tmp" -I"$repo/xnu-patches/include" \
	-o "$tmp/xpd-lockfilter" "$here/xpd_lockfilter_test.c"
echo "== ${CC:-cc} -std=c11 -O2"
run_rc=0
"$tmp/xpd-lockfilter" || run_rc=$?
[ "$src_rc" -eq 0 ] && [ "$run_rc" -eq 0 ]
