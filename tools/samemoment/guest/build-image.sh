#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Build the Firecracker same-moment guest root and scratch ext4 images without root.
set -euo pipefail

PATH="$PATH:/usr/sbin:/sbin"

usage() {
	echo "usage: $0 OUT_DIR" >&2
	exit 2
}

fail() {
	echo "build-image.sh: $*" >&2
	exit 1
}

[ "$#" -eq 1 ] || usage
out_dir=$1
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

for tool in cc mkfs.ext4 debugfs sha256sum; do
	command -v "$tool" >/dev/null 2>&1 || fail "missing required tool: $tool"
done

probe_dir=$(mktemp -d)
trap 'rm -rf "$probe_dir" ${stage_dir:+"$stage_dir"}' EXIT
cat >"$probe_dir/static.c" <<'C_EOF'
int main(void) { return 0; }
C_EOF
if ! cc -static -O2 -o "$probe_dir/static" "$probe_dir/static.c" >/dev/null 2>&1; then
	fail "static libc missing"
fi
rm -rf "$probe_dir"
probe_dir=

mkdir -p -- "$out_dir"
out_dir=$(cd -- "$out_dir" && pwd)
shopt -s nullglob dotglob
entries=("$out_dir"/*)
shopt -u nullglob dotglob
for entry in "${entries[@]}"; do
	case $(basename -- "$entry") in
	rootfs.ext4|scratch.ext4|image.json)
		rm -f -- "$entry"
		;;
	*)
		fail "output directory $out_dir is not empty (unexpected entry $(basename -- "$entry"))"
		;;
	esac
done

stage_dir=$(mktemp -d)
root="$stage_dir/root"
mkdir -p "$root/sbin" "$root/proc" "$root/sys" "$root/dev" "$root/run" "$root/scratch" "$root/tmp"

cc -O2 -static -Wall -Wextra -Werror -o "$root/sbin/init" "$script_dir/sm-agent.c"
cc -O2 -static -Wall -Wextra -Werror -o "$root/sbin/samemoment-guestd" "$script_dir/samemoment-guestd.c"
chmod 0755 "$root/sbin/init" "$root/sbin/samemoment-guestd"
chmod 0755 "$root" "$root/sbin" "$root/proc" "$root/sys" "$root/dev" "$root/run" "$root/scratch" "$root/tmp"
find "$root" -exec touch -h -d @0 {} +

root_uuid=5f7f40a5-94f4-4f5d-8f5c-394f4a4f0001
root_hash_seed=5f7f40a5-94f4-4f5d-8f5c-394f4a4f0002
scratch_uuid=5f7f40a5-94f4-4f5d-8f5c-394f4a4f0003
scratch_hash_seed=5f7f40a5-94f4-4f5d-8f5c-394f4a4f0004
# e2fsprogs 1.47.0 treats zero as the live clock.
export E2FSPROGS_FAKE_TIME=1
export SOURCE_DATE_EPOCH=1

mkfs.ext4 -q -F -L root -U "$root_uuid" -E "root_owner=0:0,hash_seed=$root_hash_seed" \
	-d "$root" "$stage_dir/rootfs.ext4" 32M >&2

while IFS= read -r path; do
	rel=${path#"$root"/}
	[ "$path" = "$root" ] && rel=
	printf 'set_inode_field /%s uid 0\n' "$rel"
	printf 'set_inode_field /%s gid 0\n' "$rel"
	# mkfs -d can copy host ctime, which touch cannot set.
	printf 'set_inode_field /%s ctime @1\n' "$rel"
done < <(find "$root" -mindepth 1 -printf '%p\n' | sort) >"$stage_dir/debugfs.cmd"
printf '%s\n' 'set_inode_field / uid 0' 'set_inode_field / gid 0' >>"$stage_dir/debugfs.cmd"
if ! debugfs -w -f "$stage_dir/debugfs.cmd" "$stage_dir/rootfs.ext4" >"$stage_dir/debugfs.out" 2>&1; then
	cat "$stage_dir/debugfs.out" >&2
	fail "debugfs failed while setting file ownership"
fi
if grep -Ev '^(debugfs |debugfs: |$)' "$stage_dir/debugfs.out" >/dev/null; then
	cat "$stage_dir/debugfs.out" >&2
	fail "debugfs reported an error while setting file ownership"
fi
for binary in /sbin/init /sbin/samemoment-guestd; do
	if ! stat_out=$(debugfs -R "stat $binary" "$stage_dir/rootfs.ext4" 2>&1); then
		printf '%s\n' "$stat_out" >&2
		fail "debugfs stat $binary failed"
	fi
	if ! printf '%s\n' "$stat_out" | grep -Eq '^User:[[:space:]]+0[[:space:]]+Group:[[:space:]]+0'; then
		printf '%s\n' "$stat_out" >&2
		fail "$binary is not owned by uid 0 gid 0"
	fi
done

mkfs.ext4 -q -F -L scratch -U "$scratch_uuid" -E "root_owner=0:0,hash_seed=$scratch_hash_seed" \
	"$stage_dir/scratch.ext4" 64M >&2

arch=$(cc -dumpmachine | cut -d- -f1)
rootfs_sha256=$(sha256sum "$stage_dir/rootfs.ext4" | awk '{print $1}')
scratch_sha256=$(sha256sum "$stage_dir/scratch.ext4" | awk '{print $1}')
printf '{"arch": "%s", "rootfs_sha256": "%s", "scratch_sha256": "%s", "agent_port": 5000}\n' \
	"$arch" "$rootfs_sha256" "$scratch_sha256" >"$stage_dir/image.json"

mv "$stage_dir/rootfs.ext4" "$out_dir/rootfs.ext4"
mv "$stage_dir/scratch.ext4" "$out_dir/scratch.ext4"
mv "$stage_dir/image.json" "$out_dir/image.json"
(
	cd "$out_dir"
	sha256sum rootfs.ext4 scratch.ext4 image.json
)
