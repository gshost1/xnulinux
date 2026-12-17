#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# fc-net-down.sh <N> | --all: remove what fc-net-up.sh made (root).
#   <N>    child c<N>: its host rule (element of set kids), the host end xnuc<N> (its tc goes with it), the namespace
#          xnu-c<N> (tap, out0, their tc and the table inside go with it). Nothing of another child, nothing not ours.
#          Processes still in the namespace: listed, and killed only with KILL=1; without it exit 5, no change.
#          Nothing there: "nothing to remove", exit 0.
#   --all  every child found (namespace xnu-c<N>, link xnuc<N>), then our host table inet xnu_fcnet.
# The host rule goes first, so a half-removed child is never let out; then the host's conntrack entries of the child's
# outer address are deleted. Exit 0 only when nothing of it is left.
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/fc-net-common.sh"
SELF="$(readlink -f "$0")"

[[ $# == 1 ]] || die "usage: fc-net-down.sh <N> | --all" 2

if [[ "$1" == --all ]]; then
  need_root
  names=$(ns_names) || exit 1
  ids=$( { sed -n "s/^$NS_PREFIX\(0\|[1-9][0-9]*\)\$/\1/p" <<<"$names"
           ip -o link show | awk -F': ' '{print $2}' | sed -n "s/^$HOST_IF_PREFIX\(0\|[1-9][0-9]*\)\(@.*\)\{0,1\}\$/\1/p"
         } | sort -un)
  rc=0
  for n in $ids; do
    (( 10#$n <= MAX_ID )) || { say "skipping $NS_PREFIX$n / $HOST_IF_PREFIX$n: id over $MAX_ID, not ours"; continue; }
    bash "$SELF" "$n" || rc=1
  done
  if (( rc )); then die "some children were not removed: host table $HOST_TABLE kept" 1; fi
  # check and delete under one hold of the host lock: fc-net-up.sh adds its element only under this lock and only into
  # an existing table, so an up running meanwhile is seen here (table kept, exit 1) or fails its add and undoes itself
  lock_host
  names=$(ns_names) || exit 1
  links=$(ip -o link show) || die "ip -o link show failed" 1
  stray=$( { awk -v p="$NS_PREFIX" 'index($1, p) == 1 {print $1}' <<<"$names"
             awk -F': ' -v p="$HOST_IF_PREFIX" '{sub(/@.*/, "", $2)} index($2, p) == 1 {print $2}' <<<"$links"; } | tr '\n' ' ')
  if host_table_exists; then
    k=$(kids_count) || exit 1
    (( k == 0 )) || stray+="$k element(s) of set kids"
  fi
  [[ -z "${stray// /}" ]] || die "still there: $stray: host table $HOST_TABLE kept" 1
  if host_table_exists; then
    nft delete table inet "$HOST_TABLE"
    say "host table $HOST_TABLE removed"
  fi
  rm -f "$RUN_DIR/hostext"
  host_table_exists && die "host table $HOST_TABLE still there" 1
  echo "fc-net: all children and the host table removed"
  exit 0
fi

check_id "$1"
N=$((10#$1))
need_root
names_for "$N"
lock_child "$NS"

has_ns=0; has_link=0; has_elem=0
ns_exists "$NS" && has_ns=1
link_exists "$HOST_IF" && has_link=1
lock_host; host_table_exists && child_elem_exists && has_elem=1; unlock_host
if (( ! has_ns && ! has_link && ! has_elem )); then echo "fc-net: c$N: nothing to remove"; exit 0; fi

if (( has_ns )); then
  pids=$(ip netns pids "$NS" | tr '\n' ' ')
  if [[ -n "${pids// /}" ]]; then
    say "processes in $NS: $(ps -o pid=,comm= -p "$(echo $pids | tr ' ' ,)" 2>/dev/null | tr -s ' \n' ' ' || echo "$pids")"
    [[ "${KILL:-}" == 1 ]] || die "c$N: processes still in $NS (KILL=1 kills them): nothing removed" 5
    env kill -KILL $pids 2>/dev/null || true   # env: the kill on PATH (a stand-in in tests), not the builtin
    for _ in $(seq 50); do [[ -z "$(ip netns pids "$NS")" ]] && break; sleep 0.1; done
    [[ -z "$(ip netns pids "$NS")" ]] || die "c$N: processes in $NS survive SIGKILL: nothing more removed" 1
  fi
fi

if (( has_elem )); then lock_host; nft delete element inet "$HOST_TABLE" kids "{ \"$HOST_IF\" . $OUT_NS }"; unlock_host; fi
(( has_link )) && ip link del dev "$HOST_IF"
(( has_ns ))   && ip netns del "$NS"
ct=0; ct_flush "$OUT_NS" || ct=1

left=""
ns_exists "$NS" && left+=" namespace"
link_exists "$HOST_IF" && left+=" link"
lock_host; host_table_exists && child_elem_exists && left+=" host-rule"; unlock_host
(( ! ct )) || left+=" conntrack-entries"
[[ -z "$left" ]] || die "c$N: still there:$left" 1
echo "fc-net: c$N removed"
