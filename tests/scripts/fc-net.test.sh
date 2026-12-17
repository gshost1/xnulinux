#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-only
# fc-net.test.sh: tests for scripts/fork/fc-net-up.sh / fc-net-down.sh.
#   (a) stand-in ip / nft / tc / sysctl / id / curl / kill on PATH that record their argv (no root, no network change):
#       argument checks, addresses for N = 0 1 63 64 1023, the order property, undo on a failure at each step, exists,
#       no uplink, down twice, down with processes, down --all.
#   (b) the real scripts inside a throw-away network + mount + PID namespace (root: unshare -nmpf; not root: -Urnmpf).
#       "Uplink" = a veth to namespace wan holding 203.0.113.1 (public stand-in), 169.254.169.254 (metadata stand-in),
#       10.128.0.2 (private) and 203.0.113.99 (the host's "external" address). The microVM stand-in: fc-net-tapbridge.py
#       attaches to fc0 like Firecracker and copies frames to a tap g0 (172.16.0.2/30) in namespace vm<N>.
#       Listeners: plain accept-and-close TCP servers, bound only inside the test's own namespaces.
#       Skipped (and said so) where the kernel / AppArmor refuses the namespaces; FCNET_REQUIRE_B=1 makes that a failure.
# Scratch: $FCNET_TMP (default /var/tmp), removed at the end.  Usage: bash fc-net.test.sh
set -uo pipefail
HERE="$(dirname "$(readlink -f "$0")")"; FORK="$(readlink -f "$HERE/../../scripts/fork")"
UP="$FORK/fc-net-up.sh"; DOWN="$FORK/fc-net-down.sh"; BR="$HERE/fc-net-tapbridge.py"
# without its scratch folder the test stops: an empty $T would put the stand-ins in /bin
T=$(mktemp -d "${FCNET_TMP:-/var/tmp}/fcnet-test.XXXXXX") || { echo "ABORT: no scratch folder in ${FCNET_TMP:-/var/tmp}"; exit 1; }
trap 'rm -rf "$T"' EXIT
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "ok   $*"; }
bad() { fail=$((fail+1)); echo "FAIL $*"; }
check() { local l="$1"; shift; if "$@"; then ok "$l"; else bad "$l [rc ${RC:-} out: ${OUT:-}] [last calls: $(tail -4 "$S/calls" 2>/dev/null | tr '\n' '|')]"; fi; }

# =====================================================================================================================
# (a) stand-ins
# =====================================================================================================================
S="$T/state"; BIN="$T/bin"; mkdir -p "$BIN"
cat >"$BIN/_rec" <<'EOF'
# sourced by every stand-in: record the call (with the namespace it runs in), fail when it is the injected one
line="${STANDIN_NS:+[$STANDIN_NS] }$(basename "$0") $*"
printf '%s\n' "$line" >>"$S/calls"
if [[ -n "${FAIL_ON:-}" && "$line" == "$FAIL_ON" ]]; then echo "stand-in: injected failure: $line" >&2; exit 1; fi
EOF
cat >"$BIN/ip" <<'EOF'
#!/usr/bin/env bash
. "$(dirname "$0")/_rec"
ns="${STANDIN_NS:-}"
if [[ "$1" == -n ]]; then ns="$2"; shift 2; fi
case "$*" in
  "netns list") [[ -e "$S/nslist-noise" ]] && echo "Error: Peer netns reference is invalid." >&2; for f in "$S"/netns/*; do b=$(basename "$f"); [[ -f "$f" && "$b" != *.* ]] && echo "$b"; done; exit 0 ;;
  "netns add "*) [[ ! -e "$S/netns/$3" ]] || { echo "exists" >&2; exit 1; }; touch "$S/netns/$3" ;;
  "netns del "*) [[ -e "$S/netns/$3" ]] || exit 1
                 rm -f "$S/netns/$3" "$S/netns/$3".*
                 for l in "$S"/links/*.peer; do [[ -f "$l" && "$(cat "$l")" == "$3" ]] && rm -f "${l%.peer}" "$l"; done; exit 0 ;;
  "netns pids "*) cat "$S/netns/$3.pids" 2>/dev/null; exit 0 ;;
  "netns exec "*) n="$3"; shift 3; STANDIN_NS="$n" exec "$@" ;;
  "route show default") [[ -e "$S/no-route" ]] || echo "default via 10.0.0.1 dev ens4 proto dhcp src 10.128.0.9 metric 100"; exit 0 ;;
  "-4 -o addr show") [[ -e "$S/dump-intr" ]] && echo "Dump was interrupted and may be inconsistent." >&2; printf '1: lo    inet 127.0.0.1/8 scope host lo\n2: ens4    inet 10.128.0.9/32 metric 100 scope global dynamic ens4\n7: xnuc5    inet 198.18.0.21/30 scope global xnuc5\n'; exit 0 ;;
  "-o link show") for f in "$S"/links/*; do b=$(basename "$f"); [[ -f "$f" && "$b" != *.* ]] && echo "9: $b@if2: <BROADCAST> mtu 1500"; done; exit 0 ;;
  "-o link show dev "*) [[ -z "$ns" && -f "$S/links/$5" ]] && exit 0; echo "Device \"$5\" does not exist." >&2; exit 1 ;;
  "link add "*" type veth peer name "*" netns "*) [[ -z "$ns" ]] && { touch "$S/links/$3"; echo "$9" >"$S/links/$3.peer"; } ;;
  "link del dev "*) [[ -f "$S/links/$4" ]] || exit 1; rm -f "$S/links/$4" "$S/links/$4.peer" ;;
esac
exit 0
EOF
cat >"$BIN/nft" <<'EOF'
#!/usr/bin/env bash
. "$(dirname "$0")/_rec"
key() { echo "$*" | tr -c 'A-Za-z0-9.\n' '_'; }
if [[ "$*" == "-f -" ]]; then
  n=$(( $(ls "$S"/load.* 2>/dev/null | wc -l) + 1 )); cat >"$S/load.$n"; echo "${STANDIN_NS:-host}" >"$S/load.$n.ctx"
  [[ -z "${STANDIN_NS:-}" ]] && grep -q '^table inet xnu_fcnet ' "$S/load.$n" && { cp "$S/load.$n" "$S/hosttable"; cp "$S/run/hostext" "$S/hostext-at-load" 2>/dev/null; }
  exit 0
fi
[[ -z "${STANDIN_NS:-}" ]] || exit 0
case "$*" in
  "list table inet xnu_fcnet") [[ -f "$S/hosttable" ]] && exit 0; echo "Error: No such file or directory" >&2; exit 1 ;;
  "get element inet xnu_fcnet uplink "*) [[ -f "$S/hosttable" ]] && grep -qF "elements = $6" "$S/hosttable" ;;
  "get element inet xnu_fcnet kids "*) [[ -f "$S/elems/$(key "${*:6}")" ]] && exit 0; [[ -e "$S/get-broken" ]] && { echo "Error: netlink: Device or resource busy" >&2; exit 1; }; echo "Error: Could not process rule: No such file or directory" >&2; exit 1 ;;
  "add element inet xnu_fcnet kids "*) [[ -f "$S/hosttable" ]] && echo "${*:6}" >"$S/elems/$(key "${*:6}")" ;;
  "list set inet xnu_fcnet kids") [[ -f "$S/hosttable" ]] || { echo "Error: No such file or directory" >&2; exit 1; }
                                 echo "set kids { elements = { $(cat "$S"/elems/* 2>/dev/null | tr -d '{}' | paste -sd, -) } }" ;;
  "add element inet xnu_fcnet hostext "*) [[ -f "$S/hosttable" ]] && echo "${*:6}" >>"$S/hostext-added" ;;
  "delete element inet xnu_fcnet kids "*) [[ -f "$S/elems/$(key "${*:6}")" ]] && rm -f "$S/elems/$(key "${*:6}")" ;;
  "delete table inet xnu_fcnet") [[ -f "$S/hosttable" ]] && rm -f "$S/hosttable" "$S"/elems/* ;;
  *) echo "nft stand-in: unexpected $*" >&2; exit 9 ;;
esac
EOF
cat >"$BIN/sysctl" <<'EOF'
#!/usr/bin/env bash
. "$(dirname "$0")/_rec"
[[ "$*" == "-n net.netfilter.nf_conntrack_max" ]] && { cat "$S/ctmax" 2>/dev/null || echo 65536; }
[[ "$1 $2" == "-qw net.netfilter.nf_conntrack_max="* ]] && echo "${2#*=}" >"$S/ctmax"
[[ "$*" == "-n net.netfilter.nf_conntrack_helper" ]] && { [[ -e "$S/has-helper" ]] && echo 1 && exit 0; echo "sysctl: cannot stat /proc/sys/net/netfilter/nf_conntrack_helper: No such file or directory" >&2; exit 255; }
exit 0
EOF
for c in tc ps; do printf '#!/usr/bin/env bash\n. "$(dirname "$0")/_rec"\nexit 0\n' >"$BIN/$c"; done
cat >"$BIN/kill" <<'EOF'
#!/usr/bin/env bash
. "$(dirname "$0")/_rec"
rm -f "$S"/netns/*.pids; exit 0
EOF
printf '#!/usr/bin/env bash\n. "$(dirname "$0")/_rec"\necho 0\n' >"$BIN/id"
printf '#!/usr/bin/env bash\n. "$(dirname "$0")/_rec"\n[[ -f "$S/meta" ]] && cat "$S/meta" && exit 0\nexit 7\n' >"$BIN/curl"
cat >"$BIN/conntrack" <<'EOF'
#!/usr/bin/env bash
. "$(dirname "$0")/_rec"
echo "conntrack v1.4.8 (conntrack-tools): 0 flow entries have been deleted." >&2; exit 1
EOF
chmod +x "$BIN"/*
for c in ip nft tc sysctl id curl ps conntrack; do
  [[ "$(PATH="$BIN:$PATH" type -P "$c")" == "$BIN/$c" ]] || { echo "ABORT: $c is not the stand-in"; exit 1; }
done
# the scripts must not name these tools by absolute path (that would bypass the stand-ins)
if grep -nE '(/usr)?/s?bin/(ip|nft|tc|sysctl|iptables|conntrack)\b' "$UP" "$DOWN" "$FORK/fc-net-common.sh"; then echo "ABORT: absolute tool path"; exit 1; fi

reset() { rm -rf "$S"; mkdir -p "$S/netns" "$S/links" "$S/elems" "$S/run"; : >"$S/calls"; touch "$S/links/ens4"; }
sa() { # run a script with the stand-ins
  OUT=$(env PATH="$BIN:$PATH" S="$S" FCNET_RUN="$S/run" FCNET_DMI=/nonexistent "$@" 2>&1); RC=$?; }
mutations() { grep -vE '^(\[[^]]*\] )?(ip (-n [^ ]+ )?(netns list|netns pids|route show|-4 -o addr|-o link show)|nft (list|get) |sysctl -n |id |curl )' "$S/calls" | grep -vE '^ip netns exec ' || true; }
export S; export -f mutations
state_clean_of() { # <N>: no namespace, link or host rule of child N left
  [[ ! -e "$S/netns/xnu-c$1" && ! -e "$S/links/xnuc$1" ]] && ! ls "$S/elems" | grep -q "xnuc$1_"; }

reset
for a in "" 01 00 -1 1024 99999 abc 0x1 " 1" "1 " +1 1e3 ٣ "1 2" 1.0; do
  : >"$S/calls"; sa bash "$UP" "$a"
  if [[ $RC == 2 && -z "$(mutations)" ]]; then ok "up refuses id '$a' (exit 2, no change)"; else bad "up id '$a': rc $RC $OUT"; fi
done
: >"$S/calls"; sa bash "$UP"; check "up without argument: exit 2" test "$RC" = 2
: >"$S/calls"; sa bash "$UP" 1 2; check "up with two arguments: exit 2" test "$RC" = 2
for e in TO_MBIT=0 FROM_MBIT=x MAX_CHILDREN=2000 "UPLINK=a;b" HOST_EXTRA_ADDRS=1.2.3 HOST_EXTRA_ADDRS=1.2.3.256 \
         HOST_EXTRA_ADDRS=300.1.1.1 TAP_UID=-1 TAP_UID=01 TAP_UID=4294967295 TAP_GID=x "TAP_GID=1 2"; do
  : >"$S/calls"; sa env "$e" bash "$UP" 0
  if [[ $RC == 2 && -z "$(mutations)" ]]; then ok "up refuses $e (exit 2)"; else bad "up $e: rc $RC $OUT"; fi
done
for a in 01 -1 1024 x; do : >"$S/calls"; sa bash "$DOWN" "$a"; check "down refuses '$a' (exit 2)" test "$RC" = 2; done

# addresses
declare -A HOSTA=([0]=198.18.0.1 [1]=198.18.0.5 [63]=198.18.0.253 [64]=198.18.1.1 [1023]=198.18.15.253)
declare -A NSA=([0]=198.18.0.2 [1]=198.18.0.6 [63]=198.18.0.254 [64]=198.18.1.2 [1023]=198.18.15.254)
reset
for n in 0 1 63 64 1023; do
  : >"$S/calls"; sa bash "$UP" "$n"
  if [[ $RC == 0 && "$OUT" == *"xnu-c$n ${NSA[$n]} ip netns exec xnu-c$n"* ]] \
     && grep -qxF "ip addr add ${HOSTA[$n]}/30 dev xnuc$n" "$S/calls" \
     && grep -qxF "ip -n xnu-c$n addr add ${NSA[$n]}/30 dev out0" "$S/calls" \
     && grep -qxF "ip -n xnu-c$n route add default via ${HOSTA[$n]} dev out0" "$S/calls" \
     && grep -qxF "nft add element inet xnu_fcnet kids { \"xnuc$n\" . ${NSA[$n]} }" "$S/calls" \
     && grep -q "snat ip to ${NSA[$n]}\$" "$(ls -t "$S"/load.[0-9]* | grep -v ctx | head -1)"; then
    ok "up $n: outer ${HOSTA[$n]} / ${NSA[$n]}"
  else bad "up $n: rc $RC $OUT"; fi
done
check "host table loaded once for 5 children" test "$(grep -l '^table inet xnu_fcnet ' "$S"/load.[0-9]* | wc -l)" = 1
check "nf_conntrack_max raised to 2*2048*64" test "$(cat "$S/ctmax")" = 262144
echo 999999 >"$S/ctmax"; : >"$S/calls"; sa bash "$UP" 5
check "nf_conntrack_max never lowered" bash -c "! grep -q 'nf_conntrack_max=' '$S/calls' && test \$(cat '$S/ctmax') = 999999"

# the order property on a fresh host
reset; sa bash "$UP" 7
L() { grep -nF -- "$1" "$S/calls" | head -1 | cut -d: -f1; }
first_up=$(grep -nE 'link set dev .* up' "$S/calls" | head -1 | cut -d: -f1)
nsload=$(grep -n '^\[xnu-c7\] nft -f -' "$S/calls" | cut -d: -f1)
hostload=$(grep -n '^nft -f -' "$S/calls" | head -1 | cut -d: -f1)
check "order: namespace rules before the tap exists" test "$nsload" -lt "$(L 'tuntap add dev fc0')"
check "order: namespace rules before the veth exists" test "$nsload" -lt "$(L 'ip link add xnuc7')"
check "order: namespace rules before the first link up" test "$nsload" -lt "$first_up"
check "order: host table before the veth exists" test "$hostload" -lt "$(L 'ip link add xnuc7')"
check "order: host element before the host end comes up" test "$(L 'nft add element inet xnu_fcnet kids')" -lt "$(L 'ip link set dev xnuc7 up')"
check "order: IPv6 off on the host end before it comes up" test "$(L 'net.ipv6.conf.xnuc7.disable_ipv6=1')" -lt "$(L 'ip link set dev xnuc7 up')"
check "order: IPv6 off in the namespace before its links exist" test "$(L 'net.ipv6.conf.default.disable_ipv6=1')" -lt "$(L 'tuntap add dev fc0')"
check "fc0 gets the fixed MAC before it comes up" test "$(L 'link set dev fc0 address 02:00:ac:10:00:01')" -lt "$(L 'link set dev fc0 up')"
check "order: namespace sysctls (no redirects, no source route, ct timeout 7500, tcp_loose 0) before the tap exists" bash -c "l=\$(grep -n '^\[xnu-c7\] sysctl -qw .*net.ipv4.conf.all.accept_redirects=0 net.ipv4.conf.default.accept_redirects=0 net.ipv4.conf.all.send_redirects=0 net.ipv4.conf.default.send_redirects=0 net.ipv4.conf.all.accept_source_route=0 net.ipv4.conf.default.accept_source_route=0 net.netfilter.nf_conntrack_tcp_timeout_established=7500 net.netfilter.nf_conntrack_tcp_loose=0' '$S/calls' | cut -d: -f1); test -n \"\$l\" && test \$l -lt $(L 'tuntap add dev fc0')"
check "order: fc0 rp_filter=1 arp_ignore=1 before it comes up" test "$(L 'sysctl -qw net.ipv6.conf.fc0.disable_ipv6=1 net.ipv4.conf.fc0.rp_filter=1 net.ipv4.conf.fc0.arp_ignore=1')" -lt "$(L 'link set dev fc0 up')"
check "order: host end without redirects / source route before it comes up" test "$(L 'net.ipv4.conf.xnuc7.accept_redirects=0 net.ipv4.conf.xnuc7.send_redirects=0 net.ipv4.conf.xnuc7.accept_source_route=0')" -lt "$(L 'ip link set dev xnuc7 up')"
check "the host-wide conntrack timeout is not changed" bash -c "! grep -E '^sysctl .*tcp_timeout' '$S/calls'"
check "nf_conntrack_helper not written where the sysctl does not exist" bash -c "! grep -q 'nf_conntrack_helper=' '$S/calls'"
check "fc0 policer: ingress qdisc + matchall police at 1.5 x 20 Mbit/s, before fc0 comes up" bash -c "grep -qxF '[xnu-c7] tc qdisc add dev fc0 handle ffff: ingress' '$S/calls' && test \$(grep -nxF '[xnu-c7] tc filter add dev fc0 parent ffff: protocol all prio 1 matchall action police rate 30000kbit burst 375000 conform-exceed drop/ok' '$S/calls' | cut -d: -f1) -lt $(L 'link set dev fc0 up')"
check "fc0 made root-owned by default" grep -qxF 'ip -n xnu-c7 tuntap add dev fc0 mode tap' "$S/calls"
check "the host table loads only after the hostext file is written" test -e "$S/hostext-at-load"
check "the namespace rules (inet and arp) are one load" test "$(grep -c '^\[xnu-c7\] nft -f -' "$S/calls")" = 1
check "order: tc on both ends before any link up" test "$(grep -n 'tc qdisc add' "$S/calls" | tail -1 | cut -d: -f1)" -lt "$first_up"
nl=$(ls "$S"/load.[0-9]* | grep -v ctx | while read -r f; do [[ "$(cat "$f.ctx")" == xnu-c7 ]] && echo "$f"; done)
check "the namespace's host addresses leave out our own xnuc* ends" bash -c "! grep -q '198.18.0.21' '$nl'"
check "namespace table: forward and input policy drop" bash -c "grep -A1 'chain forward' '$nl' | grep -q 'policy drop' && grep -A1 'chain input' '$nl' | grep -q 'policy drop'"
check "namespace table: every destination of section 5/8 dropped" bash -c "for d in 169.254.0.0/16 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 198.18.0.0/15; do grep -q \"ip daddr {.*\$d\" '$nl' || exit 1; done"
check "namespace table: host addresses at that moment dropped" grep -qE 'ip daddr \{ 10\.128\.0\.9, 127\.0\.0\.1 \} counter drop' "$nl"
check "namespace table: fc0 source 172.16.0.2 only, connection limit 2048" bash -c "grep -q 'iifname \"fc0\" ip saddr != 172.16.0.2 counter drop' '$nl' && grep -q 'ct count over 2048 counter drop' '$nl'"
check "tc: 100 Mbit/s to the child, 20 from it" bash -c "grep -qxF 'tc qdisc add dev xnuc7 root tbf rate 100mbit burst 125000 latency 50ms' '$S/calls' && grep -qxF '[xnu-c7] tc qdisc add dev out0 root tbf rate 20mbit burst 25000 latency 50ms' '$S/calls'"
# every rule of both tables as loaded, one check each (removing a rule or a range fails a check): fc-net.test.rules
chain_body() { # <file> <table header> <chain>: the trimmed lines of that chain
  awk -v t="$2 {" -v c="chain $3 {" '
    { l = $0; sub(/^[ \t]+/, "", l); sub(/[ \t]+$/, "", l) }
    l == t { intab = 1; next }
    intab && l == c { inch = 1; next }
    inch && l == "}" { inch = 0; next }
    /^}/ { intab = 0 }
    inch { print l }' "$1"; }
has_line() { chain_body "$1" "$2" "$3" | grep -qxF -- "$4"; }   # <file> <table> <chain> <line>
ranges_of() { # <file> <table> <chain> <comment>: the elements of the "ip daddr { ... }" set of the rule with that comment
  chain_body "$1" "$2" "$3" | grep -F "comment \"$4\"" | sed -n 's/.*ip daddr { \([^}]*\) }.*/\1/p' | tr ',' '\n' | sed 's/^ *//; s/ *$//'; }
has_range() { ranges_of "$1" "$2" "$3" "$4" | grep -qxF -- "$5"; }
HDROP="table inet xnu_fcnet|forward|child: private, metadata, multicast"; NDROP="table inet xnu_child|forward|private, metadata, multicast"
RANGES=(0.0.0.0/8 10.0.0.0/8 35.199.192.0/19 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 192.168.0.0/16
        198.18.0.0/15 199.36.153.4/30 199.36.153.8/30 224.0.0.0/3)
for r in "${RANGES[@]}"; do
  IFS='|' read -r t c m <<<"$HDROP"; check "host table drops $r" has_range "$S/hosttable" "$t" "$c" "$m" "$r"
  IFS='|' read -r t c m <<<"$NDROP"; check "namespace table drops $r" has_range "$nl" "$t" "$c" "$m" "$r"
done
IFS='|' read -r t c m <<<"$HDROP"; hr=$(ranges_of "$S/hosttable" "$t" "$c" "$m" | sort)
IFS='|' read -r t c m <<<"$NDROP"; nr=$(ranges_of "$nl" "$t" "$c" "$m" | sort)
check "the two drop lists are the same, ${#RANGES[@]} ranges" test "$hr" = "$nr" -a "$(wc -l <<<"$hr")" = "${#RANGES[@]}"
while IFS='|' read -r which t c line; do
  [[ -z "$which" || "$which" == \#* ]] && continue
  f="$S/hosttable"; [[ "$which" == ns ]] && f="$nl"
  check "$which $c: $line" has_line "$f" "$t" "$c" "$line"
done <"$HERE/fc-net.test.rules"
reset; sa env TO_MBIT=50 FROM_MBIT=5 bash "$UP" 3
check "tc: TO_MBIT / FROM_MBIT override" bash -c "grep -q 'dev xnuc3 root tbf rate 50mbit' '$S/calls' && grep -q 'dev out0 root tbf rate 5mbit' '$S/calls'"
check "no metadata lookup on unmanaged hosts" bash -c "! grep -q '^curl' '$S/calls'"
reset; echo Google >"$S/dmi"; sa env FCNET_DMI="$S/dmi" bash "$UP" 0
check "managed host, metadata server silent: exit 1, nothing made" bash -c "test $RC = 1 && test ! -e '$S/hosttable' && test ! -e '$S/netns/xnu-c0'"
reset; sa env HOST_EXTRA_ADDRS="203.0.113.99 198.51.100.7" bash "$UP" 0
check "HOST_EXTRA_ADDRS in the host table and the namespace drop" bash -c "grep -q 'elements = { 198.51.100.7, 203.0.113.99 }' '$S/hosttable' && grep -l 'snat ip' '$S'/load.[0-9]* | xargs grep -q '203.0.113.99'"

# the generated rulesets parse (nft -c; not root: the parser runs, the kernel check needs root and runs in (b))
for f in "$S"/load.[0-9]*; do [[ "$f" == *.ctx ]] && continue
  o=$(nft -c -f "$f" 2>&1); r=$?
  if [[ $r == 0 ]] || { [[ "$(id -u)" != 0 ]] && ! grep -qi 'syntax error' <<<"$o" && grep -q 'cache initialization failed: Operation not permitted' <<<"$o"; }; then
    ok "nft parses $(head -1 "$f" | cut -c1-30) ($(cat "$f.ctx"))"; else bad "nft -c $(cat "$f.ctx"): $o"; fi
done

# conntrack tool missing: up refuses before any change (PATH without the stand-in and without /usr/sbin)
NOCT="$T/bin-noct"; mkdir -p "$NOCT"; for f in "$BIN"/*; do [[ "$(basename "$f")" == conntrack ]] || ln -s "$f" "$NOCT/"; done
reset; OUT=$(env PATH="$NOCT:/usr/bin:/bin" S="$S" FCNET_RUN="$S/run" FCNET_DMI=/nonexistent bash "$UP" 0 2>&1); RC=$?
check "conntrack tool missing: up exit 2, no change" bash -c "test $RC = 2 && [[ '$OUT' == *conntrack* ]] && test -z \"\$(mutations)\""
# TAP_UID / TAP_GID
reset; sa env TAP_UID=1000 TAP_GID=1001 bash "$UP" 0
check "TAP_UID / TAP_GID: fc0 owned by 1000:1001" grep -qxF 'ip -n xnu-c0 tuntap add dev fc0 mode tap user 1000 group 1001' "$S/calls"
reset; sa env TAP_UID=0 bash "$UP" 0; check "TAP_UID=0 accepted" grep -qxF 'ip -n xnu-c0 tuntap add dev fc0 mode tap user 0' "$S/calls"
# nf_conntrack_helper: set to 0 where the sysctl exists
reset; touch "$S/has-helper"; sa bash "$UP" 0; check "nf_conntrack_helper set to 0 where it exists" grep -qxF 'sysctl -qw net.netfilter.nf_conntrack_helper=0' "$S/calls"
# hostext: metadata answer checked; HOST_EXTRA_ADDRS added to an existing table
reset; echo Google >"$S/dmi"; printf '0/external-ip 34.1.2.3\n0/ip 10.128.0.9\n' >"$S/meta"; sa env FCNET_DMI="$S/dmi" bash "$UP" 0
check "managed host: external IP 34.1.2.3 in set hostext and in the hostext file" bash -c "test $RC = 0 && grep -q 'elements = { 34.1.2.3 }' '$S/hosttable' && grep -qx 34.1.2.3 '$S/run/hostext'"
reset; echo Google >"$S/dmi"; printf '0/external-ip 34.1.2.300\n' >"$S/meta"; sa env FCNET_DMI="$S/dmi" bash "$UP" 0
check "metadata external IP with an octet over 255: exit 1, nothing made" bash -c "test $RC = 1 && test ! -e '$S/hosttable' && test ! -e '$S/netns/xnu-c0'"
rm -f "$S/meta"
reset; sa env HOST_EXTRA_ADDRS=203.0.113.99 bash "$UP" 0; sa env HOST_EXTRA_ADDRS="198.51.100.9 203.0.113.99" bash "$UP" 1
check "table exists: HOST_EXTRA_ADDRS added to set hostext and to the file" bash -c "test $RC = 0 && grep -qxF '{ 198.51.100.9, 203.0.113.99 }' '$S/hostext-added' && test \"\$(cat '$S/run/hostext' | tr '\n' ' ')\" = '198.51.100.9 203.0.113.99 '"
check "child 1's namespace drops the added address" bash -c "grep -l 'snat ip to 198.18.0.6' '$S'/load.[0-9]* | xargs grep -q 'ip daddr {.*198.51.100.9.*} counter drop comment \"host addresses\"'"
# MAX_CHILDREN: the next up is refused when set kids holds that many
reset; for n in 0 1 2; do sa env MAX_CHILDREN=3 bash "$UP" $n; done; : >"$S/calls"; sa env MAX_CHILDREN=3 bash "$UP" 3
check "MAX_CHILDREN=3 with 3 children: up 3 exit 2, no change" bash -c "test $RC = 2 && [[ '$OUT' == *MAX_CHILDREN* ]] && test -z \"\$(mutations)\""
sa env MAX_CHILDREN=4 bash "$UP" 3; check "MAX_CHILDREN=4: up 3 made" test "$RC" = 0
check "fc-net-common.sh sets LC_ALL=C for the error texts" grep -qx 'export LC_ALL=C .*' "$FORK/fc-net-common.sh"

# exists, no uplink, wrong uplink
reset; sa bash "$UP" 4; : >"$S/calls"; sa bash "$UP" 4
check "up of an existing child: exit 3, no change" bash -c "test $RC = 3 && test -z \"\$(grep -vE '^(ip (netns list|-o link show)|id|nft (list|get))' '$S/calls')\""
reset; touch "$S/netns/xnu-c4"; : >"$S/calls"; sa bash "$UP" 4
check "up where only the namespace exists: exit 3" test "$RC" = 3
reset; touch "$S/links/xnuc4"; sa bash "$UP" 4
check "up where only the host link exists: exit 3" test "$RC" = 3
reset; touch "$S/no-route"; sa bash "$UP" 4
check "no uplink: exit 4, no change" bash -c "test $RC = 4 && test -z \"\$(grep -vE '^(ip (netns list|-o link show|route show)|id|nft (list|get))' '$S/calls')\""
reset; sa env UPLINK=eth9 bash "$UP" 4; check "UPLINK that does not exist: exit 4" test "$RC" = 4
reset; touch "$S/links/eth1"; sa bash "$UP" 4; : >"$S/calls"; sa env UPLINK=eth1 bash "$UP" 5
check "host table made for another uplink: exit 4, child 5 not made" bash -c "test $RC = 4 && test ! -e '$S/netns/xnu-c5'"

# undo on a failure injected at each mutating step
reset; sa bash "$UP" 9; mutations >"$T/steps"
nsteps=$(wc -l <"$T/steps")
check "a fresh up makes $nsteps changes (at least 20)" test "$nsteps" -ge 20
while IFS= read -r step; do
  reset; sa env FAIL_ON="$step" bash "$UP" 9
  if [[ $RC != 0 ]] && state_clean_of 9; then
    ok "failure at '$step': rc $RC, child 9 removed"
  else bad "failure at '$step': rc $RC, left: $(ls "$S/netns" "$S/links" "$S/elems" | tr '\n' ' ') $OUT"; fi
done <"$T/steps"
reset; sa env FAIL_ON="ip link set dev xnuc9 up" bash "$UP" 9
check "undo deletes the conntrack entries of 198.18.0.38 after the namespace" bash -c "test $RC != 0 && n=\$(grep -n 'netns del xnu-c9' '$S/calls' | cut -d: -f1) && s=\$(grep -nxF 'conntrack -D -s 198.18.0.38' '$S/calls' | cut -d: -f1) && test \$n -lt \$s && grep -qxF 'conntrack -D -d 198.18.0.38' '$S/calls'"
# a failure injected in the host part leaves the host table either absent or whole, never a child
reset; sa env FAIL_ON="nft -f -" bash "$UP" 9
check "host table load fails: exit 1, nothing made" bash -c "test $RC = 1 && test ! -e '$S/hosttable' && test ! -e '$S/netns/xnu-c9'"

# existence checks fail closed: an nft error that is not "not found" stops the run, changes nothing
reset; sa bash "$UP" 6; touch "$S/get-broken"; rm -f "$S"/elems/*; : >"$S/calls"; sa bash "$DOWN" 6
check "down: unclear host-rule state (nft busy): exit 1, nothing removed" bash -c "test $RC = 1 && test -e '$S/netns/xnu-c6' && test -z \"\$(mutations)\""
rm -f "$S/get-broken"
reset; touch "$S/nslist-noise"; sa bash "$UP" 6
check "namespace list with errors 5 times: exit 1, nothing made" bash -c "test $RC = 1 && test ! -e '$S/netns/xnu-c6' && test -z \"\$(mutations)\""
reset; touch "$S/dump-intr"; sa bash "$UP" 6
check "address dump flagged interrupted 5 times: exit 1, child removed" bash -c "test $RC = 1 && [[ '$OUT' == *'interrupted 5 times'* ]] && test ! -e '$S/netns/xnu-c6' && test ! -e '$S/links/xnuc6'"

# down
reset; sa bash "$UP" 0; sa bash "$UP" 1; sa bash "$DOWN" 0
check "down 0: removed, exit 0" bash -c "test $RC = 0 && [[ '$OUT' == *'c0 removed'* ]]"
check "down 0 left nothing of child 0" state_clean_of 0
check "down 0: conntrack entries from and to 198.18.0.2 deleted after the host rule, link and namespace" bash -c "n=\$(grep -n 'netns del xnu-c0' '$S/calls' | cut -d: -f1); s=\$(grep -nxF 'conntrack -D -s 198.18.0.2' '$S/calls' | cut -d: -f1); d=\$(grep -nxF 'conntrack -D -d 198.18.0.2' '$S/calls' | cut -d: -f1); test -n \"\$s\" -a -n \"\$d\" && test \$n -lt \$s -a \$n -lt \$d"
check "down 0 left child 1 whole" bash -c "test -e '$S/netns/xnu-c1' && test -e '$S/links/xnuc1' && ls '$S/elems' | grep -q xnuc1_ && test -e '$S/hosttable'"
: >"$S/calls"; sa bash "$DOWN" 0
check "down 0 again: exit 0, nothing to remove, no change" bash -c "test $RC = 0 && [[ '$OUT' == *'nothing to remove'* ]] && test -z \"\$(mutations)\""
: >"$S/calls"; sa bash "$DOWN" 1
check "down 1: host rule, then link, then namespace" bash -c "a=\$(grep -n 'delete element' '$S/calls' | cut -d: -f1); b=\$(grep -n 'link del dev xnuc1' '$S/calls' | cut -d: -f1); c=\$(grep -n 'netns del xnu-c1' '$S/calls' | cut -d: -f1); test \$a -lt \$b -a \$b -lt \$c"
reset; sa bash "$UP" 2; echo 4242 >"$S/netns/xnu-c2.pids"; : >"$S/calls"; sa bash "$DOWN" 2
check "down with a process in the namespace: exit 5, nothing removed" bash -c "test $RC = 5 && test -e '$S/netns/xnu-c2' && test -z \"\$(mutations | grep -v '^ps ')\""
sa env KILL=1 bash "$DOWN" 2
check "KILL=1: process killed, child removed" bash -c "test $RC = 0 && grep -qx 'kill -KILL 4242' '$S/calls' && test ! -e '$S/netns/xnu-c2'"
reset; sa bash "$UP" 0; sa bash "$UP" 5; sa bash "$UP" 1023; touch "$S/netns/other-ns" "$S/links/docker0"
sa bash "$DOWN" --all
check "down --all: every child and the host table, nothing else" bash -c "test $RC = 0 && test ! -e '$S/hosttable' && test -z \"\$(ls '$S/elems')\" && test \"\$(ls '$S/netns')\" = other-ns && test \"\$(ls '$S/links' | sort | tr '\n' ' ')\" = 'docker0 ens4 '"
sa bash "$DOWN" --all; check "down --all twice: exit 0" test "$RC" = 0
# --all re-checks under the host lock: anything of a child left (a link, a namespace, an element) keeps the table
reset; sa bash "$UP" 0; touch "$S/links/xnuc0x"; sa bash "$DOWN" --all
check "down --all with a stray xnuc* link: exit 1, host table kept" bash -c "test $RC = 1 && test -e '$S/hosttable' && [[ '$OUT' == *xnuc0x* ]]"
reset; sa bash "$UP" 0; echo '{ "xnuc8" . 198.18.0.34 }' >"$S/elems/stray"; sa bash "$DOWN" --all
check "down --all with an element of set kids left: exit 1, host table kept" bash -c "test $RC = 1 && test -e '$S/hosttable' && [[ '$OUT' == *'element(s) of set kids'* ]]"
reset; sa bash "$UP" 0; : >"$S/calls"; sa bash "$DOWN" --all
check "down --all: children and kids read again after the walk, just before the delete" bash -c "a=\$(grep -nxF 'nft list set inet xnu_fcnet kids' '$S/calls' | tail -1 | cut -d: -f1); b=\$(grep -nxF 'nft delete table inet xnu_fcnet' '$S/calls' | cut -d: -f1); w=\$(grep -nxF 'ip netns del xnu-c0' '$S/calls' | cut -d: -f1); test \$w -lt \$a -a \$a -lt \$b"
# a conntrack failure other than "0 deleted" is reported (exit 1)
reset; sa bash "$UP" 0; printf '#!/usr/bin/env bash\n. "$(dirname "$0")/_rec"\necho "conntrack: Operation failed: Device or resource busy" >&2; exit 1\n' >"$T/ctfail"; chmod +x "$T/ctfail"
cp "$BIN/conntrack" "$T/ct.ok"; cp "$T/ctfail" "$BIN/conntrack"; sa bash "$DOWN" 0; cp "$T/ct.ok" "$BIN/conntrack"
check "down: conntrack delete failed: exit 1, said so, child otherwise removed" bash -c "test $RC = 1 && [[ '$OUT' == *conntrack-entries* ]] && test ! -e '$S/netns/xnu-c0'"

echo "(a) stand-ins: $pass passed, $fail failed"
pa=$pass; fa=$fail

# =====================================================================================================================
# (b) the real scripts in throw-away namespaces
# =====================================================================================================================
# own PID namespace too: every process the test starts there (servers, bridges) dies with it
if [[ "$(id -u)" == 0 ]]; then SANDBOX=(unshare -nmpf --mount-proc --propagation private); else SANDBOX=(unshare -Urnmpf --mount-proc --propagation private); fi
probe=$("${SANDBOX[@]}" sh -c 'ip link add fcnetprobe type dummy && nft add table inet fcnetprobe && mount -t tmpfs none /run && echo ok' 2>&1 | tail -1)
if [[ "$probe" != ok ]]; then
  echo "SKIP (b): '${SANDBOX[*]}' cannot make links, nft tables and mounts here: $probe"
  [[ "${FCNET_REQUIRE_B:-0}" == 1 ]] && bad "(b) required but the sandbox does not work"
else
cat >"$T/inner.sh" <<'INNER'
#!/usr/bin/env bash
# runs as root of a fresh network + mount namespace (the "host"); everything here dies with it
set -uo pipefail
HERE="$1"; T="$2"; FORK="$3"; UP="$FORK/fc-net-up.sh"; DOWN="$FORK/fc-net-down.sh"; BR="$HERE/fc-net-tapbridge.py"
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "ok   (b) $*"; }
bad() { fail=$((fail+1)); echo "FAIL (b) $*"; }
mount -t tmpfs none /run && mkdir -p /run/netns /run/xnu-fcnet || { echo "FAIL (b) tmpfs on /run"; exit 1; }
export FCNET_DMI=/nonexistent HOST_EXTRA_ADDRS=203.0.113.99 MAX_CHILDREN=4
ip link set lo up
# the uplink: veth upl <-> w0 in namespace wan
ip netns add wan
ip link add upl type veth peer name w0 netns wan
ip addr add 192.0.2.2/24 dev upl; ip link set upl up
ip -n wan link set lo up; ip -n wan addr add 192.0.2.1/24 dev w0; ip -n wan link set w0 up
for a in 203.0.113.1 169.254.169.254 10.128.0.2 203.0.113.99; do ip -n wan addr add $a/32 dev lo; done
ip route add default via 192.0.2.1 dev upl
ip -n wan route add 198.18.0.0/16 via 192.0.2.2   # so "wan -> child" is decided by the rules, not by a missing route
cat >"$T/acc.py" <<'PY'
import socket, sys
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind((sys.argv[1], int(sys.argv[2]))); s.listen(64)
while True:
    c, _ = s.accept(); c.close()
PY
cat >"$T/probe.py" <<'PY'
import socket, sys
src = sys.argv[3] if len(sys.argv) > 3 else None
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=2, source_address=(src, 0) if src else None).close(); print("OPEN")
except OSError as e: print("BLOCKED", e)
PY
PIDS=()
bg() { "$@" >/dev/null 2>&1 & PIDS+=($!); }
bg ip netns exec wan python3 -I "$T/acc.py" 0.0.0.0 8080          # every wan address, port 8080
bg python3 -I "$T/acc.py" 0.0.0.0 8081                             # the "host" itself
vm() { # vm <N>: the microVM stand-in for child N (namespace vm<N>, tap g0 172.16.0.2/30 bridged to fc0)
  ip netns add vm$1
  ip netns exec xnu-c$1 python3 -I "$BR" fc0 /run/netns/vm$1 g0 >"$T/br$1.log" 2>&1 & PIDS+=($!)
  for _ in $(seq 50); do ip -n vm$1 link show g0 >/dev/null 2>&1 && break; sleep 0.1; done
  ip -n vm$1 link set lo up; ip -n vm$1 addr add 172.16.0.2/30 dev g0; ip -n vm$1 link set g0 up
  ip -n vm$1 route add default via 172.16.0.1
  ip netns exec vm$1 python3 -I "$T/acc.py" 172.16.0.2 8082 >/dev/null 2>&1 & PIDS+=($!)
}
p() { ip netns exec "vm$1" python3 -I "$T/probe.py" "${@:2}"; }   # p <N> <addr> <port> [src]
expect() { # expect OPEN|BLOCKED <label> <cmd...>
  local want="$1" l="$2"; shift 2; local got; got=$("$@" 2>&1 | head -1)
  if [[ "$got" == "$want"* ]]; then ok "$l: $want"; else bad "$l: want $want, got '$got'"; fi
}
out=$(bash "$UP" 0) && [[ "$out" == "xnu-c0 198.18.0.2 ip netns exec xnu-c0" ]] && ok "up 0: $out" || bad "up 0: $out"
out=$(bash "$UP" 1) && ok "up 1: $out" || bad "up 1: $out"
m0=$(ip -n xnu-c0 -o link show fc0 | grep -o 'link/ether [0-9a-f:]*'); m1=$(ip -n xnu-c1 -o link show fc0 | grep -o 'link/ether [0-9a-f:]*')
[[ "$m0" == "link/ether 02:00:ac:10:00:01" && "$m1" == "$m0" ]] && ok "fc0 MAC fixed and equal in both children ($m0)" || bad "fc0 MACs: '$m0' '$m1'"
vm 0; vm 1; sleep 0.5
expect OPEN    "child 0 -> public stand-in 203.0.113.1:8080" p 0 203.0.113.1 8080
expect OPEN    "child 1 -> public stand-in 203.0.113.1:8080" p 1 203.0.113.1 8080
expect BLOCKED "child 0 -> metadata stand-in 169.254.169.254:8080" p 0 169.254.169.254 8080
expect BLOCKED "child 0 -> private 10.128.0.2:8080" p 0 10.128.0.2 8080
expect BLOCKED "child 0 -> host external 203.0.113.99:8080" p 0 203.0.113.99 8080
expect BLOCKED "child 0 -> host uplink address 192.0.2.2:8081" p 0 192.0.2.2 8081
expect BLOCKED "child 0 -> host end 198.18.0.1:8081" p 0 198.18.0.1 8081
expect BLOCKED "child 0 -> tap end 172.16.0.1:8081" p 0 172.16.0.1 8081
expect BLOCKED "child 0 -> child 1 outer 198.18.0.6:8082" p 0 198.18.0.6 8082
expect BLOCKED "child 0 -> child 1 host end 198.18.0.5:8081" p 0 198.18.0.5 8081
expect BLOCKED "child 1 -> child 0 outer 198.18.0.2:8082" p 1 198.18.0.2 8082
expect BLOCKED "host -> child 0 outer 198.18.0.2:8082" python3 -I "$T/probe.py" 198.18.0.2 8082
expect BLOCKED "wan -> child 0 outer 198.18.0.2:8082" ip netns exec wan python3 -I "$T/probe.py" 198.18.0.2 8082
# second sources: not 172.16.0.3 (the /30's broadcast address: the stand-in's kernel then sent from .2, seen in conntrack)
for src in 172.16.0.6 198.51.100.200; do
  ip -n vm0 addr add $src/32 dev g0
  c0=$(ip netns exec xnu-c0 nft list chain inet xnu_child prerouting | grep -o 'packets [0-9]*' | tail -1)
  expect BLOCKED "child 0 -> 203.0.113.1:8080 from a second source $src" p 0 203.0.113.1 8080 $src
  c1=$(ip netns exec xnu-c0 nft list chain inet xnu_child prerouting | grep -o 'packets [0-9]*' | tail -1)
  [[ "$c1" != "$c0" ]] && ok "source $src dropped by the fc0 source rule ($c0 -> $c1)" || bad "fc0 source rule counter unchanged for $src ($c0)"
  ip -n vm0 addr del $src/32 dev g0
done
# ---- host layer alone: child 1's namespace rules opened (prerouting emptied, forward accept-all; its SNAT stays) ----
drops() { if [[ "$1" == host ]]; then nft list table inet xnu_fcnet; else ip netns exec "$1" nft list table inet xnu_child; fi \
  | grep -E ' drop( |$)' | grep -o 'packets [0-9]*' | awk '{s += $2} END {print s + 0}'; }
alone() { # alone <host|xnu-cN> <label> <cmd...>: BLOCKED, and a drop counter of that layer moved
  local b a; b=$(drops "$1"); expect BLOCKED "$2" "${@:3}"; a=$(drops "$1")
  (( a > b )) && ok "$2: dropped by that layer alone ($b -> $a)" || bad "$2: no drop counter of that layer moved ($b -> $a)"
}
ip netns exec xnu-c1 nft -f - <<'E'
flush chain inet xnu_child prerouting
flush chain inet xnu_child forward
add rule inet xnu_child forward counter accept
E
expect OPEN "host layer alone: child 1 -> public stand-in" p 1 203.0.113.1 8080
alone host "host layer alone: child 1 -> metadata stand-in" p 1 169.254.169.254 8080
alone host "host layer alone: child 1 -> private 10.128.0.2" p 1 10.128.0.2 8080
alone host "host layer alone: child 1 -> host external 203.0.113.99" p 1 203.0.113.99 8080
alone host "host layer alone: child 1 -> host uplink address 192.0.2.2:8081" p 1 192.0.2.2 8081
alone host "host layer alone: child 1 -> own host end 198.18.0.5:8081" p 1 198.18.0.5 8081
alone host "host layer alone: child 1 -> child 0 outer 198.18.0.2:8082" p 1 198.18.0.2 8082
alone host "host layer alone: child 1 -> child 0 host end 198.18.0.1:8081" p 1 198.18.0.1 8081
ip -n vm1 addr add 172.16.0.6/32 dev g0
expect BLOCKED "host layer alone: child 1 -> public from a second source 172.16.0.6 (rp_filter / kids)" p 1 203.0.113.1 8080 172.16.0.6
ip -n vm1 addr del 172.16.0.6/32 dev g0
expect OPEN    "host still reaches the metadata stand-in" python3 -I "$T/probe.py" 169.254.169.254 8080
ip -o link show | grep -q ' xnuc0' && ip netns list | grep -q xnu-c0 && ok "child 0 present before down" || bad "child 0 not present"
ip netns exec xnu-c0 sleep 600 & PIDS+=($!); sleep 0.3
out=$(bash "$DOWN" 0 2>&1); rc=$?
[[ $rc == 5 ]] && ok "down 0 with a process in the namespace: exit 5" || bad "down 0 with a process: rc $rc $out"
out=$(KILL=1 bash "$DOWN" 0 2>&1) && ok "KILL=1 down 0: $out" || bad "KILL=1 down 0: $out"
left=$( { ip netns list | grep -w xnu-c0; ip -o link show | grep -w xnuc0; nft list set inet xnu_fcnet kids | grep -w xnuc0; } 2>&1)
[[ -z "$left" ]] && ok "nothing of child 0 left" || bad "left of child 0: $left"
expect OPEN    "child 1 still reaches 203.0.113.1 after child 0 is gone" p 1 203.0.113.1 8080
out=$(bash "$DOWN" 0 2>&1) && [[ "$out" == *"nothing to remove"* ]] && ok "down 0 again: nothing to remove" || bad "down 0 again: $out"
# ---- namespace layer alone: child 2 with the host table's input, output and forward chains emptied (masquerade stays) ----
out=$(bash "$UP" 2) && ok "up 2: $out" || bad "up 2: $out"
vm 2; sleep 0.5
nft -f - <<'E'
flush chain inet xnu_fcnet input
flush chain inet xnu_fcnet output
flush chain inet xnu_fcnet forward
E
expect OPEN "namespace layer alone: child 2 -> public stand-in" p 2 203.0.113.1 8080
alone xnu-c2 "namespace layer alone: child 2 -> metadata stand-in" p 2 169.254.169.254 8080
alone xnu-c2 "namespace layer alone: child 2 -> private 10.128.0.2" p 2 10.128.0.2 8080
alone xnu-c2 "namespace layer alone: child 2 -> host external 203.0.113.99" p 2 203.0.113.99 8080
alone xnu-c2 "namespace layer alone: child 2 -> host uplink address 192.0.2.2:8081" p 2 192.0.2.2 8081
alone xnu-c2 "namespace layer alone: child 2 -> own host end 198.18.0.9:8081" p 2 198.18.0.9 8081
alone xnu-c2 "namespace layer alone: child 2 -> tap end 172.16.0.1:8081" p 2 172.16.0.1 8081
alone xnu-c2 "namespace layer alone: child 2 -> child 1 outer 198.18.0.6:8082" p 2 198.18.0.6 8082
ip -n vm2 addr add 172.16.0.6/32 dev g0
alone xnu-c2 "namespace layer alone: child 2 -> public from a second source 172.16.0.6" p 2 203.0.113.1 8080 172.16.0.6
ip -n vm2 addr del 172.16.0.6/32 dev g0
alone xnu-c2 "namespace layer alone: host -> child 2 outer 198.18.0.10:8082" python3 -I "$T/probe.py" 198.18.0.10 8082
alone xnu-c2 "namespace layer alone: wan -> child 2 outer 198.18.0.10:8082" ip netns exec wan python3 -I "$T/probe.py" 198.18.0.10 8082
echo "--- rule counters at the end (child 1 namespace, host) ---"
ip netns exec xnu-c1 nft list table inet xnu_child; nft list table inet xnu_fcnet
out=$(KILL=1 bash "$DOWN" --all 2>&1) && ok "down --all" || bad "down --all: $out"
left=$( { ip netns list | grep xnu-c; ip -o link show | grep ' xnuc'; nft list tables | grep xnu_fcnet; } 2>&1)
[[ -z "$left" ]] && ok "nothing of ours left after --all" || bad "left after --all: $left"
kill "${PIDS[@]}" 2>/dev/null; ip netns del vm0; ip netns del vm1; ip netns del vm2; ip netns del wan
echo "(b) $pass passed, $fail failed"
exit $(( fail > 0 ))
INNER
  "${SANDBOX[@]}" bash "$T/inner.sh" "$HERE" "$T" "$FORK" 2>&1 | tee "$T/b.out"
  pb=$(sed -n 's/^(b) \([0-9]*\) passed, \([0-9]*\) failed$/\1 \2/p' "$T/b.out")
  if [[ -z "$pb" ]]; then bad "(b) did not finish"; else pass=$((pass + ${pb% *})); fail=$((fail + ${pb#* })); fi
fi

echo "TOTAL: $pass passed, $fail failed"
(( fail == 0 ))
