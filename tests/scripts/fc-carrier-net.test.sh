#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# scripts/fork/fc-carrier-net.sh against a stateful ip and the stateful iptables stand-in of vm-net-up.test.sh,
# with the real scripts/vm-net-up.sh for the cases that prove the guest link is quiescent before the uplink is
# changed and NAT is in place before that link comes up. The stand-ins keep all network state in this test's files.
# shellcheck source-path=SCRIPTDIR disable=SC1091
. "$(dirname "$0")/lib.sh"
# One run at a time on a machine, as in vm-net-up.test.sh: the real vm-net-up.sh finds dnsmasq processes by command line.
# This test's dnsmasq never runs, but the lock is still needed against the stateful test; without it this test cannot
# be isolated and stops rather than risking a real same-user daemon.
if ! command -v flock > /dev/null; then
  echo "fc-carrier-net.test.sh: flock is required for isolation" >&2; exit 1
fi
exec 8> "/tmp/xnu-vm-net-up-test.$(id -u).lock" || { echo "fc-carrier-net.test.sh: cannot open the vm-net-up test lock" >&2; exit 1; }
flock -w 900 8 || { echo "fc-carrier-net.test.sh: cannot take the vm-net-up test lock" >&2; exit 1; }
sandbox_repo
mkdir -p "$T/run"
export GUEST_NAME=xnu-test-g0
unset VM_NET_UP
stub sudo <<'EOF'
args=()
for a in "$@"; do args+=("${a//\/run\//$T/run/}"); done
set -- "${args[@]}"
while [ $# -gt 0 ]; do case $1 in *=*) export "$1"; shift;; *) break;; esac; done
if [ "${1:-}" = kill ]; then
  echo "unexpected kill $*" > "$T/unexpected-kill"
  exit 1
fi
exec "$@"
EOF
stub ip <<'EOF'
show_xnu0() {
  if [ -e "$T/no-xnu0" ]; then
    echo 'Cannot find device "xnu0"' >&2; exit 1
  fi
  if [ -e "$T/malformed-xnu0" ]; then
    echo '3: xnu0: malformed output without flags'
  elif [ -f "$T/xnu0-up" ]; then
    echo '3: xnu0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noop state UP mode DEFAULT group default qlen 1000'
  else
    echo '3: xnu0: <BROADCAST,MULTICAST> mtu 1500 qdisc noop state DOWN mode DEFAULT group default qlen 1000'
  fi
}
case "$*" in
  "route show default") cat "$T/default-route";;
  "link show xnu0"|"link show dev xnu0") show_xnu0;;
  "link set xnu0 up"|"link set dev xnu0 up")
    if [ -e "$T/no-xnu0" ]; then echo 'Cannot find device "xnu0"' >&2; exit 1; fi
    : > "$T/xnu0-up";;
  "link set xnu0 down"|"link set dev xnu0 down")
    if [ -e "$T/no-xnu0" ]; then echo 'Cannot find device "xnu0"' >&2; exit 1; fi
    if [ -e "$T/fail-xnu0-down" ]; then echo 'RTNETLINK answers: Device or resource busy' >&2; exit 1; fi
    rm -f "$T/xnu0-up";;
  "link set eth0 up"|"link set dev eth0 up") : > "$T/up-eth0";;
  "link set eth1 up"|"link set dev eth1 up") : > "$T/up-eth1";;
  "-o -4 addr show dev eth0")
    if [ -f "$T/addrs-eth0" ]; then
      while IFS= read -r a; do
        [ -n "$a" ] && printf '2: eth0    inet %s brd 172.16.0.3 scope global eth0\n' "$a"
      done < "$T/addrs-eth0"
    fi;;
  "-o -4 addr show dev eth1")
    if [ -f "$T/addrs-eth1" ]; then
      while IFS= read -r a; do
        [ -n "$a" ] && printf '2: eth1    inet %s brd 172.16.0.3 scope global eth1\n' "$a"
      done < "$T/addrs-eth1"
    fi;;
  "addr add "*" dev eth0")
    args=$*; args=${args#addr add }; args=${args% dev eth0}
    printf '%s\n' "$args" >> "$T/addrs-eth0";;
  "addr add "*" dev eth1")
    args=$*; args=${args#addr add }; args=${args% dev eth1}
    printf '%s\n' "$args" >> "$T/addrs-eth1";;
  "route add default via "*" dev eth0"|"route add default via "*" dev eth1")
    args=$*; args=${args#route add default via }
    printf 'default via %s\n' "$args" > "$T/default-route";;
  "-o link show dev eth0")
    echo '2: eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc mq state UP mode DEFAULT group default qlen 1000';;
  "-o link show dev eth1")
    echo '2: eth1: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc mq state UP mode DEFAULT group default qlen 1000';;
esac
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
if [ "$op" = -A ] && [ "$table" = nat ] && [ "$chain" = POSTROUTING ] && [ -e "$T/fail-nat" ]; then
  case " $* " in
    *" -s 192.168.77.0/24 -o eth0 -j MASQUERADE "*)
      echo 'synthetic NAT failure' >&2; exit 1;;
  esac
fi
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
stub sysctl < /dev/null
stub ethtool < /dev/null
stub pgrep <<'EOF'
exit 1
EOF
stub dnsmasq <<'EOF'
exit 0
EOF
cat > "$T/fake-vm-net-up.sh" <<EOF
#!/bin/bash
echo "vm-net-up.sh \$*" >> "$T/calls"
rc=\$(cat "$T/vmnet-rc" 2>/dev/null || echo 0)
if [ "\$rc" = 0 ]; then ip link set xnu0 up > /dev/null 2>&1 || :; fi
exit "\$rc"
EOF
chmod +x "$T/fake-vm-net-up.sh"

FC="$T/repo/scripts/fork/fc-carrier-net.sh"
FAKE=0
reset_state() {
  : > "$T/calls"
  rm -f "$T/up-eth0" "$T/up-eth1" "$T/vmnet-rc" "$T/no-xnu0" "$T/malformed-xnu0" "$T/fail-xnu0-down" "$T/fail-nat"
  rm -f "$T"/iptables-*
  : > "$T/addrs-eth0"
  : > "$T/addrs-eth1"
  : > "$T/default-route"
  : > "$T/xnu0-up"	# fc-carrier-net.sh runs after vm-net-up.sh's first no-route boot setup, with xnu0 up
}
runfc() {
  RC=0
  if [ "$FAKE" = 1 ]; then
    VM_NET_UP="$T/fake-vm-net-up.sh" /bin/bash "$FC" "$@" > "$T/fc-out" 2> "$T/fc-err" || RC=$?
  else
    /bin/bash "$FC" "$@" > "$T/fc-out" 2> "$T/fc-err" || RC=$?
  fi
  return 0
}
runreal() {
  RC=0
  /bin/bash "$T/repo/scripts/vm-net-up.sh" xnu0 77 > "$T/vm-out" 2> "$T/vm-err" || RC=$?
  return 0
}
nat_rule_exact() {
  grep -qxF -- '-s 192.168.77.0/24 -o eth0 -j MASQUERADE' "$T/iptables-nat-POSTROUTING" 2>/dev/null
}
forward_rule_exact() {
  grep -qxF -- '-i xnu0 -o eth0 -j ACCEPT' "$T/iptables-filter-XNU-FWD" 2>/dev/null
}
no_masquerade_eth0() {
  [ ! -f "$T/iptables-nat-POSTROUTING" ] || ! grep -qF -- '-s 192.168.77.0/24 -o eth0 -j MASQUERADE' "$T/iptables-nat-POSTROUTING"
}
no_forward_out_eth0() {
  [ ! -f "$T/iptables-filter-XNU-FWD" ] || ! grep -qF -- '-o eth0' "$T/iptables-filter-XNU-FWD"
}
xnu0_is_down() { [ ! -e "$T/no-xnu0" ] && [ ! -e "$T/xnu0-up" ]; }
xnu0_is_up() { [ ! -e "$T/no-xnu0" ] && [ -e "$T/xnu0-up" ]; }
no_write_calls() {
  ! grep -Eq '^(sudo )?ip (link set|addr add|route add|addr replace)' "$T/calls" &&
    ! grep -Eq '^(sudo )?iptables .* -(N|A|I|D)( |$)' "$T/calls" &&
    ! grep -Eq '^(sudo )?(sysctl|ethtool|dnsmasq|tee|chmod|mv|kill)( |$)' "$T/calls" &&
    ! grep -q '^vm-net-up\.sh ' "$T/calls"
}
no_writes_or_iptables() {
  no_write_calls && ! grep -Eq '^(sudo )?iptables ' "$T/calls"
}
seed_correct_state() {
  printf '%s\n' '172.16.0.2/30' > "$T/addrs-eth0"
  printf '%s\n' 'default via 172.16.0.1 dev eth0' > "$T/default-route"
  printf '%s\n' '-s 192.168.77.0/24 -o eth0 -j MASQUERADE' > "$T/iptables-nat-POSTROUTING"
  printf '%s\n' '-i xnu0 -o eth0 -j ACCEPT' > "$T/iptables-filter-XNU-FWD"
}

# 1. First run: the guest link is quiescent, then the uplink is changed, then vm-net-up.sh runs. The pre-seeded
# rules stand for vm-net-up.sh's work.
reset_state
printf '%s\n' '-s 192.168.77.0/24 -o eth0 -j MASQUERADE' > "$T/iptables-nat-POSTROUTING"
printf '%s\n' '-i xnu0 -o eth0 -j ACCEPT' > "$T/iptables-filter-XNU-FWD"
FAKE=1
runfc
check 'first run: exit 0' [ "$RC" = 0 ]
check 'first run: the exact ok line' grep -qxF 'fc-carrier-net: ok eth0 172.16.0.2/30 via 172.16.0.1, xnu0 NATed' "$T/fc-out"
{
  printf '%s\n' 'ip link set dev xnu0 down'
  printf '%s\n' 'ip link set dev eth0 up'
  printf '%s\n' 'ip addr add 172.16.0.2/30 dev eth0'
  printf '%s\n' 'ip route add default via 172.16.0.1 dev eth0'
  printf '%s\n' 'vm-net-up.sh xnu0 77'
} > "$T/want"
awk '$0 == "ip link set dev xnu0 down" || $0 == "ip link set dev eth0 up" || $0 == "ip addr add 172.16.0.2/30 dev eth0" || $0 == "ip route add default via 172.16.0.1 dev eth0" || $0 == "vm-net-up.sh xnu0 77"' "$T/calls" > "$T/got"
check 'first run: xnu0 down, uplink, route, vm-net-up.sh in that order' cmp -s "$T/want" "$T/got"
check 'first run: vm-net-up.sh exactly once' [ "$(grep -cxF -- 'vm-net-up.sh xnu0 77' "$T/calls")" = 1 ]
check 'first run: the fake helper brought xnu0 back up' xnu0_is_up

# 2. The real vm-net-up.sh without a route writes no uplink rules; fc-carrier-net.sh quiesces xnu0, adds the route
# and reruns it. In that real run the NAT rule is in place before xnu0 is brought up.
reset_state
FAKE=0
runreal
check 'real vm-net-up.sh without a route: exit 0' [ "$RC" = 0 ]
check '... and no MASQUERADE rule for eth0' no_masquerade_eth0
check '... and no XNU-FWD rule out of eth0' no_forward_out_eth0
: > "$T/calls"
export XNU_NET_HOST_PORTS='2049 6379' XNU_NET_LEASE=12h XNU_NET_ALLOW='192.0.2.0/24' XNU_NET_ALLOW_UNSAFE=1
runfc
unset XNU_NET_HOST_PORTS XNU_NET_LEASE XNU_NET_ALLOW XNU_NET_ALLOW_UNSAFE
check 'real vm-net-up.sh after the route: fc-carrier-net exits 0' [ "$RC" = 0 ]
check '... with the exact ok line' grep -qxF 'fc-carrier-net: ok eth0 172.16.0.2/30 via 172.16.0.1, xnu0 NATed' "$T/fc-out"
check '... and the exact MASQUERADE rule is there now' nat_rule_exact
check '... and XNU-FWD has exactly xnu0 to eth0 ACCEPT' forward_rule_exact
check '... and xnu0 is up at the end' xnu0_is_up
{
  printf '%s\n' 'ip link set dev xnu0 down'
  printf '%s\n' 'ip link set dev eth0 up'
  printf '%s\n' 'ip addr add 172.16.0.2/30 dev eth0'
  printf '%s\n' 'ip route add default via 172.16.0.1 dev eth0'
  printf '%s\n' 'iptables -w 5 -t nat -A POSTROUTING -s 192.168.77.0/24 -o eth0 -j MASQUERADE'
  printf '%s\n' 'ip link set xnu0 up'
} > "$T/want"
awk '$0 == "ip link set dev xnu0 down" || $0 == "ip link set dev eth0 up" || $0 == "ip addr add 172.16.0.2/30 dev eth0" || $0 == "ip route add default via 172.16.0.1 dev eth0" || $0 == "iptables -w 5 -t nat -A POSTROUTING -s 192.168.77.0/24 -o eth0 -j MASQUERADE" || $0 == "ip link set xnu0 up"' "$T/calls" > "$T/got"
check 'real run: xnu0 down before uplink, NAT before xnu0 up' cmp -s "$T/want" "$T/got"
check 'real run: the carrier lease is pinned to infinite' grep -qF -- '--dhcp-range=192.168.77.2,192.168.77.50,infinite ' "$T/calls"
check 'real run: inherited host-port exceptions are not kept' not grep -Eq -- '--dport (2049|6379)( |$)' "$T/iptables-filter-XNU-IN"
check 'real run: inherited allowance exceptions are not kept' not grep -qxF -- '-d 192.0.2.0/24 -i xnu0 -o eth0 -j ACCEPT' "$T/iptables-filter-XNU-FWD"

# 3. A second run over the same correct state adds neither the address nor the route again and does not take the
# guest link down.
: > "$T/calls"
runfc
check 'second run: exit 0' [ "$RC" = 0 ]
check 'second run: the exact ok line' grep -qxF 'fc-carrier-net: ok eth0 172.16.0.2/30 via 172.16.0.1, xnu0 NATed' "$T/fc-out"
check 'second run: no ip addr add' not called '^ip addr add '
check 'second run: no ip route add' not called '^ip route add '
check 'second run: xnu0 is not taken down' not called '^ip link set( dev)? xnu0 down'

# --check over the fully set up state is read-only and exits 0.
: > "$T/calls"
runfc --check
check '--check on the full state: exit 0' [ "$RC" = 0 ]
check '--check on the full state: the exact ok line' grep -qxF 'fc-carrier-net: ok eth0 172.16.0.2/30 via 172.16.0.1, xnu0 NATed' "$T/fc-out"
check '--check on the full state: no write calls' no_write_calls

# A non-xnu uplink independent of the guest link remains valid.
reset_state
printf '%s\n' '-s 192.168.77.0/24 -o eth1 -j MASQUERADE' > "$T/iptables-nat-POSTROUTING"
printf '%s\n' '-i xnu0 -o eth1 -j ACCEPT' > "$T/iptables-filter-XNU-FWD"
FAKE=1
runfc --if eth1
check 'independent uplink eth1: exit 0' [ "$RC" = 0 ]
check 'independent uplink eth1: the exact ok line' grep -qxF 'fc-carrier-net: ok eth1 172.16.0.2/30 via 172.16.0.1, xnu0 NATed' "$T/fc-out"
check 'independent uplink eth1: the eth1 route is there' grep -qxF 'default via 172.16.0.1 dev eth1' "$T/default-route"
check 'independent uplink eth1: xnu0 is up at the end' xnu0_is_up
: > "$T/calls"
runfc --if eth1 --check
check 'independent uplink eth1 --check: exit 0' [ "$RC" = 0 ]
check 'independent uplink eth1 --check: the exact ok line' grep -qxF 'fc-carrier-net: ok eth1 172.16.0.2/30 via 172.16.0.1, xnu0 NATed' "$T/fc-out"
check 'independent uplink eth1 --check: read-only' no_write_calls

# 4. A default route that is not the contract route: exit 3 before any change. A competing foreign route makes even
# a matching route unsafe in either listing order; a metric on the one contract route is valid.
route_conflict_apply() {
  what=$1 route=$2 first=
  first=${route%%$'\n'*}
  reset_state
  FAKE=1
  printf '%s\n' "$route" > "$T/default-route"
  runfc
  check "conflicting route $what: exit 3" [ "$RC" = 3 ]
  check "conflicting route $what: stderr names the route" grep -qF -- "$first" "$T/fc-err"
  check "conflicting route $what: nothing changed, vm-net-up.sh and iptables not called" no_writes_or_iptables
}
route_conflict_check() {
  what=$1 route=$2 first=
  first=${route%%$'\n'*}
  reset_state
  seed_correct_state
  printf '%s\n' "$route" > "$T/default-route"
  runfc --check
  check "conflicting route $what on --check: exit 4" [ "$RC" = 4 ]
  check "conflicting route $what on --check: stderr names route" grep -q 'route' "$T/fc-err"
  check "conflicting route $what on --check: no ok line" not grep -q '^fc-carrier-net: ok ' "$T/fc-out"
  check "conflicting route $what on --check: read-only" no_write_calls
}
route_conflict_apply '(another gateway)' 'default via 192.0.2.1 dev eth0'
route_conflict_apply '(another interface)' 'default via 172.16.0.1 dev eth1'
desired='default via 172.16.0.1 dev eth0 metric 100'
foreign='default via 192.0.2.1 dev eth0 metric 10'
route_conflict_apply '(competing foreign first)' "$foreign"$'\n'"$desired"
route_conflict_apply '(competing foreign second)' "$desired"$'\n'"$foreign"
route_conflict_check '(competing foreign first)' "$foreign"$'\n'"$desired"
route_conflict_check '(competing foreign second)' "$desired"$'\n'"$foreign"

reset_state
seed_correct_state
printf '%s\n' 'default via 172.16.0.1 dev eth0 metric 100' > "$T/default-route"
runfc --check
check '--check with the contract route at metric 100: exit 0' [ "$RC" = 0 ]
check '--check with the contract route at metric 100: read-only' no_write_calls

reset_state
printf '%s\n' '172.16.0.2/30' > "$T/addrs-eth0"
printf '%s\n' '-s 192.168.77.0/24 -o eth0 -j MASQUERADE' > "$T/iptables-nat-POSTROUTING"
printf '%s\n' '-i xnu0 -o eth0 -j ACCEPT' > "$T/iptables-filter-XNU-FWD"
runfc --check
check '--check with address and rules but no route: exit 4' [ "$RC" = 4 ]
check '--check with address and rules but no route: stderr names route' grep -q 'route' "$T/fc-err"
check '--check with address and rules but no route: read-only' no_write_calls

# 5. Injected NAT failure in the real helper from the real no-route baseline: the direct ACCEPT can already have
# been staged, but xnu0 stays down, so guest forwarding is closed. Verification refuses the broken state too.
reset_state
FAKE=0
runreal
check 'NAT failure setup: real no-route vm-net-up.sh exits 0' [ "$RC" = 0 ]
: > "$T/calls"
: > "$T/fail-nat"
runfc
check 'injected NAT failure: fc-carrier-net exits 1' [ "$RC" = 1 ]
check 'injected NAT failure: stderr carries the helper failure' grep -qF 'vm-net-up.sh failed (exit 1)' "$T/fc-err"
check 'injected NAT failure: no ok line' not grep -q '^fc-carrier-net: ok ' "$T/fc-out"
check 'injected NAT failure: the outbound ACCEPT may have been staged' forward_rule_exact
check 'injected NAT failure: the MASQUERADE rule is absent' no_masquerade_eth0
check 'injected NAT failure: xnu0 stays down' xnu0_is_down
cp "$T/fc-out" "$T/nat-fail-out"; cp "$T/fc-err" "$T/nat-fail-err"
: > "$T/calls"
runfc --check
check 'injected NAT failure: --check exits 4' [ "$RC" = 4 ]
check 'injected NAT failure: --check names nat' grep -q 'nat' "$T/fc-err"
check 'injected NAT failure: --check is read-only' no_write_calls

# 6. vm-net-up.sh's own exit code is the exit code, with no ok line; because the run was not already correct, xnu0
# was quiesced first and stays down.
reset_state
FAKE=1
echo 7 > "$T/vmnet-rc"
runfc
check 'vm-net-up.sh failing with 7: exit 7' [ "$RC" = 7 ]
check 'vm-net-up.sh failing with 7: no ok line' not grep -q '^fc-carrier-net: ok ' "$T/fc-out"
check 'vm-net-up.sh failing with 7: xnu0 stays down' xnu0_is_down

# Verification is part of the safety boundary too: a helper that returns success without the rules does not leave
# xnu0 up. The fake helper brings it up, so the two downs are the pre-repair one and the verification one.
reset_state
FAKE=1
runfc
check 'verification failure after helper success: exit 4' [ "$RC" = 4 ]
check 'verification failure after helper success: stderr names nat' grep -q 'nat' "$T/fc-err"
check 'verification failure after helper success: stderr names forward' grep -q 'forward' "$T/fc-err"
check 'verification failure after helper success: no ok line' not grep -q '^fc-carrier-net: ok ' "$T/fc-out"
check 'verification failure after helper success: xnu0 is down' xnu0_is_down
check 'verification failure after helper success: xnu0 was quiesced again' [ "$(grep -cxF -- 'ip link set dev xnu0 down' "$T/calls")" = 2 ]

# A failure even on an already correct rerun is fail-closed: the pre-check does not take xnu0 down, but the helper's
# nonzero exit does, because the post-failure rule state cannot be taken as the state that was there before.
reset_state
seed_correct_state
FAKE=1
echo 7 > "$T/vmnet-rc"
runfc
check 'correct rerun helper failure: exit 7' [ "$RC" = 7 ]
check 'correct rerun helper failure: xnu0 is down' xnu0_is_down
check 'correct rerun helper failure: exactly one quiesce' [ "$(grep -cxF -- 'ip link set dev xnu0 down' "$T/calls")" = 1 ]

# 7. Stale state is never enough for success. The selected link itself must exist, and the outbound rule must be
# exactly this guest link to this uplink with ACCEPT.
missing_link_case() {
  mode=$1
  reset_state
  seed_correct_state
  rm -f "$T/xnu0-up"; : > "$T/no-xnu0"
  FAKE=1
  if [ "$mode" = check ]; then runfc --check; else runfc; fi
  check "missing xnu0 $mode: exit 4" [ "$RC" = 4 ]
  check "missing xnu0 $mode: stderr names link" grep -q 'link' "$T/fc-err"
  check "missing xnu0 $mode: no ok line" not grep -q '^fc-carrier-net: ok ' "$T/fc-out"
  check "missing xnu0 $mode: no writes" no_write_calls
  check "missing xnu0 $mode: vm-net-up.sh not called" not called '^vm-net-up\.sh '
}
missing_link_case check
missing_link_case apply

reset_state
seed_correct_state
: > "$T/malformed-xnu0"
runfc --check
check 'malformed xnu0 output: exit 4' [ "$RC" = 4 ]
check 'malformed xnu0 output: stderr names link' grep -q 'link' "$T/fc-err"
check 'malformed xnu0 output: read-only' no_write_calls

reset_state
seed_correct_state
: > "$T/iptables-filter-XNU-FWD"
runfc --check
check 'empty existing XNU-FWD chain: exit 4' [ "$RC" = 4 ]
check 'empty existing XNU-FWD chain: stderr names forward' grep -q 'forward' "$T/fc-err"
check 'empty existing XNU-FWD chain: read-only' no_write_calls

bad_forward_fixture() {
  what=$1 rule=$2
  reset_state
  seed_correct_state
  printf '%s\n' "$rule" > "$T/iptables-filter-XNU-FWD"
  runfc --check
  check "$what: exit 4" [ "$RC" = 4 ]
  check "$what: stderr names forward" grep -q 'forward' "$T/fc-err"
  check "$what: no ok line" not grep -q '^fc-carrier-net: ok ' "$T/fc-out"
  check "$what: read-only" no_write_calls
}
bad_forward_fixture 'wrong-input ACCEPT is not the guest outbound rule' '-i xnu1 -o eth0 -j ACCEPT'
bad_forward_fixture 'DROP-only output rule is not the guest outbound rule' '-i xnu0 -o eth0 -j DROP'
bad_forward_fixture 'wrong-output ACCEPT is not the guest outbound rule' '-i xnu0 -o eth1 -j ACCEPT'

# 8. A failure to quiesce the selected link is a refusal before the uplink is touched.
reset_state
FAKE=1
: > "$T/fail-xnu0-down"
runfc
check 'xnu0 down failure: nonzero exit' [ "$RC" != 0 ]
check 'xnu0 down failure: stderr names xnu0' grep -q 'xnu0' "$T/fc-err"
check 'xnu0 down failure: uplink untouched' not called '^ip link set( dev)? eth0 up'
check 'xnu0 down failure: no address or route write' not grep -Eq '^ip (addr add|route add)' "$T/calls"
check 'xnu0 down failure: vm-net-up.sh not called' not called '^vm-net-up\.sh '

# 9. --check over address and route but no rules: nat and forward are missing, and nothing is changed or run.
reset_state
printf '%s\n' '172.16.0.2/30' > "$T/addrs-eth0"
printf '%s\n' 'default via 172.16.0.1 dev eth0' > "$T/default-route"
runfc --check
check '--check without rules: exit 4' [ "$RC" = 4 ]
check '--check without rules: stderr names nat' grep -q 'nat' "$T/fc-err"
check '--check without rules: stderr names forward' grep -q 'forward' "$T/fc-err"
check '--check without rules: read-only' no_write_calls

# 10. Bad values: exit 2 before the first command. IPv4 fields are canonical so later exact text comparisons cannot
# be bypassed by padding.
reserved_uplink_rejected() {
  ifc=$1 link=$2 mode=$3
  reset_state
  FAKE=1
  if [ "$mode" = check ]; then
    runfc --if "$ifc" --link "$link" --check
  else
    runfc --if "$ifc" --link "$link"
  fi
  check "--if $ifc with --link $link $mode: exit 2" [ "$RC" = 2 ]
  check "--if $ifc with --link $link $mode: stderr names the uplink" grep -qF -- "$ifc" "$T/fc-err"
  check "--if $ifc with --link $link $mode: no network command or side effect" [ ! -s "$T/calls" ]
}
reserved_uplink_rejected xnu0 xnu0 apply
reserved_uplink_rejected xnu0 xnu0 check
reserved_uplink_rejected xnu1 xnu2 apply
reserved_uplink_rejected xnu1 xnu2 check

bad_args() {
  what=$1; shift
  reset_state
  FAKE=1
  runfc "$@"
  check "$what: exit 2" [ "$RC" = 2 ]
  check "$what: nothing called" [ ! -s "$T/calls" ]
}
bad_args 'bad --if value' --if 'eth0;x'
bad_args '--addr without a prefix' --addr 172.16.0.2
bad_args '--addr octet over 255' --addr 300.1.1.1/30
bad_args '--addr with a padded octet' --addr 172.16.000.2/30
bad_args 'bad --gw value' --gw 1.2.3
bad_args '--gw with a padded octet' --gw 172.16.000.1
bad_args 'bad --link value' --link eth1
bad_args 'padded --link value' --link xnu01
bad_args '--octet 0' --octet 0
bad_args '--octet 255' --octet 255
bad_args 'padded --octet value' --octet 077
bad_args 'unknown option' --bogus
bad_args 'missing --if value' --if

reset_state
RC=0
VM_NET_UP=relative-vm-net-up /bin/bash "$FC" > "$T/fc-out" 2> "$T/fc-err" || RC=$?
check 'relative VM_NET_UP: exit 2' [ "$RC" = 2 ]
check 'relative VM_NET_UP: nothing called' [ ! -s "$T/calls" ]
check 'no unexpected kill was asked for' [ ! -e "$T/unexpected-kill" ]

finish
