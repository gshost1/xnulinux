#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# xnu-patches' vm_free_lifo patch against a committed k27 XNU tree: before it a regular free page enters at the tail;
# after it the entry side is exactly the tunable's condition, the grab side still takes from the head, the tunable
# defaults off, and nothing else uses it.
#   tests/xnu-patches/free-lifo.sh [XNU_TREE [REPO]]     XNU_TREE defaults to XNU_SRC; nothing is fetched
set -eu
here=$(cd "$(dirname "$0")" && pwd)
tree=${1:-${XNU_SRC:-}}
repo=${2:-$(cd "$here/../.." && pwd)}
if [ -z "$tree" ]; then
	echo "SKIP: no XNU tree (argument or XNU_SRC: the k27 tree scripts/vm-xnu-build.sh makes, ~/w/dvm/out/k27/xnu)"
	exit 0
fi
if ! git -C "$tree" rev-parse --git-dir >/dev/null 2>&1; then
	echo "FAIL: $tree is not a git repository"
	exit 1
fi
echo "k27 tree: $(git -C "$tree" rev-parse 'HEAD^{tree}')"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/x"
git -C "$tree" archive HEAD | tar -x -C "$tmp/x"

lifo=
nlifo=0
for p in "$repo"/xnu-patches/*.patch; do
	if grep -qF 'vm_free_lifo' "$p"; then
		lifo=$p
		nlifo=$((nlifo + 1))
	fi
done
if [ "$nlifo" -ne 1 ]; then
	echo "FAIL: expected exactly one xnu-patches/*.patch containing vm_free_lifo, found $nlifo"
	exit 1
fi

fail_diff() {
	printf 'FAIL: %s\nexpected:\n%s\ngot:\n%s\n' "$1" "$2" "$3"
	exit 1
}

assignments() {
	awk '
		/^vm_page_free_queue_enter\(vm_memory_class_t/ { body = 1; label = "before the switch" }
		body && /^}/ { exit }
		body {
			if ($0 ~ /^[[:space:]]*(case[[:space:]][^:]*:|default:)/) {
				label = $0
				sub(/^[[:space:]]*/, "", label)
				sub(/[[:space:]]*$/, "", label)
				sub(/:$/, "", label)
			}
			rest = " " $0 " "
			while (match(rest, /[^A-Za-z0-9_]enter_first[[:space:]]*([-+*\/%&|^]|<<|>>)?=[^=]/)) {
				m = substr(rest, RSTART, RLENGTH)
				i = index(m, "enter_first") + length("enter_first")
				e = index(substr(m, i), "=")
				op = substr(m, i, e)
				gsub(/[[:space:]]/, "", op)
				rhs = substr(rest, RSTART + i - 1 + e)
				while (rhs !~ /;/) {
					if ((getline line) <= 0)
						break
					sub(/^[[:space:]]*/, "", line)
					rhs = rhs " " line
				}
				rest = rhs
				sub(/^[^;]*;/, "", rest)
				sub(/;.*/, "", rhs)
				gsub(/[[:space:]]+/, " ", rhs)
				sub(/^ /, "", rhs)
				sub(/ $/, "", rhs)
				print label ": " (op == "=" ? "" : op " ") rhs
			}
		}
	' "$tmp/x/osfmk/vm/vm_resident.c"
}

grab_removals() {
	awk '
		/^vm_page_free_queue_grab\(/ { body = 1 }
		body && /^}/ { exit }
		body {
			rest = $0
			while (match(rest, /vm_page_queue_remove[A-Za-z0-9_]*/)) {
				print substr(rest, RSTART, RLENGTH)
				rest = substr(rest, RSTART + RLENGTH)
			}
		}
	' "$tmp/x/osfmk/vm/vm_resident.c"
}

apply_patch() {
	if ! (cd "$tmp/x" && git apply "$1") >"$tmp/apply.out" 2>&1; then
		cat "$tmp/apply.out"
		echo "FAIL: $(basename "$1") does not apply"
		exit 1
	fi
}

before_text=$(printf '%s\n' \
	'case VM_MEMORY_CLASS_LOPAGE: true' \
	'case VM_MEMORY_CLASS_SECLUDED: true' \
	'default: false')
after_text=$(printf '%s\n' \
	'case VM_MEMORY_CLASS_LOPAGE: true' \
	'case VM_MEMORY_CLASS_SECLUDED: true' \
	'default: vm_page_free_lifo && class == VM_MEMORY_CLASS_REGULAR && startup_phase >= STARTUP_SUB_KMEM')
grab_text=$(printf '%s\n' \
	'vm_page_queue_remove_first_with_clump' \
	'vm_page_queue_remove_first')
lifo_name=$(basename "$lifo")
pre=0
post=0
seen=0
for p in "$repo"/xnu-patches/*.patch; do
	if [ "$p" = "$lifo" ] && [ "$seen" -eq 0 ]; then
		[ "$pre" -eq 0 ] || echo "ok: $pre patches before $lifo_name apply"
		got=$(assignments)
		[ "$got" = "$before_text" ] || fail_diff "enter_first assignments before $lifo_name" "$before_text" "$got"
		echo "ok: before $lifo_name the regular class enters at the tail"
		got=$(grab_removals)
		[ "$got" = "$grab_text" ] || fail_diff "vm_page_free_queue_grab removals before $lifo_name" "$grab_text" "$got"
		echo "ok: before $lifo_name vm_page_free_queue_grab takes from the head"
		grep -rFh --include='*.c' --include='*.h' --include='*.cpp' 'vm_page_free_lifo' \
			"$tmp/x" >"$tmp/refs" 2>/dev/null || true
		refs=$(wc -l <"$tmp/refs")
		[ "$refs" -eq 0 ] || fail_diff "vm_page_free_lifo is absent before $lifo_name" '0 lines' "$(cat "$tmp/refs")"
		echo "ok: before $lifo_name vm_page_free_lifo is absent"
		apply_patch "$p"
		echo "ok: $lifo_name applies"
		seen=1
	else
		apply_patch "$p"
		if [ "$seen" -eq 0 ]; then
			pre=$((pre + 1))
		else
			post=$((post + 1))
		fi
	fi
done
[ "$post" -eq 0 ] || echo "ok: $post patches after $lifo_name apply"

got=$(assignments)
[ "$got" = "$after_text" ] || fail_diff "enter_first assignments after $lifo_name" "$after_text" "$got"
echo 'ok: the regular class enters first exactly under vm_page_free_lifo after kmem startup'
got=$(grab_removals)
[ "$got" = "$grab_text" ] || fail_diff 'vm_page_free_queue_grab removals after the series' "$grab_text" "$got"
echo 'ok: after the series vm_page_free_queue_grab still takes from the head'

guard=$(awk '
	/^vm_page_free_queue_enter\(vm_memory_class_t/ { body = 1 }
	body && /^}/ { exit }
	body {
		n = gsub(/vm_page_queue_enter_first/, "vm_page_queue_enter_first")
		if (n) {
			count += n
			line = prev
			gsub(/[[:space:]]+/, " ", line)
			sub(/^ /, "", line)
			sub(/ $/, "", line)
			before = line
		}
		prev = $0
	}
	END { printf "%d\t%s", count, before }
' "$tmp/x/osfmk/vm/vm_resident.c")
want_guard=$(printf '1\tif (enter_first) {')
[ "$guard" = "$want_guard" ] || fail_diff 'vm_page_queue_enter_first is guarded by if (enter_first)' \
	"$want_guard" "$guard"
echo 'ok: vm_page_queue_enter_first occurs once, guarded by if (enter_first)'

grep -rFh --include='*.c' --include='*.h' --include='*.cpp' '"vm_free_lifo"' \
	"$tmp/x" >"$tmp/tunable" 2>/dev/null || true
want_tunable='static TUNABLE(bool, vm_page_free_lifo, "vm_free_lifo", false);'
if [ "$(wc -l <"$tmp/tunable")" -ne 1 ] || [ "$(cat "$tmp/tunable")" != "$want_tunable" ]; then
	fail_diff 'the vm_free_lifo tunable exists once and defaults false' "$want_tunable" "$(cat "$tmp/tunable")"
fi
echo 'ok: the vm_free_lifo tunable exists once and defaults false'

grep -rFh --include='*.c' --include='*.h' --include='*.cpp' 'vm_page_free_lifo' \
	"$tmp/x" >"$tmp/refs" 2>/dev/null || true
refs=$(wc -l <"$tmp/refs")
[ "$refs" -eq 2 ] || fail_diff 'vm_page_free_lifo occurs only in its declaration and use' '2 lines' \
	"$refs lines:$(printf '\n'; cat "$tmp/refs")"
echo 'ok: vm_page_free_lifo occurs only in its declaration and the default-case use'
echo PASS
