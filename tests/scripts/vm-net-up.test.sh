#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
# scripts/vm-net-up.sh run again and again on one host, as scripts/xnulinux-boot.sh runs it at every start of the hosted
# system: after each run a dnsmasq has to be serving xnu0. The first stand-in dnsmasq holds 192.168.77.1's ports from
# its start until a moment after it is told to end, and one started while they are held fails as dnsmasq does. While it
# is ending it is no longer to be found by its command line, as a real process is not once it has given up its memory
# and not yet its sockets. ip, sysctl and ethtool are stand-ins that only write down how they were called; iptables is
# a stateful stand-in whose rule files are read back exactly as iptables -S would print them.
. "$(dirname "$0")/lib.sh"
# One run at a time on a machine: the script finds an old dnsmasq by its name and command line, so two runs of this test
# side by side end each other's stand-ins (seen with three checkouts tested at once). Where flock is missing (macOS) or
# the lock cannot be made, the test runs as before.
if command -v flock > /dev/null && exec 8> "/tmp/xnu-vm-net-up-test.$(id -u).lock"; then flock -w 900 8 || true; fi 2> /dev/null
sandbox_repo
mkdir -p "$T/run"
# The lock does not reach a run in a sandbox with its own /tmp, and it gives up after 15 minutes. So pgrep is a stand-in
# too: it shows the script only this run's processes (every stand-in and decoy here has $T in its command line), and a
# run beside this one, whose stand-ins have the same names, is neither found nor ended by it.
stub pgrep <<'EOF'
for p in $(/usr/bin/pgrep "$@"); do	# not this stand-in itself: its command line has the pattern in it
  c=$(tr '\0' ' ' < "/proc/$p/cmdline" 2> /dev/null); case $c in *"$T/bin/pgrep "*) ;; *"$T/"*) echo "$p";; esac
done; true
EOF
stub sudo <<'EOF'
args=()
for a in "$@"; do args+=("${a//\/run\//$T/run/}"); done
set -- "${args[@]}"
while [ $# -gt 0 ]; do case $1 in *=*) export "$1"; shift;; *) break;; esac; done
exec "$@"
EOF
stub ip <<'EOF'
case "$*" in "route show default") cat "$T/default-route";; "-o link show dev eth0") cat "$T/uplink" 2>/dev/null;; esac
exit 0
EOF
stub iptables <<'EOF'
waited=
if [ "${1:-}" = -w ]; then waited=1; shift 2; fi
if [ -e "$T/xtables-locked" ] && [ -z "$waited" ]; then
  echo 'Another app is currently holding the xtables lock. Perhaps you want to use the -w option?' >&2; exit 4
fi
table=filter
if [ "${1:-}" = -t ]; then table=$2; shift 2; fi
op=${1:-}; chain=${2:-}
[ $# -ge 2 ] && shift 2 || shift $#
state="$T/iptables-$table-$chain"
builtin() { case $1 in INPUT|FORWARD|OUTPUT|PREROUTING|POSTROUTING) return 0;; esac; return 1; }
chain_there() { builtin "$chain" || [ -f "$state" ]; }
no_chain() { echo "iptables: No chain/target/match by that name." >&2; exit 1; }
bad_target() {
  local prev= tok target=
  for tok in "$@"; do
    [ "$prev" = -j ] && { target=$tok; break; }
    prev=$tok
  done
  [ -n "$target" ] || return 0
  case $target in ACCEPT|DROP|RETURN|MASQUERADE|TCPMSS) return 0;; esac
  [ -f "$T/iptables-$table-$target" ] && return 0
  echo "iptables: No chain/target/match by that name." >&2
  exit 2
}
count() { [ -f "$state" ] && wc -l < "$state" || echo 0; }
case $op in
  -S)
    chain_there || no_chain
    if builtin "$chain"; then echo "-P $chain ACCEPT"; else echo "-N $chain"; fi
    if [ -f "$state" ]; then while IFS= read -r line; do printf -- '-A %s %s\n' "$chain" "$line"; done < "$state"; fi;;
  -N)
    if chain_there; then echo "iptables: Chain already exists." >&2; exit 1; fi
    : > "$state";;
  -C)
    chain_there || no_chain
    grep -qxF -- "$*" "$state" 2>/dev/null || exit 1;;
  -A)
    chain_there || no_chain
    bad_target "$@"
    printf '%s\n' "$*" >> "$state";;
  -I)
    chain_there || no_chain
    n=1
    case ${1:-} in ''|*[!0-9]*) ;; *) n=$1; shift;; esac
    bad_target "$@"
    lines=$(count); lines=${lines//[[:space:]]/}
    if [ "$n" -lt 1 ] || [ "$n" -gt $((lines + 1)) ]; then echo "iptables: Index of insertion too big." >&2; exit 1; fi
    : > "$state.new"; i=0
    if [ -f "$state" ]; then
      while IFS= read -r line; do
        i=$((i + 1)); [ "$i" = "$n" ] && printf '%s\n' "$*" >> "$state.new"
        printf '%s\n' "$line" >> "$state.new"
      done < "$state"
    fi
    [ "$n" = $((lines + 1)) ] && printf '%s\n' "$*" >> "$state.new"
    mv "$state.new" "$state";;
  -D)
    chain_there || no_chain
    case ${1:-} in
      ''|*[!0-9]*)
        grep -qxF -- "$*" "$state" 2>/dev/null || { echo "iptables: Bad rule (does a matching rule exist in that chain?)." >&2; exit 1; }
        awk -v r="$*" '!done && $0 == r { done = 1; next } { print }' "$state" > "$state.new";;
      *)
        n=$1; lines=$(count); lines=${lines//[[:space:]]/}
        [ "$n" -ge 1 ] && [ "$n" -le "$lines" ] || { echo "iptables: Index of deletion too big." >&2; exit 1; }
        awk -v n="$n" 'NR != n' "$state" > "$state.new";;
    esac
    mv "$state.new" "$state";;
esac
exit 0
EOF
cp "$T/bin/iptables" "$T/stateful-iptables"
stub sysctl < /dev/null
stub ethtool < /dev/null
stub dnsmasq <<'EOF'
mkdir "$T/port" 2>/dev/null ||
  { echo "dnsmasq: failed to create listening socket for 192.168.77.1: Address already in use" >&2; exit 2; }
( trap 'exec /bin/bash -c "sleep 0.3; rmdir \"\$0\"" "$T/port"' TERM; while :; do sleep 0.1; done ) > /dev/null 2>&1 &
echo $! > "$T/dnsmasq.pid"
EOF
echo "default via 10.0.2.2 dev eth0 proto dhcp src 10.0.2.15 metric 100" > "$T/default-route"
run() { /bin/bash "$T/repo/scripts/vm-net-up.sh" > "$T/out" 2>&1; sleep 0.8; }	# (and what was ended has had time to go)
runq() { /bin/bash "$T/repo/scripts/vm-net-up.sh" "$@" > "$T/out" 2> "$T/err"; }
serving() { [ -d "$T/port" ] && kill -0 "$(cat "$T/dnsmasq.pid")" 2>/dev/null; }
no_empty_o() { awk '$1 == "iptables" { for (i = 2; i <= NF; i++) if ($i == "-o" && (i == NF || $(i + 1) ~ /^-/)) bad = 1 } END { exit bad }' "$T/calls"; }

run; first=$(cat "$T/dnsmasq.pid")
check 'the first run starts dnsmasq on xnu0' serving
check '... and says so, and where the NAT goes' grep -q 'NAT via eth0, dnsmasq: yes$' "$T/out"
check '... with the NAT rule on the default route'"'"'s interface' called '^iptables -w 5 -t nat -A POSTROUTING .* -o eth0 -j MASQUERADE'

run
check 'after a second run (the next start of the hosted system) a dnsmasq is serving' serving
check '... a new one, the first having been ended' [ "$(cat "$T/dnsmasq.pid")" != "$first" ]
check '... and none was started while the old one still held the address' not grep -q 'Address already in use' "$T/out"
run
check 'after a third run too' serving

# a dnsmasq that cannot start (something else has the address): the script must not report it as there
pkill -f "$T/bin/dnsmasq"; wait_for 3 not test -d "$T/port"; mkdir "$T/port"
run
check 'a dnsmasq that did not start is reported, not "dnsmasq: yes"' grep -q 'dnsmasq: DID NOT START' "$T/out"
rmdir "$T/port"

# an uplink with a smaller MTU (e.g. 1460): the link gets it, and DHCP tells the hosted system (option 26)
echo "2: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1460 qdisc mq state UP mode DEFAULT group default qlen 1000" > "$T/uplink"
: > "$T/calls"; run
check 'an uplink of MTU 1460 gives xnu0 the same MTU' called '^ip link set dev xnu0 mtu 1460$'
check '... and dnsmasq hands it out' called '^dnsmasq .*--dhcp-option=26,1460 '
check '... and the script says so' grep -q 'xnu0 192.168.77.1/24 mtu 1460 up' "$T/out"
check '... and answers at once: no echo-request check of an address on a link that is the hosted system'"'"'s alone' \
  called '^dnsmasq .*--dhcp-authoritative --no-ping '
rm "$T/uplink"

# a second hosted system's link: its own subnet and dnsmasq; one link's packets to another are dropped
: > "$T/calls"; /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu1 78 > "$T/out" 2>&1
check 'xnu1 78: the link is 192.168.78.1/24' called '^ip addr replace 192.168.78.1/24 dev xnu1$'
check '... NATed on its own' called '^iptables -w 5 -t nat -A POSTROUTING -s 192.168.78.0/24 -o eth0 -j MASQUERADE$'
check '... with a dnsmasq of its own (pid and lease files)' called "^dnsmasq --interface=xnu1 .*--pid-file=$T/run/dnsmasq-xnu1.pid --dhcp-leasefile=$T/run/dnsmasq-xnu1.leases$"
check '... and link-to-link forwarding dropped as the first XNU-FWD rule' \
  [ "$(sed -n '1p' "$T/iptables-filter-XNU-FWD")" = '-i xnu+ -o xnu+ -j DROP' ]
check '... while xnu0'"'"'s dnsmasq was left alone' serving
check 'a link not named xnuN is refused' not /bin/bash "$T/repo/scripts/vm-net-up.sh" eth0 78
check 'an octet out of range is refused' not /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu1 300

# a host without a default route has nothing to NAT to
: > "$T/default-route"; : > "$T/calls"
run
check 'without a default route no NAT rule is added' not grep -Eq '^iptables -w 5 -t nat -[AI] ' "$T/calls"
check '... and iptables is never called with an empty interface' no_empty_o
check '... and the script says there is none' grep -q 'NAT none (this host has no default route)' "$T/out"
check '... while dnsmasq is still started' serving

# a guest's DNS name: the host's tag by default, GUEST_NAME when given; a changed name restarts dnsmasq
unset GUEST_NAME
echo "default via 10.0.2.2 dev eth0 proto dhcp src 10.0.2.15 metric 100" > "$T/default-route"
stub uname <<'EOF'
[ "${1:-}" = -n ] && echo ci_box-7.example.com
EOF
stub dnsmasq <<'EOF'
pidfile=
for a in "$@"; do case $a in --pid-file=*) pidfile=${a#--pid-file=};; esac; done
( while :; do sleep 0.1; done ) >/dev/null 2>&1 &
echo $! > "$pidfile"
EOF
hosts_is() { printf '%s\n' "$1" | cmp -s - "$T/run/dnsmasq-xnu1.hosts"; }
extract_link_rules() {
  local f=$1 ifc=$2 line parts i
  [ -f "$f" ] || return 0
  while IFS= read -r line; do
    read -ra parts <<< "$line"
    for i in "${!parts[@]}"; do
      case ${parts[$i]} in -i|-o)
        if [ "${parts[$((i + 1))]:-}" = "$ifc" ]; then printf '%s\n' "$line"; break; fi;;
      esac
    done
  done < "$f"
}
fw_expected_29a1a86() {
  local ifc=$1 oct=$2 up=$3 net=192.168.$2 c
  shift 3
  {
    printf '%s\n' "! -s $net.0/24 -i $ifc -j DROP"
    printf '%s\n' "-i $ifc -m state --state INVALID -j DROP"
    printf '%s\n' "-o $ifc -m state --state RELATED,ESTABLISHED -j ACCEPT"
    if [ -n "$up" ]; then
      for c in "$@"; do
        if [ "$c" = 0.0.0.0/0 ]; then printf '%s\n' "-i $ifc -o $up -j ACCEPT"
        else printf '%s\n' "-d $c -i $ifc -o $up -j ACCEPT"; fi
      done
    fi
    printf '%s\n' "-d 169.254.0.0/16 -i $ifc -j DROP"
    printf '%s\n' "-d 10.0.0.0/8 -i $ifc -j DROP"
    printf '%s\n' "-d 172.16.0.0/12 -i $ifc -j DROP"
    printf '%s\n' "-d 192.168.0.0/16 -i $ifc -j DROP"
    printf '%s\n' "-d 100.64.0.0/10 -i $ifc -j DROP"
    [ -z "$up" ] || printf '%s\n' "-i $ifc -o $up -j ACCEPT"
    printf '%s\n' "-i $ifc -j DROP"
  } | awk '!seen[$0]++'
}
forward_rules_are() {
  local ifc=$1 oct=$2 up=$3
  shift 3
  extract_link_rules "$T/iptables-filter-XNU-FWD" "$ifc" > "$T/got"
  fw_expected "$ifc" "$oct" "$up" "$@" > "$T/want"
  cmp -s "$T/got" "$T/want"
}
input_expected_29a1a86() {
  local ifc=$1 oct=$2 net=192.168.$2 p
  shift 2
  printf '%s\n' "-d $net.1/32 -i $ifc -m state --state RELATED,ESTABLISHED -j ACCEPT"
  printf '%s\n' "-d 255.255.255.255/32 -i $ifc -p udp -m udp --dport 67 -j ACCEPT"
  printf '%s\n' "-d $net.1/32 -i $ifc -p udp -m udp --dport 67 -j ACCEPT"
  printf '%s\n' "-d $net.1/32 -i $ifc -p udp -m udp --dport 53 -j ACCEPT"
  printf '%s\n' "-d $net.1/32 -i $ifc -p tcp -m tcp --dport 53 -j ACCEPT"
  printf '%s\n' "-d $net.1/32 -i $ifc -p icmp -m icmp --icmp-type 8 -j ACCEPT"
  for p in "$@"; do printf '%s\n' "-d $net.1/32 -i $ifc -p tcp -m tcp --dport $p -j RETURN"; done
}
fw_expected() { fw_expected_29a1a86 "$@"; }
input_expected() {
  local ifc=$1 oct=$2 net=192.168.$2 p
  shift 2
  printf '%s\n' "-s $net.0/24 -d $net.1/32 -i $ifc -m state --state RELATED,ESTABLISHED -j ACCEPT"
  printf '%s\n' "-s 0.0.0.0/32 -d 255.255.255.255/32 -i $ifc -p udp -m udp --sport 68 --dport 67 -j ACCEPT"
  printf '%s\n' "-s $net.0/24 -d 255.255.255.255/32 -i $ifc -p udp -m udp --dport 67 -j ACCEPT"
  printf '%s\n' "-s $net.0/24 -d $net.1/32 -i $ifc -p udp -m udp --dport 67 -j ACCEPT"
  printf '%s\n' "-s $net.0/24 -d $net.1/32 -i $ifc -p udp -m udp --dport 53 -j ACCEPT"
  printf '%s\n' "-s $net.0/24 -d $net.1/32 -i $ifc -p tcp -m tcp --dport 53 -j ACCEPT"
  printf '%s\n' "-s $net.0/24 -d $net.1/32 -i $ifc -p icmp -m icmp --icmp-type 8 -j ACCEPT"
  for p in "$@"; do printf '%s\n' "-s $net.0/24 -d $net.1/32 -i $ifc -p tcp -m tcp --dport $p -j RETURN"; done
  printf '%s\n' "-i $ifc -j DROP"
}
input_rules_are() {
  local ifc=$1 oct=$2
  shift 2
  extract_link_rules "$T/iptables-filter-XNU-IN" "$ifc" > "$T/got"
  input_expected "$ifc" "$oct" "$@" > "$T/want"
  cmp -s "$T/got" "$T/want"
}
line_count() { if [ -f "$1" ]; then grep -cxF -- "$2" "$1" 2>/dev/null || true; else echo 0; fi; }
raw_pair_ok() {
  local ifc=$1 oct=$2 chain=${3:-XNU-RAW} a="-s 0.0.0.0/32 -i $1 -p udp -m udp --sport 68 --dport 67 -j ACCEPT"
  local d="! -s 192.168.$2.0/24 -i $1 -j DROP" f=$T/iptables-raw-$chain an dn
  [ "$(line_count "$f" "$a")" = 1 ] && [ "$(line_count "$f" "$d")" = 1 ] || return 1
  an=$(grep -nxF -- "$a" "$f" | cut -d: -f1); dn=$(grep -nxF -- "$d" "$f" | cut -d: -f1)
  [ -n "$an" ] && [ -n "$dn" ] && [ "$an" -lt "$dn" ]
}
nat_count() {
  local oct=$1 line n=0
  [ -f "$T/iptables-nat-POSTROUTING" ] || { echo 0; return; }
  while IFS= read -r line; do
    case $line in "-s 192.168.$oct.0/24 "*" -j MASQUERADE") n=$((n + 1));; esac
  done < "$T/iptables-nat-POSTROUTING"
  echo "$n"
}
no_ipt_writes() { not grep -Eq '^iptables -w 5( -t [^ ]+)? -[AIDN]( |$)' "$T/calls"; }
clear_fw() { rm -f "$T"/iptables-filter-* "$T"/iptables-raw-* "$T"/iptables-nat-* "$T"/iptables-mangle-*; }

: > "$T/calls"; /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu1 78 > "$T/out" 2>&1
pid1=$(cat "$T/run/dnsmasq-xnu1.pid" 2>/dev/null)
check 'without GUEST_NAME dnsmasq gets a hosts file' called "^dnsmasq --interface=xnu1 .*--dhcp-hostsfile=$T/run/dnsmasq-xnu1.hosts "
check '... naming the guest after the host tag' hosts_is '*:*:*:*:*:*,xnu-ci-box-7-g1'

: > "$T/calls"; GUEST_NAME=child-7 /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu1 78 > "$T/out" 2>&1
only_new() { local p; p=$(cat "$T/run/dnsmasq-xnu1.pid"); [ "$p" != "$pid1" ] && [ "$(pgrep -f "$T/bin/dnsmasq --interface=xnu1 ")" = "$p" ]; }
check 'GUEST_NAME is the guest'"'"'s DNS name' hosts_is '*:*:*:*:*:*,child-7'
check '... and a changed name restarts dnsmasq, which reads the hosts file at its start' called "^dnsmasq --interface=xnu1 .*--dhcp-hostsfile=$T/run/dnsmasq-xnu1.hosts "
check '... with no re-read signal sent' not grep -q '^sudo kill -HUP ' "$T/calls"
check '... and exactly one dnsmasq, the new one, serves xnu1' only_new
spoof_before_accept() {
  local f=$T/iptables-filter-XNU-FWD a u
  a=$(grep -nxF -- '! -s 192.168.78.0/24 -i xnu1 -j DROP' "$f" | cut -d: -f1)
  u=$(grep -nxF -- '-i xnu1 -o eth0 -j ACCEPT' "$f" | cut -d: -f1)
  [ "$(line_count "$f" '! -s 192.168.78.0/24 -i xnu1 -j DROP')" = 1 ] && [ -n "$a" ] && [ -n "$u" ] && [ "$a" -lt "$u" ]
}
check 'spoofed sources are dropped once, before the uplink ACCEPT' spoof_before_accept

: > "$T/calls"; GUEST_NAME=child-7 /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu1 78 > "$T/out" 2>&1
check 'the same name still restarts dnsmasq as before' called '^dnsmasq --interface=xnu1 '
check '... without a re-read signal in that run' not grep -q '^sudo kill -HUP ' "$T/calls"
check '... and the anti-spoof rule is still there once' \
  [ "$(line_count "$T/iptables-filter-XNU-FWD" '! -s 192.168.78.0/24 -i xnu1 -j DROP')" = 1 ]

bad_name() {
  : > "$T/calls"
  ! GUEST_NAME="$1" /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu1 78 > "$T/out" 2>&1 &&
    grep -qF "GUEST_NAME '$1' is not a guest name" "$T/out" && [ ! -s "$T/calls" ]
}
printf -v n64 'a%.0s' {1..64}
check 'a name cannot begin with -' bad_name -bad
check 'a name cannot end with -' bad_name bad-
check 'a name cannot have a dot' bad_name a.b
check 'a name cannot have a space' bad_name 'a b'
check 'a name cannot have 64 characters' bad_name "$n64"
check 'a name cannot be ignore (to dnsmasq: no DHCP for the guest)' bad_name ignore
check 'a name cannot be infinite (to dnsmasq: a lease time)' bad_name infinite
check 'a name cannot be digits (to dnsmasq: a lease time)' bad_name 1234
check 'a name cannot be digits and a unit (to dnsmasq: a lease time)' bad_name 5m
check 'a name cannot begin with a digit' bad_name 7up

printf -v n63 'a%.0s' {1..63}
: > "$T/calls"
GUEST_NAME="$n63" /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu2 79 > "$T/out" 2>&1; accepted=$?
check 'a 63-character name is accepted' [ "$accepted" = 0 ]
check '... and gets its dnsmasq started' called '^dnsmasq --interface=xnu2 '

stub uname <<'EOF'
[ "${1:-}" = -n ] && echo 9lives.example.com
EOF
: > "$T/calls"; /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu1 78 > "$T/out" 2>&1; accepted=$?
check 'a host name beginning with a digit still gives a default name, as it begins with xnu-' [ "$accepted" = 0 ]
check '... xnu-9lives-g1' hosts_is '*:*:*:*:*:*,xnu-9lives-g1'

# Repeated runs are a fixed point: every rule is there once, in its order, and a fixed-point run makes no writing call.
clear_fw
posture_rules_ok() {
  local ifc=$1 oct=$2
  [ "$(sed -n '1p' "$T/iptables-filter-FORWARD")" = '-i xnu+ -j XNU-FWD' ] &&
    [ "$(sed -n '2p' "$T/iptables-filter-FORWARD")" = '-o xnu+ -j XNU-FWD' ] &&
    [ "$(line_count "$T/iptables-filter-FORWARD" '-i xnu+ -j XNU-FWD')" = 1 ] &&
    [ "$(line_count "$T/iptables-filter-FORWARD" '-o xnu+ -j XNU-FWD')" = 1 ] &&
    [ "$(sed -n '1p' "$T/iptables-filter-XNU-FWD")" = '-i xnu+ -o xnu+ -j DROP' ] &&
    [ "$(line_count "$T/iptables-filter-XNU-FWD" '-i xnu+ -o xnu+ -j DROP')" = 1 ] &&
    forward_rules_are "$ifc" "$oct" eth0 &&
    [ "$(sed -n '1p' "$T/iptables-filter-INPUT")" = '-i xnu+ -j XNU-IN' ] &&
    [ "$(line_count "$T/iptables-filter-INPUT" '-i xnu+ -j XNU-IN')" = 1 ] &&
    input_rules_are "$ifc" "$oct" 2049 6379 &&
    [ "$(sed -n '1p' "$T/iptables-raw-PREROUTING")" = '-i xnu+ -j XNU-RAW' ] &&
    [ "$(line_count "$T/iptables-raw-PREROUTING" '-i xnu+ -j XNU-RAW')" = 1 ] &&
    raw_pair_ok "$ifc" "$oct" && [ "$(nat_count "$oct")" = 1 ]
}
posture_ok() {
  posture_rules_ok "$@" && [ "$(line_count "$T/iptables-filter-XNU-IN" '-j DROP')" = 0 ]
}
xt_snapshot() {
  rm -rf "${T:?}/$1"; mkdir "$T/$1"
  cp "$T"/iptables-* "$T/$1/"
}
line_before() {
  local a b
  a=$(grep -nF -- "$1" "$T/calls" | head -1 | cut -d: -f1)
  b=$(grep -nE -- "$2" "$T/calls" | head -1 | cut -d: -f1)
  [ -n "$a" ] && [ -n "$b" ] && [ "$a" -lt "$b" ]
}
no_link_rules() { [ ! -f "$1" ] || ! extract_link_rules "$1" "$2" | grep -q .; }
seed_raw_pair() {
  local ifc=$1 oct=$2
  printf '%s\n' "-s 0.0.0.0/32 -i $ifc -p udp -m udp --sport 68 --dport 67 -j ACCEPT"
  printf '%s\n' "! -s 192.168.$oct.0/24 -i $ifc -j DROP"
}
seed_nat() {
  printf '%s\n' "-s 192.168.$1.0/24 -o eth0 -j MASQUERADE"
}
seed_41df578() {
  clear_fw
  {
    echo '-i xnu+ -o xnu+ -j DROP'
    for spec in 'xnu0 77' 'xnu1 78'; do
      set -- $spec
      printf '%s\n' "! -s 192.168.$2.0/24 -i $1 -j DROP"
      printf '%s\n' "-i $1 -m state --state INVALID -j DROP"
      printf '%s\n' "-o $1 -m state --state RELATED,ESTABLISHED -j ACCEPT"
      printf '%s\n' "-i $1 -j ACCEPT"
    done
  } > "$T/iptables-filter-FORWARD"
  { seed_raw_pair xnu0 77; seed_raw_pair xnu1 78; } > "$T/iptables-raw-PREROUTING"
  { seed_nat 77; seed_nat 78; } > "$T/iptables-nat-POSTROUTING"
}
seed_29a1a86() {
  clear_fw
  {
    echo '-i xnu+ -o xnu+ -j DROP'
    fw_expected_29a1a86 xnu0 77 eth0
    fw_expected_29a1a86 xnu1 78 eth0
  } > "$T/iptables-filter-FORWARD"
  echo '-i xnu+ -j XNU-IN' > "$T/iptables-filter-INPUT"
  {
    input_expected_29a1a86 xnu0 77 2049 6379
    input_expected_29a1a86 xnu1 78 2049 6379
    echo '-j DROP'
  } > "$T/iptables-filter-XNU-IN"
  { seed_raw_pair xnu0 77; seed_raw_pair xnu1 78; } > "$T/iptables-raw-PREROUTING"
  { seed_nat 77; seed_nat 78; } > "$T/iptables-nat-POSTROUTING"
}
: > "$T/calls"; runq xnu0 77
check 'xnu0: the first run puts the whole posture in place' posture_ok xnu0 77
: > "$T/calls"; runq xnu0 77
check 'xnu0: the second run changes no rule' no_ipt_writes
check 'xnu0: ... and the posture is unchanged' posture_ok xnu0 77
: > "$T/calls"; runq xnu0 77
check 'xnu0: the third run changes no rule' no_ipt_writes
check 'xnu0: ... and the posture is still unchanged' posture_ok xnu0 77
extract_link_rules "$T/iptables-filter-XNU-FWD" xnu0 > "$T/xnu0-fw.before"
extract_link_rules "$T/iptables-filter-XNU-IN" xnu0 > "$T/xnu0-in.before"
cp "$T/iptables-raw-XNU-RAW" "$T/xnu0-raw.before"
: > "$T/calls"; runq xnu1 78
check 'xnu1: its run puts its own posture in place' posture_ok xnu1 78
extract_link_rules "$T/iptables-filter-XNU-FWD" xnu0 > "$T/xnu0-fw.after"
extract_link_rules "$T/iptables-filter-XNU-IN" xnu0 > "$T/xnu0-in.after"
check 'xnu1: ... and leaves xnu0'"'"'s FORWARD rules unchanged' cmp -s "$T/xnu0-fw.before" "$T/xnu0-fw.after"
check 'xnu1: ... and xnu0'"'"'s XNU-IN rules unchanged' cmp -s "$T/xnu0-in.before" "$T/xnu0-in.after"
check 'xnu1: ... with xnu0'"'"'s raw pair still in place' raw_pair_ok xnu0 77
xt_snapshot xt.before
: > "$T/calls"; runq xnu0 77
check 'xnu0 again: still a fixed point, with no writing call' no_ipt_writes
check 'xnu0 again: ... and the posture unchanged' posture_ok xnu0 77
xt_snapshot xt.after
check 'xnu0 again: ... byte-identical iptables state' diff -r "$T/xt.before" "$T/xt.after"

# An old host's wide accept is replaced in place; another link's old rules are not this run's business.
clear_fw
cat > "$T/iptables-filter-FORWARD" <<'EOF'
-i xnu+ -o xnu+ -j DROP
! -s 192.168.77.0/24 -i xnu0 -j DROP
-i xnu0 -m state --state INVALID -j DROP
-o xnu0 -m state --state RELATED,ESTABLISHED -j ACCEPT
-i xnu0 -j ACCEPT
! -s 192.168.78.0/24 -i xnu1 -j DROP
-i xnu1 -m state --state INVALID -j DROP
-o xnu1 -m state --state RELATED,ESTABLISHED -j ACCEPT
-i xnu1 -j ACCEPT
EOF
runq xnu0 77
check 'an upgraded host loses the old wide xnu0 accept' \
  [ "$(line_count "$T/iptables-filter-FORWARD" '-i xnu0 -j ACCEPT')" = 0 ]
check '... and xnu0 has exactly the new list' forward_rules_are xnu0 77 eth0
cat > "$T/want" <<'EOF'
! -s 192.168.78.0/24 -i xnu1 -j DROP
-i xnu1 -m state --state INVALID -j DROP
-o xnu1 -m state --state RELATED,ESTABLISHED -j ACCEPT
-i xnu1 -j ACCEPT
EOF
extract_link_rules "$T/iptables-filter-FORWARD" xnu1 > "$T/got"
check '... while xnu1'"'"'s old rules are untouched' cmp -s "$T/got" "$T/want"

# With the xtables lock held, every iptables call waits for it; without -w the stand-in fails as the real one does.
clear_fw
touch "$T/xtables-locked"
: > "$T/calls"; runq xnu0 77; status=$?
iptables_lines_wait() {
  grep -q '^iptables ' "$T/calls" &&
    awk '$1 == "iptables" && index($0, "iptables -w 5 ") != 1 { bad = 1 } END { exit bad }' "$T/calls"
}
check 'with the xtables lock held the run succeeds' [ "$status" = 0 ]
check '... and the posture is in place' posture_ok xnu0 77
check '... with every iptables call using -w 5' iptables_lines_wait
rm "$T/xtables-locked"

# A foreign rule at the top is put below the script's jumps, once, without being treated as one of its old rules.
foreign_once_below() {
  local f=$1 rule=$2 top=$3 n
  [ "$(line_count "$f" "$rule")" = 1 ] || return 1
  n=$(grep -nxF -- "$rule" "$f" | cut -d: -f1)
  [ -n "$n" ] && [ "$n" -gt "$top" ]
}
put_first() {
  local f=$1 rule=$2
  { printf '%s\n' "$rule"; cat "$f"; } > "$f.new"; mv "$f.new" "$f"
}
forward_foreign_ok() {
  [ "$(sed -n '1p' "$T/iptables-filter-FORWARD")" = '-i xnu+ -j XNU-FWD' ] &&
    [ "$(sed -n '2p' "$T/iptables-filter-FORWARD")" = '-o xnu+ -j XNU-FWD' ] &&
    foreign_once_below "$T/iptables-filter-FORWARD" '-o docker0 -j ACCEPT' 2
}
input_foreign_ok() {
  [ "$(sed -n '1p' "$T/iptables-filter-INPUT")" = '-i xnu+ -j XNU-IN' ] &&
    foreign_once_below "$T/iptables-filter-INPUT" '-p tcp -m tcp --dport 22 -j ACCEPT' 1
}
raw_foreign_ok() {
  [ "$(sed -n '1p' "$T/iptables-raw-PREROUTING")" = '-i xnu+ -j XNU-RAW' ] &&
    foreign_once_below "$T/iptables-raw-PREROUTING" '-p tcp -m tcp --dport 12345 -j ACCEPT' 1
}
clear_fw
runq xnu0 77
put_first "$T/iptables-filter-FORWARD" '-o docker0 -j ACCEPT'
runq xnu0 77
check 'a foreign rule at FORWARD rule 1 is put below the two jumps, once' forward_foreign_ok
put_first "$T/iptables-filter-INPUT" '-p tcp -m tcp --dport 22 -j ACCEPT'
runq xnu0 77
check 'a foreign ssh accept at INPUT rule 1 is put below the jump, once' input_foreign_ok
put_first "$T/iptables-raw-PREROUTING" '-p tcp -m tcp --dport 12345 -j ACCEPT'
runq xnu0 77
check 'a foreign raw PREROUTING rule at rule 1 is put below the jump, once' raw_foreign_ok

# Exact-token old-rule removal never treats an operator's LOG rule with a space in its prefix as a rule of this script.
seed_41df578
{ sed -n '1,5p' "$T/iptables-filter-FORWARD"; echo '-i xnu0 -j LOG --log-prefix "a b"'; sed -n '6,$p' "$T/iptables-filter-FORWARD"; } > "$T/fw.new"
mv "$T/fw.new" "$T/iptables-filter-FORWARD"
runq xnu0 77
printf '%s\n' '-i xnu0 -j LOG --log-prefix "a b"' > "$T/want"
extract_link_rules "$T/iptables-filter-FORWARD" xnu0 > "$T/got"
check 'an operator LOG rule with a spaced prefix survives an upgrade run' cmp -s "$T/got" "$T/want"
check '... and the old xnu0 FORWARD forms around it are gone' [ "$(wc -l < "$T/got")" -eq 1 ]

# Upgrading either old layout puts the chains in place before any old rule of this link is deleted.
check_upgrade_order() {
  line_before '-I FORWARD 1 -i xnu+ -j XNU-FWD' ' -D FORWARD( |$)' &&
    line_before '-I PREROUTING 1 -i xnu+ -j XNU-RAW' ' -D PREROUTING( |$)'
}
seed_41df578
: > "$T/calls"; runq xnu0 77; status=$?
check '41df578 upgrade: the run succeeds' [ "$status" = 0 ]
check '... xnu0 has the new posture' posture_ok xnu0 77
check '... no old xnu0 rule is left in FORWARD' no_link_rules "$T/iptables-filter-FORWARD" xnu0
check '... no old xnu0 rule is left in raw PREROUTING' no_link_rules "$T/iptables-raw-PREROUTING" xnu0
check '... chain jumps are inserted before old-rule deletes' check_upgrade_order
seed_29a1a86
: > "$T/calls"; runq xnu0 77; status=$?
check '29a1a86 upgrade: the run succeeds' [ "$status" = 0 ]
check '... xnu0 has the new per-link posture' posture_rules_ok xnu0 77
check '... no old xnu0 rule is left in FORWARD' no_link_rules "$T/iptables-filter-FORWARD" xnu0
check '... no old xnu0 rule is left in raw PREROUTING' no_link_rules "$T/iptables-raw-PREROUTING" xnu0
check '... chain jumps are inserted before old-rule deletes' check_upgrade_order

# A sibling not yet re-run keeps the access its own layout gave it, then converges when its own run comes.
xnu_in_only_xnu0() {
  [ -s "$T/iptables-filter-XNU-IN" ] &&
    awk 'NF && $0 !~ /(^| )-i xnu0( |$)/ { bad = 1 } END { exit bad }' "$T/iptables-filter-XNU-IN" &&
    ! grep -q 'xnu1' "$T/iptables-filter-XNU-IN" &&
    [ "$(line_count "$T/iptables-filter-XNU-IN" '-j DROP')" = 0 ]
}
seed_41df578
extract_link_rules "$T/iptables-filter-FORWARD" xnu1 > "$T/xnu1-fw.before"
extract_link_rules "$T/iptables-raw-PREROUTING" xnu1 > "$T/xnu1-raw.before"
runq xnu0 77
check '41df578 sibling: every XNU-IN rule after xnu0 names xnu0 alone' xnu_in_only_xnu0
extract_link_rules "$T/iptables-filter-FORWARD" xnu1 > "$T/xnu1-fw.after"
extract_link_rules "$T/iptables-raw-PREROUTING" xnu1 > "$T/xnu1-raw.after"
check '... xnu1'"'"'s old FORWARD rules are byte-identical' cmp -s "$T/xnu1-fw.before" "$T/xnu1-fw.after"
check '... xnu1'"'"'s old raw pair is byte-identical' cmp -s "$T/xnu1-raw.before" "$T/xnu1-raw.after"
runq xnu1 78
check '... and xnu1 gets its own input block when its run comes' input_rules_are xnu1 78 2049 6379
seed_29a1a86
extract_link_rules "$T/iptables-filter-XNU-IN" xnu1 > "$T/xnu1-in.before"
runq xnu0 77
chainwide_drop_last() {
  [ "$(sed -n '$p' "$T/iptables-filter-XNU-IN")" = '-j DROP' ] &&
    [ "$(line_count "$T/iptables-filter-XNU-IN" '-j DROP')" = 1 ]
}
check '29a1a86 sibling: the chain-wide drop stays last while xnu1 needs it' chainwide_drop_last
extract_link_rules "$T/iptables-filter-XNU-IN" xnu1 > "$T/xnu1-in.after"
check '... xnu1'"'"'s old XNU-IN rules are unchanged' cmp -s "$T/xnu1-in.before" "$T/xnu1-in.after"
runq xnu1 78
check '... after xnu1 runs the chain-wide drop is gone' [ "$(line_count "$T/iptables-filter-XNU-IN" '-j DROP')" = 0 ]
both_input_blocks() { input_rules_are xnu0 77 2049 6379 && input_rules_are xnu1 78 2049 6379; }
check '... and both links have their new input blocks' both_input_blocks

# XNU-CACHE sits in INPUT after the XNU-IN jump; a cache jump put back at the top does not displace it.
clear_fw
: > "$T/iptables-filter-XNU-CACHE"
echo '-p tcp -m tcp --dport 6379 -j XNU-CACHE' > "$T/iptables-filter-INPUT"
runq xnu0 77
check 'XNU-CACHE: INPUT starts with the XNU-IN jump' [ "$(sed -n '1p' "$T/iptables-filter-INPUT")" = '-i xnu+ -j XNU-IN' ]
check '... and the cache jump is there once' [ "$(line_count "$T/iptables-filter-INPUT" '-p tcp -m tcp --dport 6379 -j XNU-CACHE')" = 1 ]
{ echo '-p tcp -m tcp --dport 2049 -j XNU-CACHE'; cat "$T/iptables-filter-INPUT"; } > "$T/input.new"; mv "$T/input.new" "$T/iptables-filter-INPUT"
runq xnu0 77
check 'XNU-CACHE: a cache jump inserted at the top is put below the XNU-IN jump' \
  [ "$(sed -n '1p' "$T/iptables-filter-INPUT")" = '-i xnu+ -j XNU-IN' ]
check '... which is still there once' [ "$(line_count "$T/iptables-filter-INPUT" '-i xnu+ -j XNU-IN')" = 1 ]
check '... with both cache jumps present once' \
  bash -c '[ "$(grep -cxF -- "-p tcp -m tcp --dport 6379 -j XNU-CACHE" "$0")" = 1 ] && [ "$(grep -cxF -- "-p tcp -m tcp --dport 2049 -j XNU-CACHE" "$0")" = 1 ]' "$T/iptables-filter-INPUT"

# XNU_NET_ALLOW networks are canonicalised, placed after RELATED and before the private drops, and removed when unset.
clear_fw
: > "$T/calls"; XNU_NET_ALLOW='10.1.2.3/8 203.0.113.7/32' runq xnu0 77
check 'XNU_NET_ALLOW networks are canonical and in their place' forward_rules_are xnu0 77 eth0 10.0.0.0/8 203.0.113.7/32
: > "$T/calls"; XNU_NET_ALLOW='10.1.2.3/8 203.0.113.7/32' runq xnu0 77
check '... a second run with them changes nothing' no_ipt_writes
: > "$T/calls"; runq xnu0 77
check '... and unsetting the variable removes them' forward_rules_are xnu0 77 eth0
clear_fw
XNU_NET_ALLOW='0.0.0.0/0' XNU_NET_ALLOW_UNSAFE=1 runq xnu0 77
check 'XNU_NET_ALLOW 0.0.0.0/0 with XNU_NET_ALLOW_UNSAFE=1 is the uplink accept right after RELATED, not a second copy' \
  forward_rules_are xnu0 77 eth0 0.0.0.0/0
bad_allow() {
  : > "$T/calls"
  env XNU_NET_ALLOW="$1" /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu0 77 > "$T/out" 2> "$T/err"
  [ $? = 2 ] && grep -qxF "vm-net-up: XNU_NET_ALLOW: '$1' is not an IPv4 network (a.b.c.d/0-32)" "$T/err" && [ ! -s "$T/calls" ]
}
for v in '10.0.0' '10.0.0.0/33' '256.1.1.1/8' '10.0.0/8' '10.0.0.01/8' '10.0.0.0/08' '10.0.0.0/8;reboot' '-j'; do
  check "a bad XNU_NET_ALLOW value is refused before any command: $v" bad_allow "$v"
done
unsafe_refused() {
  : > "$T/calls"
  env XNU_NET_ALLOW="$1" /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu0 77 > "$T/out" 2> "$T/err"
  [ $? = 2 ] && grep -qF "vm-net-up: XNU_NET_ALLOW: '$1' reaches" "$T/err" &&
    grep -q 'XNU_NET_ALLOW_UNSAFE=1' "$T/err" && [ ! -s "$T/calls" ]
}
for v in 0.0.0.0/0 10.0.0.0/0 169.254.169.254/32 169.0.0.0/8 169.254.7.0/24; do
  check "XNU_NET_ALLOW reaching link-local is refused before any command: $v" unsafe_refused "$v"
done
clear_fw
XNU_NET_ALLOW='169.255.0.0/16' runq xnu0 77; status=$?
allow_169255_ok() { [ "$status" = 0 ] && forward_rules_are xnu0 77 eth0 169.255.0.0/16; }
check 'XNU_NET_ALLOW 169.255.0.0/16 does not overlap link-local and is accepted' allow_169255_ok
clear_fw
XNU_NET_ALLOW='169.254.169.254/32' XNU_NET_ALLOW_UNSAFE=1 runq xnu0 77; status=$?
metadata_unsafe_ok() { [ "$status" = 0 ] && forward_rules_are xnu0 77 eth0 169.254.169.254/32; }
check 'the metadata address itself is accepted with XNU_NET_ALLOW_UNSAFE=1' metadata_unsafe_ok
newline_refused() {
  : > "$T/calls"
  env "$1=$2" /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu0 77 > "$T/out" 2> "$T/err"
  [ $? = 2 ] && grep -qxF "$3" "$T/err" && [ ! -s "$T/calls" ]
}
allow_nl='10.0.0.0/8
203.0.113.0/24'
ports_nl='2049
6379'
check 'a newline in XNU_NET_ALLOW is refused before any command' newline_refused XNU_NET_ALLOW "$allow_nl"   'vm-net-up: XNU_NET_ALLOW has more than one line: give the networks on one line, separated by spaces'
check 'a newline in XNU_NET_HOST_PORTS is refused before any command' newline_refused XNU_NET_HOST_PORTS "$ports_nl"   'vm-net-up: XNU_NET_HOST_PORTS has more than one line: give the ports on one line, separated by spaces'

# Host ports default to the cache's, follow XNU_NET_HOST_PORTS, and a port no longer in it is pruned.
clear_fw
runq xnu0 77
: > "$T/calls"; XNU_NET_HOST_PORTS='2049 6380' runq xnu0 77
check 'XNU_NET_HOST_PORTS 2049 6380 gives exactly those RETURNs' input_rules_are xnu0 77 2049 6380
check '... and 6379 from the earlier run is gone' \
  [ "$(line_count "$T/iptables-filter-XNU-IN" '-s 192.168.77.0/24 -d 192.168.77.1/32 -i xnu0 -p tcp -m tcp --dport 6379 -j RETURN')" = 0 ]
bad_port() {
  : > "$T/calls"
  env XNU_NET_HOST_PORTS="$1" /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu0 77 > "$T/out" 2> "$T/err"
  [ $? = 2 ] && grep -qxF "vm-net-up: XNU_NET_HOST_PORTS: '$1' is not a port (1-65535)" "$T/err" && [ ! -s "$T/calls" ]
}
for p in 0 65536 22a 080; do check "a bad XNU_NET_HOST_PORTS value is refused before any command: $p" bad_port "$p"; done
clear_fw
XNU_NET_HOST_PORTS='' runq xnu0 77; status=$?
empty_host_ports_ok() { [ "$status" = 0 ] && input_rules_are xnu0 77; }
check 'XNU_NET_HOST_PORTS empty gives the link no RETURN rules' empty_host_ports_ok
check '... with the per-link drop still there'   [ "$(line_count "$T/iptables-filter-XNU-IN" '-i xnu0 -j DROP')" = 1 ]
clear_fw
runq xnu0 77
check 'XNU_NET_HOST_PORTS unset defaults to 2049 and 6379' input_rules_are xnu0 77 2049 6379

# Losing the default route removes the uplink accept, the allows and this network's NAT, but not the containment.
clear_fw
XNU_NET_ALLOW='10.1.2.3/8' runq xnu0 77
: > "$T/default-route"; : > "$T/calls"
runq xnu0 77
check 'without a default route the link has exactly the closed forwarding list' forward_rules_are xnu0 77 ''
check '... its MASQUERADE is gone' [ "$(nat_count 77)" = 0 ]
check '... no NAT rule is added' not grep -Eq '^iptables -w 5 -t nat -[AI] ' "$T/calls"
check '... and no iptables call has an empty -o' no_empty_o
echo "default via 10.0.2.2 dev eth0 proto dhcp src 10.0.2.15 metric 100" > "$T/default-route"

# A changed octet leaves nothing of the old network behind, while another link keeps its own rules.
clear_fw
runq xnu0 77
extract_link_rules "$T/iptables-filter-XNU-FWD" xnu0 > "$T/xnu0-fw.before"
extract_link_rules "$T/iptables-filter-XNU-IN" xnu0 > "$T/xnu0-in.before"
runq xnu1 78
runq xnu1 81
check 'a changed octet leaves no 192.168.78 rule in XNU-FWD, XNU-RAW, nat or XNU-IN' \
  not grep -h '192\.168\.78\.' "$T/iptables-filter-XNU-FWD" "$T/iptables-raw-XNU-RAW" "$T/iptables-nat-POSTROUTING" "$T/iptables-filter-XNU-IN"
check '... xnu1 has exactly the forwarding list of 81' forward_rules_are xnu1 81 eth0
check '... xnu1 has exactly the input list of 81' input_rules_are xnu1 81 2049 6379
extract_link_rules "$T/iptables-filter-XNU-FWD" xnu0 > "$T/xnu0-fw.after"
extract_link_rules "$T/iptables-filter-XNU-IN" xnu0 > "$T/xnu0-in.after"
check '... xnu0'"'"'s FORWARD rules are untouched' cmp -s "$T/xnu0-fw.before" "$T/xnu0-fw.after"
check '... and xnu0'"'"'s input rules are untouched' cmp -s "$T/xnu0-in.before" "$T/xnu0-in.after"

# Half or inverted raw pairs are completed in place, never with the drop above DHCP's accept.
raw_seed_ok() {
  clear_fw
  case $1 in
    drop) echo '! -s 192.168.78.0/24 -i xnu1 -j DROP' > "$T/iptables-raw-PREROUTING";;
    inverted)
      cat > "$T/iptables-raw-PREROUTING" <<'EOF'
! -s 192.168.78.0/24 -i xnu1 -j DROP
-s 0.0.0.0/32 -i xnu1 -p udp -m udp --sport 68 --dport 67 -j ACCEPT
EOF
      ;;
    accept) echo '-s 0.0.0.0/32 -i xnu1 -p udp -m udp --sport 68 --dport 67 -j ACCEPT' > "$T/iptables-raw-PREROUTING";;
  esac
  runq xnu1 78 && raw_pair_ok xnu1 78
}
check 'a raw drop alone gets DHCP'"'"'s accept above it' raw_seed_ok drop
check 'a raw drop above the accept is moved below it' raw_seed_ok inverted
check 'a raw accept alone gets its drop after it' raw_seed_ok accept

# Three runs keep the raw pair once each, in order.
clear_fw
for n in 1 2 3; do
  runq xnu1 78
  check "after run $n raw PREROUTING has the foreign-source drop and DHCP's accept once each, the accept above" raw_pair_ok xnu1 78
done

# A host without the raw table is still confined in XNU-FWD, and says so in exactly one stderr line.
stub iptables <<'EOF'
orig=("$@")
if [ "${1:-}" = -w ]; then shift 2; fi
[ "${1:-} ${2:-}" = "-t raw" ] && { echo "iptables: can't initialize iptables table 'raw': Table does not exist" >&2; exit 3; }
exec "$T/stateful-iptables" "${orig[@]}"
EOF
clear_fw
runq xnu1 78; status=$?
check 'without the raw table the script still succeeds' [ "$status" = 0 ]
check '... and says so in one line on stderr' grep -qxF 'vm-net-up: no raw table: foreign sources are dropped in FORWARD only' "$T/err"
check '... its only line there' [ "$(wc -l < "$T/err")" -eq 1 ]
check '... with foreign sources still dropped in XNU-FWD' grep -qxF -- '! -s 192.168.78.0/24 -i xnu1 -j DROP' "$T/iptables-filter-XNU-FWD"
cp "$T/stateful-iptables" "$T/bin/iptables"

# A raw table that cannot be listed for another reason stops before anything is written for the link.
stub iptables <<'EOF2'
orig=("$@")
if [ "${1:-}" = -w ]; then shift 2; fi
[ "${1:-} ${2:-} ${3:-}" = "-t raw -S" ] && { echo "Another app is currently holding the xtables lock." >&2; exit 4; }
exec "$T/stateful-iptables" "${orig[@]}"
EOF2
clear_fw
: > "$T/calls"; runq xnu1 78; status=$?
check 'a raw listing that fails otherwise gives exit 1' [ "$status" = 1 ]
check '... and says what failed' grep -qxF 'vm-net-up: iptables -t raw -S PREROUTING: Another app is currently holding the xtables lock.' "$T/err"
check '... not that there is no raw table' not grep -q 'no raw table' "$T/err"
check '... and dnsmasq is not called' not called '^dnsmasq '
cp "$T/stateful-iptables" "$T/bin/iptables"

# A raw table that can be listed but not written fails closed: the old drop is not deleted to let DHCP through.
stub iptables <<'EOF'
orig=("$@")
if [ "${1:-}" = -w ]; then shift 2; fi
if [ "${1:-} ${2:-}" = "-t raw" ]; then
  case ${3:-} in -I|-A) echo 'iptables: raw inserts refused by the test' >&2; exit 1;; esac
fi
exec "$T/stateful-iptables" "${orig[@]}"
EOF
clear_fw
{ seed_raw_pair xnu1 78; } > "$T/iptables-raw-PREROUTING"
: > "$T/calls"; runq xnu1 78; status=$?
check 'refused raw inserts give a nonzero exit' [ "$status" != 0 ]
check '... stderr carries the iptables error' grep -q 'raw inserts refused by the test' "$T/err"
check '... and the fail-closed line' grep -qxF 'vm-net-up: raw PREROUTING for xnu1 could not be put in place: stopping before the link comes up' "$T/err"
check '... not that there is no raw table' not grep -q 'no raw table' "$T/err"
check '... leaving xnu1'"'"'s old raw drop in place' [ "$(line_count "$T/iptables-raw-PREROUTING" '! -s 192.168.78.0/24 -i xnu1 -j DROP')" = 1 ]
check '... without calling dnsmasq' not called '^dnsmasq '
check '... and without bringing the link up' not grep -qxF 'ip link set xnu1 up' "$T/calls"
cp "$T/stateful-iptables" "$T/bin/iptables"

# The link's sysctls are set before it comes up; IPv6 may be missing, other sysctl failures are named and do not stop it.
clear_fw; : > "$T/calls"
runq xnu0 77
check 'sysctl disables IPv6 on the link' called '^sysctl -q -w net.ipv6.conf.xnu0.disable_ipv6=1$'
check '... sets arp_ignore' called '^sysctl -q -w net.ipv4.conf.xnu0.arp_ignore=1$'
check '... sets arp_announce' called '^sysctl -q -w net.ipv4.conf.xnu0.arp_announce=2$'
check '... and rp_filter' called '^sysctl -q -w net.ipv4.conf.xnu0.rp_filter=1$'
check '... disable_ipv6 before the address is replaced' \
  bash -c 'a=$(grep -nxF "sysctl -q -w net.ipv6.conf.xnu0.disable_ipv6=1" "$0" | cut -d: -f1); b=$(grep -nxF "ip addr replace 192.168.77.1/24 dev xnu0" "$0" | cut -d: -f1); [ -n "$a" ] && [ -n "$b" ] && [ "$a" -lt "$b" ]' "$T/calls"
check '... and before the link comes up' \
  bash -c 'a=$(grep -nxF "sysctl -q -w net.ipv6.conf.xnu0.disable_ipv6=1" "$0" | cut -d: -f1); b=$(grep -nxF "ip link set xnu0 up" "$0" | cut -d: -f1); [ -n "$a" ] && [ -n "$b" ] && [ "$a" -lt "$b" ]' "$T/calls"
check 'the firewall is written before the link comes up' \
  bash -c 'a=$(grep -nE "^iptables.*( FORWARD| INPUT)( |$)" "$0" | head -1 | cut -d: -f1); b=$(grep -nxF "ip link set xnu0 up" "$0" | cut -d: -f1); [ -n "$a" ] && [ -n "$b" ] && [ "$a" -lt "$b" ]' "$T/calls"
check 'dnsmasq is told not to read the host'"'"'s /etc/hosts' called '^dnsmasq .*--dhcp-authoritative --no-ping --no-hosts '

stub sysctl <<'EOF'
case $* in
  *net.ipv6.conf.xnu0.disable_ipv6=1*)
    echo 'sysctl: cannot stat /proc/sys/net/ipv6/conf/xnu0/disable_ipv6: No such file or directory' >&2; exit 1;;
esac
exit 0
EOF
: > "$T/calls"; runq xnu0 77; status=$?
check 'a host without IPv6 still succeeds' [ "$status" = 0 ]
check '... starts dnsmasq' called '^dnsmasq --interface=xnu0 '
check '... and does not complain about the missing key' not grep -q 'disable_ipv6' "$T/err"
stub sysctl <<'EOF'
echo 'sysctl: permission denied' >&2
exit 1
EOF
: > "$T/calls"; runq xnu0 77; status=$?
check 'a disable_ipv6 permission failure stops the script' [ "$status" = 1 ]
check '... saying IPv6 would stay on the link' grep -q 'sysctl net.ipv6.conf.xnu0.disable_ipv6=1: sysctl: permission denied: IPv6 stays on the link, stopping' "$T/err"
check '... before any iptables call' not grep -q '^iptables ' "$T/calls"
check '... and before dnsmasq' not called '^dnsmasq '
stub sysctl <<'EOF'
case $* in *net.ipv6.conf.xnu0.disable_ipv6=1*) exit 0;; esac
echo 'sysctl: permission denied' >&2
exit 1
EOF
: > "$T/calls"; runq xnu0 77; status=$?
check 'other sysctl permission failures do not stop the script' [ "$status" = 0 ]
check '... dnsmasq is still started' called '^dnsmasq --interface=xnu0 '
check '... stderr does not name disable_ipv6, which succeeded' not grep -q 'disable_ipv6' "$T/err"
check '... stderr names arp_ignore' grep -q 'sysctl net.ipv4.conf.xnu0.arp_ignore=1: sysctl: permission denied' "$T/err"
check '... stderr names arp_announce' grep -q 'sysctl net.ipv4.conf.xnu0.arp_announce=2: sysctl: permission denied' "$T/err"
check '... stderr names rp_filter' grep -q 'sysctl net.ipv4.conf.xnu0.rp_filter=1: sysctl: permission denied' "$T/err"
check '... stderr names ip_forward' grep -q 'sysctl net.ipv4.ip_forward=1: sysctl: permission denied' "$T/err"
stub sysctl < /dev/null

# A host whose iptables does not print a rule as it was written cannot be made safe by position: stop before dnsmasq.
stub iptables <<'EOF'
case " $* " in
  *" -t filter -I XNU-FWD "*|*" -t filter -A XNU-FWD "*)
    exec "$T/stateful-iptables" "$@" test-added-token;;
esac
exec "$T/stateful-iptables" "$@"
EOF
clear_fw; : > "$T/calls"
runq xnu0 77; status=$?
check 'a rule iptables does not show as written makes the script fail' [ "$status" = 1 ]
check '... with the self-check message' grep -q "does not show '-i xnu+ -o xnu+ -j DROP' as it was written" "$T/err"
check '... and without calling dnsmasq' not called '^dnsmasq '
cp "$T/stateful-iptables" "$T/bin/iptables"

# Processes whose command line merely mentions this dnsmasq are not it; the real one's successor is named dnsmasq too.
clear_fw
alive() { case $(ps -o stat= -p "$1") in ''|Z*) return 1;; esac; }
( exec -a "$T/decoy dnsmasq --interface=xnu1 " sleep 1000 ) & decoy=$!
runq xnu1 78
old=$(cat "$T/run/dnsmasq-xnu1.pid")
: > "$T/calls"; runq xnu1 78
check 'a process whose command line only has dnsmasq --interface=xnu1 in it is not ended' not grep -qxF "sudo kill $decoy" "$T/calls"
check '... and is still running' alive "$decoy"
check '... while the dnsmasq stand-in, named dnsmasq like the real one, was ended' grep -qxF "sudo kill $old" "$T/calls"
check '... and its successor is named dnsmasq too' [ "$(cat "/proc/$(cat "$T/run/dnsmasq-xnu1.pid")/comm")" = dnsmasq ]
kill "$decoy"; wait "$decoy" 2>/dev/null

: > "$T/calls"; ( umask 077; GUEST_NAME=child-3 /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu3 80 > "$T/out" 2>&1 )
check 'under umask 077 the hosts file is mode 644 (dnsmasq reads it after giving up root)' [ "$(ls -l "$T/run/dnsmasq-xnu3.hosts" | cut -c1-10)" = -rw-r--r-- ]
check '... holding the name' cmp -s "$T/run/dnsmasq-xnu3.hosts" <(printf '%s\n' '*:*:*:*:*:*,child-3')
check '... moved into place, no temporary file left' not test -e "$T/run/dnsmasq-xnu3.hosts.new"

# The guest's DNS goes to fixed public resolvers, never the host's own (on a cloud host, the metadata server, which answers
# the host's internal names); the lease time is XNU_NET_LEASE's, checked before anything changes.
dnsmasq_line() { grep '^dnsmasq --interface=xnu0 ' "$T/calls" | tail -1; }
public_resolvers_only() {
  local l; l=" $(dnsmasq_line) "
  [[ $l == *" --no-resolv "* && $l == *" --server=8.8.8.8 "* && $l == *" --server=1.1.1.1 "* &&
    $l == *" --stop-dns-rebind "* ]] && [ "$(grep -o -- '--server=' <<< "$l" | wc -l)" = 2 ]
}
clear_fw; : > "$T/calls"; runq xnu0 77
check 'dnsmasq asks only 8.8.8.8 and 1.1.1.1, not the host'"'"'s resolver, and refuses rebinding' public_resolvers_only
check '... and leases for 12h by default' called '^dnsmasq --interface=xnu0 .*--dhcp-range=192\.168\.77\.2,192\.168\.77\.50,12h '
for v in infinite 90m; do
  : > "$T/calls"; XNU_NET_LEASE=$v runq xnu0 77
  check "XNU_NET_LEASE=$v is the lease time" called "^dnsmasq --interface=xnu0 .*--dhcp-range=192\\.168\\.77\\.2,192\\.168\\.77\\.50,$v "
done
bad_lease() {
  : > "$T/calls"
  env XNU_NET_LEASE="$1" /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu0 77 > "$T/out" 2> "$T/err"
  [ $? = 2 ] && grep -q XNU_NET_LEASE "$T/err" && [ ! -s "$T/calls" ]
}
for v in '12h --server=10.0.0.1' 5x 0h ''; do check "a bad XNU_NET_LEASE is refused before any command: '$v'" bad_lease "$v"; done
finish
