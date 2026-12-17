#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# fc-net-up.sh <N>: give forked child c<N> its own outside (root, on the host that runs Firecracker).
# Containment code: fail closed. Names, addresses and the destinations no child may reach: fc-net-common.sh.
#
#   namespace xnu-c<N>:  tap fc0 172.16.0.1/30 (the microVM's eth0 is 172.16.0.2 in every child),
#                        veth end out0 198.18.<N/64>.<4*(N%64)+2>/30, default route to the host end,
#                        SNAT 172.16.0.2 -> out0's address, table inet xnu_child (rules below)
#   host:                veth end xnuc<N> 198.18.<N/64>.<4*(N%64)+1>/30, one element "xnuc<N> . <out0 address>" in
#                        set kids of our table inet xnu_fcnet (created once, shared by all children)
#
# Order (the safety property): the namespace's rules (policy drop) are loaded before any link in it exists or comes
# up; the host table and child N's element are in place before the host end comes up. Any failure after the first
# change removes this child completely (trap) and exits non-zero. A child that exists already: exit 3, no change.
#
# Exit: 0 ok (one line on stdout: namespace, outer address, command prefix); 1 failure (child removed);
#       2 bad argument or environment (no change); 3 child exists (no change); 4 no or wrong uplink (no change).
# Env: UPLINK (default: the default route's interface), TO_MBIT (to the child, default 100), FROM_MBIT (from it,
#      default 20), MAX_CHILDREN (sizes nf_conntrack_max, default 64), HOST_EXTRA_ADDRS (more host addresses to keep
#      children from, space separated; on hosts with supported metadata the external IPs are read from the metadata server as well;
#      given when the host table exists already, the missing ones are added to it), TAP_UID / TAP_GID (owner of fc0,
#      for a Firecracker that does not run as root; default root). Needs the conntrack tool (exit 2 without it).
set -euo pipefail
. "$(dirname "$(readlink -f "$0")")/fc-net-common.sh"

[[ $# == 1 ]] || die "usage: fc-net-up.sh <N>   (N = 0..$MAX_ID)" 2
check_id "$1"
N=$((10#$1))

num_env() { # num_env NAME DEFAULT MAX: prints the value, or exit 2
  local v="${!1:-$2}" LC_ALL=C
  [[ "$v" =~ ^[123456789][0123456789]{0,4}$ ]] && (( v <= $3 )) || die "refusing: $1='$v' is not a whole number 1..$3" 2
  echo "$v"
}
TO_MBIT=$(num_env TO_MBIT 100 10000)
FROM_MBIT=$(num_env FROM_MBIT 20 10000)
MAX_CHILDREN=$(num_env MAX_CHILDREN 64 1024)
id_env() { # id_env NAME: a uid / gid 0..4294967294 without a leading zero, or exit 2
  [[ "${!1}" =~ ^(0|[123456789][0123456789]{0,9})$ ]] && (( ${!1} <= 4294967294 )) \
    || die "refusing: $1='${!1}' is not a decimal 0..4294967294" 2
  echo "${!1}"
}
TAP_OWNER=()
if [[ -n "${TAP_UID:-}" ]]; then TAP_UID=$(id_env TAP_UID); TAP_OWNER+=(user "$TAP_UID"); fi
if [[ -n "${TAP_GID:-}" ]]; then TAP_GID=$(id_env TAP_GID); TAP_OWNER+=(group "$TAP_GID"); fi
if [[ -n "${UPLINK:-}" ]]; then
  [[ "$UPLINK" =~ ^[A-Za-z0-9][-A-Za-z0-9_.]{0,14}$ ]] || die "refusing: UPLINK='$UPLINK' is not an interface name" 2
fi
EXTRA=()
for a in ${HOST_EXTRA_ADDRS:-}; do
  valid_ipv4 "$a" || die "refusing: HOST_EXTRA_ADDRS entry '$a' is not an IPv4 address" 2
  EXTRA+=("$a")
done
command -v conntrack >/dev/null || die "refusing: the conntrack tool is missing (down needs it to flush the entries of a removed child): nothing changed" 2

need_root
names_for "$N"
lock_child "$NS"

# ---- a child of this id exists in any part: no change ----
lock_host
if ns_exists "$NS" || link_exists "$HOST_IF" || { host_table_exists && child_elem_exists; }; then
  die "child c$N exists already (namespace $NS, link $HOST_IF or its host rule): nothing changed" 3
fi
if host_table_exists; then
  k=$(kids_count) || exit 1
  (( k < MAX_CHILDREN )) || die "refusing: $k children exist, MAX_CHILDREN=$MAX_CHILDREN: nothing changed" 2
fi
unlock_host

# ---- uplink ----
if [[ -z "${UPLINK:-}" ]]; then
  UPLINK=$(ip route show default | awk '{for (i = 1; i < NF; i++) if ($i == "dev") {print $(i + 1); exit}}')
fi
[[ -n "$UPLINK" ]] || die "no uplink: no default route and no UPLINK=: nothing changed" 4
link_exists "$UPLINK" || die "uplink '$UPLINK' does not exist: nothing changed" 4
[[ "$UPLINK" != "$HOST_IF_PREFIX"* ]] || die "uplink '$UPLINK' is a child link: nothing changed" 4

# ---- host part shared by all children (created once; touches no table but ours) ----
ext_addrs() { # the host's addresses that are not on an interface: HOST_EXTRA_ADDRS, and on hosts with supported metadata the external IPs
  local dmi="${FCNET_DMI:-/sys/class/dmi/id/product_name}" out a
  printf '%s\n' "${EXTRA[@]}"
  if grep -qi google "$dmi" 2>/dev/null; then
    out=$(curl -sf -m 5 -H 'Metadata-Flavor: Google' \
      'http://169.254.169.254/computeMetadata/v1/instance/network-interfaces/?recursive=true&alt=text') \
      || die "managed host but the metadata server did not list the external addresses: nothing changed" 1
    for a in $(awk '$1 ~ /\/external-ip$/ {print $2}' <<<"$out"); do
      valid_ipv4 "$a" || die "the metadata server's external address '$a' is not an IPv4 address: nothing changed" 1
      echo "$a"
    done
  fi
}
set_elems() { local IFS=, s; s="$*"; echo "${s//,/, }"; }   # a, b, c

host_table() { # the whole host table, loaded in one nft -f
  local hostext="set hostext { type ipv4_addr; }"
  [[ -z "$1" ]] || hostext="set hostext { type ipv4_addr; elements = { $1 }; }"
  cat <<EOF
table inet $HOST_TABLE {
  set kids { type ifname . ipv4_addr; }
  set uplink { type ifname; elements = { "$UPLINK" }; }
  $hostext
  chain input {
    type filter hook input priority filter - 10; policy accept;
    iifname "$HOST_IF_PREFIX*" counter drop comment "child to host: nothing"
  }
  chain output {
    type filter hook output priority filter - 10; policy accept;
    oifname "$HOST_IF_PREFIX*" ct state related icmp type destination-unreachable icmp code frag-needed counter accept comment "host to child: path MTU only"
    oifname "$HOST_IF_PREFIX*" counter drop comment "host to child: nothing else"
  }
  chain forward {
    type filter hook forward priority filter - 10; policy accept;
    iifname "$HOST_IF_PREFIX*" oifname "$HOST_IF_PREFIX*" counter drop comment "child to child"
    iifname "$HOST_IF_PREFIX*" ct state invalid counter drop comment "child: invalid"
    oifname "$HOST_IF_PREFIX*" ct state invalid counter drop comment "towards a child: invalid"
    iifname @uplink oifname "$HOST_IF_PREFIX*" ct state established,related counter accept comment "replies towards a child"
    oifname "$HOST_IF_PREFIX*" counter drop comment "new towards a child"
    iifname "$HOST_IF_PREFIX*" meta nfproto != ipv4 counter drop
    iifname "$HOST_IF_PREFIX*" oifname != @uplink counter drop comment "child: out of the uplink only"
    iifname "$HOST_IF_PREFIX*" iifname . ip saddr != @kids counter drop comment "child: its own outer address only"
    iifname "$HOST_IF_PREFIX*" ip daddr { $DROP_RANGES } counter drop comment "child: private, metadata, multicast"
    iifname "$HOST_IF_PREFIX*" ip daddr @hostext counter drop comment "child: host external address"
    iifname "$HOST_IF_PREFIX*" tcp flags syn tcp option maxseg size set rt mtu
    iifname "$HOST_IF_PREFIX*" counter accept
  }
  chain postrouting {
    type nat hook postrouting priority srcnat; policy accept;
    oifname @uplink ip saddr 198.18.0.0/16 counter masquerade
  }
}
EOF
}

write_hostext() { printf '%s\n' "$@" | awk NF | sort -u >"$RUN_DIR/hostext.$$" && mv -f "$RUN_DIR/hostext.$$" "$RUN_DIR/hostext"; }
lock_host
if host_table_exists; then
  nft get element inet "$HOST_TABLE" uplink "{ \"$UPLINK\" }" >/dev/null 2>&1 \
    || die "our host table was made for another uplink than '$UPLINK' (fc-net-down.sh --all resets it): nothing changed" 4
  if (( ${#EXTRA[@]} )); then   # add keeps the elements already there
    nft add element inet "$HOST_TABLE" hostext "{ $(set_elems "${EXTRA[@]}") }" || die "adding HOST_EXTRA_ADDRS to set hostext failed" 1
    write_hostext $(cat "$RUN_DIR/hostext" 2>/dev/null || true) "${EXTRA[@]}"
  fi
else
  ext=$(ext_addrs | awk NF | sort -u) || exit 1
  write_hostext $ext   # before the table: a run killed between the two never leaves a table without this file
  host_table "$(set_elems $ext)" | nft -f - || die "loading host table $HOST_TABLE failed: nothing changed" 1
fi
sysctl -qw net.ipv4.ip_forward=1
if sysctl -n net.netfilter.nf_conntrack_helper >/dev/null 2>&1; then   # gone in newer kernels (helpers only by rule)
  sysctl -qw net.netfilter.nf_conntrack_helper=0
fi
want=$(( 2 * CONN_LIMIT * MAX_CHILDREN ))
have=$(sysctl -n net.netfilter.nf_conntrack_max)
[[ "$have" =~ ^[0-9]+$ ]] || die "cannot read net.netfilter.nf_conntrack_max ('$have')" 1
(( have >= want )) || sysctl -qw net.netfilter.nf_conntrack_max="$want"
unlock_host

# ---- from here on every failure removes this child completely ----
done_ok=0
undo() {
  local rc=$?
  (( done_ok )) && return
  trap - EXIT
  say "failed (rc $rc): removing child c$N"
  exec 7>&-   # a host lock this run still holds would block the delete below
  ( lock_host; nft delete element inet "$HOST_TABLE" kids "{ \"$HOST_IF\" . $OUT_NS }" ) >/dev/null 2>&1 || true
  ip link del dev "$HOST_IF" >/dev/null 2>&1 || true
  ip netns del "$NS" >/dev/null 2>&1 || true
  ct_flush "$OUT_NS" >/dev/null 2>&1 || true
  exit $(( rc == 0 ? 1 : rc ))
}
trap undo EXIT

ip netns add "$NS"
nsx() { ip netns exec "$NS" "$@"; }
# before any link exists (new links take the default.* values): no IPv6, no redirects, no source routes; conntrack's
# established timeout in this namespace 7500 s (the host-wide value is not changed), above the usual TCP keepalive
# idle time of 7200 s: at 7200 an idle connection's entry can expire just before its first keepalive, which tcp_loose 0
# then drops as invalid (the connection dies at about 2 h); tcp_loose 0: a TCP segment with no
# connection (a bare ACK) is invalid and dropped, not taken up as a new flow (seen on the server: with 1 it went out)
nsx sysctl -qw net.ipv6.conf.all.disable_ipv6=1 net.ipv6.conf.default.disable_ipv6=1 net.ipv4.ip_forward=1 \
  net.ipv4.conf.all.accept_redirects=0 net.ipv4.conf.default.accept_redirects=0 \
  net.ipv4.conf.all.send_redirects=0 net.ipv4.conf.default.send_redirects=0 \
  net.ipv4.conf.all.accept_source_route=0 net.ipv4.conf.default.accept_source_route=0 \
  net.netfilter.nf_conntrack_tcp_timeout_established=7500 net.netfilter.nf_conntrack_tcp_loose=0

# the host's addresses at this moment: every IPv4 on an interface, plus the external ones found when the table was made
hostaddrs=$( { host_addrs; cat "$RUN_DIR/hostext" 2>/dev/null || true; } | awk NF | sort -u)
[[ -n "$hostaddrs" ]] || false

nsx nft -f - <<EOF
table inet $CHILD_TABLE {
  chain prerouting {
    type filter hook prerouting priority raw; policy accept;
    iifname "$TAP" meta nfproto != ipv4 counter drop
    iifname "$TAP" ip saddr != $GUEST_ADDR counter drop comment "fc0: source $GUEST_ADDR only"
  }
  chain input {
    type filter hook input priority filter; policy drop;
    counter drop comment "nothing for the namespace itself"
  }
  chain forward {
    type filter hook forward priority filter; policy drop;
    meta nfproto != ipv4 counter drop
    ct state invalid counter drop comment "invalid"
    iifname "$NS_IF" oifname "$TAP" ct state established,related counter accept comment "replies back"
    iifname != "$TAP" counter drop comment "nothing new towards fc0"
    oifname != "$NS_IF" counter drop
    ip saddr != $GUEST_ADDR counter drop
    ip daddr { $DROP_RANGES } counter drop comment "private, metadata, multicast"
    ip daddr { $(set_elems $hostaddrs) } counter drop comment "host addresses"
    ct state new ct count over $CONN_LIMIT counter drop comment "connection limit"
    counter accept
  }
  chain output {
    type filter hook output priority filter; policy drop;
    counter drop comment "nothing from the namespace itself"
  }
  chain postrouting {
    type nat hook postrouting priority srcnat; policy accept;
    oifname "$NS_IF" ip saddr $GUEST_ADDR counter snat ip to $OUT_NS
  }
}
table arp $CHILD_TABLE {
  chain input {
    type filter hook input priority filter; policy accept;
    iifname "$TAP" arp operation { request, reply } arp saddr ip $GUEST_ADDR arp daddr ip $TAP_ADDR counter accept comment "guest and its gateway only"
    iifname "$TAP" counter drop comment "any other ARP from fc0"
  }
}
EOF

burst() { local b=$(( $1 * 1250 )); (( b >= 16000 )) || b=16000; echo "$b"; }   # 10 ms at the rate, at least 16 kB
# fc0's ingress policer: 1.5 x FROM_MBIT, bucket 100 ms at that rate and at least two 64 kB GSO frames (a guest with
# TSO hands the tap 64 kB frames; a smaller bucket would drop every one of them)
prate=$(( FROM_MBIT * 1500 )); pburst=$(( FROM_MBIT * 18750 )); (( pburst >= 131072 )) || pburst=131072

ip -n "$NS" tuntap add dev "$TAP" mode tap "${TAP_OWNER[@]}"
nsx sysctl -qw "net.ipv6.conf.$TAP.disable_ipv6=1" "net.ipv4.conf.$TAP.rp_filter=1" "net.ipv4.conf.$TAP.arp_ignore=1"
ip -n "$NS" link set dev "$TAP" address "$TAP_MAC"
ip -n "$NS" addr add "$TAP_ADDR/30" dev "$TAP"
ip link add "$HOST_IF" type veth peer name "$NS_IF" netns "$NS"
sysctl -qw "net.ipv6.conf.$HOST_IF.disable_ipv6=1" "net.ipv4.conf.$HOST_IF.rp_filter=1" "net.ipv4.conf.$HOST_IF.arp_ignore=1" \
  "net.ipv4.conf.$HOST_IF.accept_redirects=0" "net.ipv4.conf.$HOST_IF.send_redirects=0" "net.ipv4.conf.$HOST_IF.accept_source_route=0"
nsx sysctl -qw "net.ipv6.conf.$NS_IF.disable_ipv6=1"
# the element is added only under the host lock and only into an existing table: fc-net-down.sh --all checks for
# children and deletes the table under one hold of that lock, so it sees this element, or this add fails (undo)
lock_host
k=$(kids_count) || exit 1
(( k < MAX_CHILDREN )) || die "refusing: $k children exist, MAX_CHILDREN=$MAX_CHILDREN" 2
nft add element inet "$HOST_TABLE" kids "{ \"$HOST_IF\" . $OUT_NS }"
unlock_host
ip addr add "$OUT_HOST/30" dev "$HOST_IF"
tc qdisc add dev "$HOST_IF" root tbf rate "${TO_MBIT}mbit" burst "$(burst "$TO_MBIT")" latency 50ms
ip -n "$NS" addr add "$OUT_NS/30" dev "$NS_IF"
nsx tc qdisc add dev "$NS_IF" root tbf rate "${FROM_MBIT}mbit" burst "$(burst "$FROM_MBIT")" latency 50ms
nsx tc qdisc add dev "$TAP" handle ffff: ingress
nsx tc filter add dev "$TAP" parent ffff: protocol all prio 1 matchall action police rate "${prate}kbit" burst "$pburst" conform-exceed drop/ok
ip -n "$NS" link set dev "$TAP" up
ip -n "$NS" link set dev "$NS_IF" up
ip link set dev "$HOST_IF" up
ip -n "$NS" route add default via "$OUT_HOST" dev "$NS_IF"

done_ok=1
trap - EXIT
echo "$NS $OUT_NS ip netns exec $NS"
