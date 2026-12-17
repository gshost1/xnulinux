#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# fc-carrier-net.sh: give a fork carrier's uplink the contract address and default route, then put the guest link's
# rules back in place. It runs inside the carrier, as root, once in the fork parent before the parent's snapshot; the
# children restored from that snapshot inherit the address, route and rules. It writes no iptables or nft rule itself:
# vm-net-up.sh owns those chains, so after the route exists this script runs it again (a host without a default route
# gets no uplink rules, and in a fork parent eth0 has neither address nor route when the carrier first boots).
#
# The guest link is the thing that must never forward without NAT. Unless every checked state is already right, this
# script takes that link down before touching the uplink or repairing the rules; vm-net-up.sh then writes its rules and
# NAT before it brings the link up. An already correct rerun is not taken down. A helper or verification failure is
# fail-closed: the link is put (or kept) down before the failure is returned.
#
# Options: --if eth0 --addr 172.16.0.2/30 --gw 172.16.0.1 --link xnu0 --octet 77, and --check to only check.
# Exit: 0 ok; 1 failure; 2 bad arguments; 3 an existing default route is not this one (nothing changed);
#       4 a check is missing (or, with --check, the state is incomplete).
set -euo pipefail
export LC_ALL=C

die() { echo "fc-carrier-net: $1" >&2; exit "${2:-1}"; }
say() { echo "fc-carrier-net: $1"; }
usage() { die "usage: fc-carrier-net.sh [--if IF] [--addr A.B.C.D/PREFIX] [--gw A.B.C.D] [--link xnuN] [--octet N] [--check]" 2; }

IFC=eth0
ADDR=172.16.0.2/30
GW=172.16.0.1
LINK=xnu0
OCTET=77
CHECK=0
while [ $# -gt 0 ]; do
  case $1 in
    --if) [ $# -ge 2 ] || usage; IFC=$2; shift 2;;
    --addr) [ $# -ge 2 ] || usage; ADDR=$2; shift 2;;
    --gw) [ $# -ge 2 ] || usage; GW=$2; shift 2;;
    --link) [ $# -ge 2 ] || usage; LINK=$2; shift 2;;
    --octet) [ $# -ge 2 ] || usage; OCTET=$2; shift 2;;
    --check) CHECK=1; shift;;
    *) usage;;
  esac
done

valid_quad() {
  [[ $1 =~ ^((0|[1-9][0-9]?|1[0-9][0-9]|2[0-4][0-9]|25[0-5])\.){3}(0|[1-9][0-9]?|1[0-9][0-9]|2[0-4][0-9]|25[0-5])$ ]]
}
valid_addr() {
  local ip pfx
  case $ADDR in */*) ;; *) return 1;; esac
  ip=${ADDR%/*}; pfx=${ADDR#*/}
  [[ $pfx =~ ^([1-9]|[12][0-9]|3[0-2])$ ]] || return 1
  valid_quad "$ip"
}

[[ $IFC =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,14}$ ]] || die "refusing: --if '$IFC' is not an interface name" 2
valid_addr || die "refusing: --addr '$ADDR' is not a canonical IPv4 address with prefix 1..32" 2
valid_quad "$GW" || die "refusing: --gw '$GW' is not a canonical IPv4 address" 2
[[ $LINK =~ ^xnu(0|[1-9][0-9]?)$ ]] || die "refusing: --link '$LINK' is not xnuN" 2
[[ $IFC != "$LINK" ]] || die "refusing: --if '$IFC' is the guest link" 2
case $IFC in
  xnu*) die "refusing: --if '$IFC' is in the reserved xnu* namespace" 2;;
esac
if [[ ! $OCTET =~ ^[1-9][0-9]{0,2}$ ]] || (( 10#$OCTET > 254 )); then
  die "refusing: --octet '$OCTET' is not 1..254 without a leading zero" 2
fi
if [ -n "${VM_NET_UP:-}" ]; then
  case $VM_NET_UP in
    /*) VMNET=$VM_NET_UP;;
    *) die "refusing: VM_NET_UP '$VM_NET_UP' is not an absolute path" 2;;
  esac
else
  VMNET=$(dirname "$(readlink -f "$0")")/../vm-net-up.sh
fi

addr_present() {
  local out=$1 want=$2 line toks i
  while IFS= read -r line; do
    read -ra toks <<< "$line"
    for ((i = 0; i < ${#toks[@]} - 1; i++)); do
      [ "${toks[i]}" = inet ] && [ "${toks[i + 1]}" = "$want" ] && return 0
    done
  done <<< "$out"
  return 1
}
route_line_matches() {
  local line=$1 gw=$2 dev=$3 toks i via=0 ondev=0
  read -ra toks <<< "$line"
  [ "${toks[0]:-}" = default ] || return 1
  for ((i = 1; i < ${#toks[@]} - 1; i++)); do
    case ${toks[i]} in
      via)
        [ "${toks[i + 1]}" = "$gw" ] || return 1
        via=1;;
      dev)
        [ "${toks[i + 1]}" = "$dev" ] || return 1
        ondev=1;;
      nexthop) return 1;;
    esac
  done
  (( via && ondev ))
}
routes_all_match() {
  local out=$1 line seen=0
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    seen=1
    route_line_matches "$line" "$GW" "$IFC" || return 1
  done <<< "$out"
  (( seen ))
}
forward_present() {
  local out=$1
  grep -qxF -- "-A XNU-FWD -i $LINK -o $IFC -j ACCEPT" <<< "$out"
}
link_output_is_for() {
  local out=$1 first
  first=${out%%$'\n'*}
  case $first in *": $LINK: <"*) return 0;; esac
  return 1
}
link_output_up() {
  local out=$1 first rest flags
  first=${out%%$'\n'*}
  rest=${first#*<}
  [ "$rest" != "$first" ] || return 2
  case $rest in *">"*) ;; *) return 2;; esac
  flags=${rest%%>*}
  case ,$flags, in *,UP,*) return 0;; esac
  return 1
}
quiesce_link() {
  local out uprc
  ip link set dev "$LINK" down || return 1
  if ! out=$(ip link show dev "$LINK" 2>&1); then
    echo "$out" >&2
    return 1
  fi
  link_output_is_for "$out" || return 1
  uprc=0
  link_output_up "$out" || uprc=$?
  [ "$uprc" -eq 1 ]
}
state_ready() {
  local routes=$1 out
  out=$(ip link show dev "$LINK" 2>/dev/null) || return 1
  link_output_is_for "$out" || return 1
  link_output_up "$out" || return 1
  out=$(ip -o -4 addr show dev "$IFC" 2>/dev/null) || return 1
  addr_present "$out" "$ADDR" || return 1
  out=$(iptables -w 5 -t nat -S POSTROUTING 2>/dev/null) || return 1
  grep -qxF -- "-A POSTROUTING -s 192.168.$OCTET.0/24 -o $IFC -j MASQUERADE" <<< "$out" || return 1
  out=$(iptables -w 5 -S XNU-FWD 2>/dev/null) || return 1
  forward_present "$out" || return 1
  routes_all_match "$routes"
}

run_checks() {
  local out uprc missing=() list
  if ! out=$(ip link show dev "$LINK" 2>&1); then
    echo "$out" >&2
    say "link: MISSING"; missing+=(link)
  elif ! link_output_is_for "$out"; then
    say "link: MISSING"; missing+=(link)
  else
    uprc=0
    link_output_up "$out" || uprc=$?
    case $uprc in
      0) say "link: ok";;
      1) say "link: DOWN"; missing+=(link);;
      *) say "link: MISSING"; missing+=(link);;
    esac
  fi

  if ! out=$(ip -o -4 addr show dev "$IFC" 2>&1); then
    echo "$out" >&2
    say "address: MISSING"; missing+=(address)
  elif addr_present "$out" "$ADDR"; then
    say "address: ok"
  else
    say "address: MISSING"; missing+=(address)
  fi

  if ! out=$(iptables -w 5 -t nat -S POSTROUTING 2>&1); then
    echo "$out" >&2
    say "nat: MISSING"; missing+=(nat)
  elif grep -qxF -- "-A POSTROUTING -s 192.168.$OCTET.0/24 -o $IFC -j MASQUERADE" <<< "$out"; then
    say "nat: ok"
  else
    say "nat: MISSING"; missing+=(nat)
  fi

  if ! out=$(iptables -w 5 -S XNU-FWD 2>&1); then
    echo "$out" >&2
    say "forward: MISSING"; missing+=(forward)
  elif forward_present "$out"; then
    say "forward: ok"
  else
    say "forward: MISSING"; missing+=(forward)
  fi

  if ! out=$(ip route show default 2>&1); then
    echo "$out" >&2
    say "route: MISSING"; missing+=(route)
  elif routes_all_match "$out"; then
    say "route: ok"
  else
    say "route: MISSING"; missing+=(route)
  fi

  if (( ${#missing[@]} )); then
    list=$(IFS=,; echo "${missing[*]}")
    echo "fc-carrier-net: missing: $list" >&2
    return 4
  fi
  say "ok $IFC $ADDR via $GW, $LINK NATed"
}

if (( CHECK )); then
  rc=0
  run_checks || rc=$?
  exit "$rc"
fi

# Read the default route first: a conflicting one stops the run before anything at all has changed. Every line has
# to be this route: a matching secondary route does not make a preferred foreign default safe.
if ! r=$(ip route show default 2>&1); then
  die "ip route show default: $r" 1
fi
if [ -n "$r" ]; then
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    route_line_matches "$line" "$GW" "$IFC" || die "existing default route is not via $GW dev $IFC: $r" 3
  done <<< "$r"
fi

# The helper returns success without doing anything when fki.ko has not made the selected link. That is never a
# carrier ready for a snapshot: require the exact link before any mutation, and again in verification below.
if ! lout=$(ip link show dev "$LINK" 2>&1); then
  die "guest link $LINK cannot be read: $lout" 4
fi
link_output_is_for "$lout" || die "guest link $LINK is missing" 4

# A correct rerun is non-disruptive. Anything else may have to repair forwarding rules, so the selected link is
# quiescent before the uplink can become a way out. If taking it down fails, nothing else is changed.
if ! state_ready "$r"; then
  quiesce_link || die "cannot quiesce $LINK before changing the uplink" 1
fi

ip link set dev "$IFC" up || die "ip link set dev $IFC up failed" 1
if ! out=$(ip -o -4 addr show dev "$IFC" 2>&1); then
  die "ip -o -4 addr show dev $IFC: $out" 1
fi
if ! addr_present "$out" "$ADDR"; then
  ip addr add "$ADDR" dev "$IFC" || die "ip addr add $ADDR dev $IFC failed" 1
fi
if [ -z "$r" ]; then
  ip route add default via "$GW" dev "$IFC" || die "ip route add default via $GW dev $IFC failed" 1
fi

rc=0
XNU_NET_HOST_PORTS='' XNU_NET_LEASE=infinite XNU_NET_ALLOW='' XNU_NET_ALLOW_UNSAFE='' bash -- "$VMNET" "$LINK" "$OCTET" || rc=$?
if (( rc )); then
  if ! quiesce_link; then
    echo "fc-carrier-net: vm-net-up.sh failed (exit $rc), and $LINK could not be quiesced" >&2
    exit 1
  fi
  die "vm-net-up.sh failed (exit $rc)" "$rc"
fi

rc=0
run_checks || rc=$?
if (( rc )); then
  if ! quiesce_link; then
    die "verification failed, and $LINK could not be quiesced" 1
  fi
  exit "$rc"
fi
