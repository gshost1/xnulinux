# SPDX-License-Identifier: GPL-2.0-only
# fc-net-common.sh: shared by fc-net-up.sh and fc-net-down.sh (sourced, not run).
# The host network of forked child c<N>, N = 0..1023:
#   namespace xnu-c<N>; in it tap fc0 172.16.0.1/30 (the microVM's eth0 is 172.16.0.2) and veth end out0;
#   host veth end xnuc<N> 198.18.<N/64>.<4*(N%64)+1>/30, namespace end out0 the same +1 (+2 of the network).
# Host rules of ours: only table "inet xnu_fcnet". Rules in a child: only table "inet xnu_child" inside its namespace.
# Env (tests only): FCNET_RUN (lock and cache folder, default /run/xnu-fcnet), FCNET_DMI (cloud vendor file).

export LC_ALL=C   # the existence checks below match the tools' English error texts

readonly NS_PREFIX=xnu-c HOST_IF_PREFIX=xnuc NS_IF=out0 TAP=fc0
readonly TAP_ADDR=172.16.0.1 GUEST_ADDR=172.16.0.2
# fc0's MAC is the same in every child: a restored guest keeps the parent's ARP entry for its gateway, and frames to
# another MAC are dropped by the tap as "otherhost" (on a real server: no child traffic at all with random tap MACs)
readonly TAP_MAC=02:00:ac:10:00:01
readonly HOST_TABLE=xnu_fcnet CHILD_TABLE=xnu_child
readonly MAX_ID=1023 CONN_LIMIT=2048
# destinations no child may reach, in both layers (one list): unspecified, private, shared, loopback, link-local
# (metadata), IETF protocol assignments, benchmarking (our 198.18/15), private service addresses
# (private API endpoints and DNS forwarding), multicast and class E
readonly DROP_RANGES="0.0.0.0/8, 10.0.0.0/8, 35.199.192.0/19, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, \
192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, 199.36.153.4/30, 199.36.153.8/30, 224.0.0.0/3"
RUN_DIR="${FCNET_RUN:-/run/xnu-fcnet}"

die()  { echo "fc-net: $1" >&2; exit "${2:-1}"; }   # die <message> [exit code, default 1]
say()  { echo "fc-net: $*" >&2; }

# check_id <arg>: a decimal 0..1023 without a leading zero, or exit 2 (before anything else is looked at)
check_id() {
  local LC_ALL=C
  [[ "$1" =~ ^(0|[123456789][0123456789]{0,3})$ ]] && (( 10#$1 <= MAX_ID )) \
    || die "refusing: child id '$1' is not a decimal 0..$MAX_ID without a leading zero" 2
}

# names_for <N>: sets NS HOST_IF OUT_HOST OUT_NS OUT_NET (dotted quads)
names_for() {
  local n=$1 c=$(( $1 / 64 )) d=$(( 4 * ($1 % 64) ))
  NS="$NS_PREFIX$n"; HOST_IF="$HOST_IF_PREFIX$n"
  OUT_NET="198.18.$c.$d"; OUT_HOST="198.18.$c.$((d + 1))"; OUT_NS="198.18.$c.$((d + 2))"
}

# valid_ipv4 <a>: dotted quad, every octet 0..255
valid_ipv4() {
  local IFS=. o
  [[ "$1" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1
  for o in $1; do (( 10#$o <= 255 )) || return 1; done
}

need_root() { [[ "$(id -u)" == 0 ]] || die "must run as root" 1; }

# Existence checks fail closed: "absent" only on the tool's own not-found answer; any other error stops the run
# (under 8 parallel runs a bare non-zero exit was seen for an element that existed).
# ns_names: the namespace names; ip netns list prints "Peer netns reference is invalid" (exit 0) while another
# namespace is being made: such a listing is read again, at most 5 times, then the run stops
ns_names() {
  local out e i ef="$RUN_DIR/nslist.$$"
  mkdir -p "$RUN_DIR"
  for i in 1 2 3 4 5; do
    if ! out=$(ip netns list 2>"$ef"); then e=$(cat "$ef"); rm -f "$ef"; die "ip netns list failed: $e" 1; fi
    if [[ ! -s "$ef" ]]; then rm -f "$ef"; awk '{print $1}' <<<"$out"; return 0; fi
    sleep "0.0$i"
  done
  e=$(cat "$ef"); rm -f "$ef"; die "ip netns list unclear 5 times: $e" 1
}
ns_exists() { local names; names=$(ns_names) || exit 1; grep -qxF -- "$1" <<<"$names"; }
link_exists() {
  local out; out=$(ip -o link show dev "$1" 2>&1) && return 0
  [[ "$out" == *"does not exist"* ]] && return 1
  die "cannot tell whether link $1 exists: $out" 1
}
host_table_exists() {
  local out; out=$(nft list table inet "$HOST_TABLE" 2>&1) && return 0
  [[ "$out" == *"No such file or directory"* ]] && return 1
  die "cannot tell whether table $HOST_TABLE exists: $out" 1
}
kids_count() {   # call with the host lock held and the host table present: the number of elements of set kids
  local out; out=$(nft list set inet "$HOST_TABLE" kids 2>&1) || die "cannot list set kids: $out" 1
  { grep -oE "\"?$HOST_IF_PREFIX[0-9]+\"? \. " <<<"$out" || true; } | wc -l
}
child_elem_exists() {   # call with the host lock held
  local out; out=$(nft get element inet "$HOST_TABLE" kids "{ \"$HOST_IF\" . $OUT_NS }" 2>&1) && return 0
  [[ "$out" == *"No such file or directory"* ]] && return 1
  die "cannot tell whether the host rule of $HOST_IF exists: $out" 1
}
# host_addrs: every IPv4 address on the host's interfaces except our own xnuc* ends (inside 198.18.0.0/15, dropped
# anyway); a dump that the kernel flags as interrupted (links changed
# meanwhile) is read again, at most 5 times, then the run stops
host_addrs() {
  local out e i ef="$RUN_DIR/addrdump.$$"
  mkdir -p "$RUN_DIR"
  for i in 1 2 3 4 5; do
    if ! out=$(ip -4 -o addr show 2>"$ef"); then e=$(cat "$ef"); rm -f "$ef"; die "ip -4 -o addr show failed: $e" 1; fi
    if [[ ! -s "$ef" ]]; then rm -f "$ef"; awk -v p="$HOST_IF_PREFIX" 'index($2, p) != 1 {split($4, a, "/"); print a[1]}' <<<"$out"; return 0; fi
    sleep "0.0$i"
  done
  e=$(cat "$ef"); rm -f "$ef"; die "address dump interrupted 5 times: $e" 1
}

# ct_flush <addr>: delete the host's conntrack entries from and to <addr> (conntrack exits 1 when it found none: fine)
ct_flush() {
  local d out
  command -v conntrack >/dev/null || { say "conntrack tool missing: entries of $1 not flushed"; return 1; }
  for d in -s -d; do
    out=$(conntrack -D "$d" "$1" 2>&1) && continue
    [[ "$out" == *"0 flow entries have been deleted"* ]] && continue
    say "conntrack -D $d $1 failed: $out"; return 1
  done
}

# lock_file <path>: takes an exclusive flock on fd 8 (child) or 7 (host) for this process
lock_child() { mkdir -p "$RUN_DIR"; exec 8>"$RUN_DIR/$1.lock"; flock -w 30 8 || die "child $1 locked by another fc-net run for 30 s"; }
lock_host()  { mkdir -p "$RUN_DIR"; exec 7>"$RUN_DIR/host.lock";  flock -w 30 7 || die "host lock held by another fc-net run for 30 s"; }
unlock_host() { exec 7>&-; }
