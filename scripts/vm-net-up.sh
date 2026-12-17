#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Modified by gshost1 for the xnulinux simulator fork on 2026-12-16.
# In the VM, after fki.ko is loaded: the host side of a hosted macOS's en0. fki.ko's netdev xnuN carries one hosted
# system's en0 frames; Linux routes and NATs 192.168.<octet>.0/24 out of its own uplink, and dnsmasq (when installed)
# answers DHCP and DNS on that link. The hosted system: en0 192.168.<octet>.2/24, router and DNS 192.168.<octet>.1.
#
# Usage: vm-net-up.sh [xnuN [octet]]   (xnu0 and 77; hosted system N of several on one host: xnuN and 77+N)
# GUEST_NAME is the hosted system's DNS name; without it, one is made from the host's tag and the link's number.
#
# A guest can reach, on the host, only its own gateway 192.168.<octet>.1: DHCP, DNS, ping, the TCP ports of
# XNU_NET_HOST_PORTS (default "2049 6379"; empty means no ports; there INPUT and its XNU-CACHE chain decide), and
# replies to connections the host opened (ssh into the guest). Through the host it can reach, by the default route's
# interface only and NATed, public addresses, plus the networks of XNU_NET_ALLOW (a space-separated list of IPv4
# networks, default empty; each is used as its network address, so 10.1.2.3/8 is 10.0.0.0/8). One that overlaps
# 169.254.0.0/16, where the cloud metadata server is, is refused unless XNU_NET_ALLOW_UNSAFE is exactly 1.
# XNU_NET_LEASE is the DHCP lease time (default 12h; infinite, or digits and m, h or d). It is an upper limit: dnsmasq
# gives a client the time it asks for when that is shorter, and macOS asks for 90 days, so "infinite" is 90 days there
# (seen on a server, 2026-12-11); for a guest that is frozen and restored much later. The guest's DNS questions go to
# fixed public resolvers, never the host's own.
#
# A guest cannot reach another guest or link; any other host address or service (the host's ssh, another link's gateway,
# the uplink's address); a private, link-local or CGNAT destination (10/8, 172.16/12, 192.168/16, 169.254/16 including
# the cloud metadata server, 100.64/10); any interface but the uplink; or anything over IPv6, which is off on the link.
# A host with no default route forwards nothing. A link's packets from a source outside its /24 (a restored or forked
# guest still holding another link's address) are dropped in XNU-RAW in the raw table, before connection tracking, so
# they cannot change another guest's tracked connections (DHCP's 0.0.0.0 to port 67 is let through first), and in
# XNU-FWD, so that without the raw table they still never leave by the uplink unNATed.
#
# INPUT starts with a jump to XNU-IN, FORWARD with jumps to XNU-FWD and raw PREROUTING with one to XNU-RAW. The rules in
# XNU-IN, XNU-FWD and XNU-RAW are this script's. In INPUT, FORWARD and raw PREROUTING it writes only those jumps, at the
# top, and deletes only rule forms an older vm-net-up.sh wrote for this link (a rule of exactly that text is treated as
# its own). Every rule is written in the form iptables -S prints it, so a run can find each rule and keep its place. A
# run where all is in place changes nothing; one on an older host replaces the rules that are not this list, without
# taking the link's containment away in between.
set -u
IF=${1:-xnu0}; OCT=${2:-77}
case $IF in xnu[0-9]|xnu[0-9][0-9]) ;; *) echo "vm-net-up: the link is xnuN, not '$IF'" >&2; exit 2;; esac
case $OCT in ''|*[!0-9]*) echo "vm-net-up: '$OCT' is no octet" >&2; exit 2;; esac
[ "$OCT" -ge 1 ] && [ "$OCT" -le 254 ] || { echo "vm-net-up: octet $OCT is not 1..254" >&2; exit 2; }

XNU_NET_ALLOW=${XNU_NET_ALLOW:-}
if [[ $XNU_NET_ALLOW == *$'\n'* ]]; then
  echo "vm-net-up: XNU_NET_ALLOW has more than one line: give the networks on one line, separated by spaces" >&2; exit 2
fi
XNU_NET_HOST_PORTS=${XNU_NET_HOST_PORTS-2049 6379}
if [[ $XNU_NET_HOST_PORTS == *$'\n'* ]]; then
  echo "vm-net-up: XNU_NET_HOST_PORTS has more than one line: give the ports on one line, separated by spaces" >&2; exit 2
fi
XNU_NET_LEASE=${XNU_NET_LEASE-12h}
# digits written out (a UTF-8 locale's [0-9] takes other scripts' digits, which dnsmasq refuses after we have gone on)
# and at most 6 of them (dnsmasq's number overflows on more)
if [[ ! $XNU_NET_LEASE =~ ^(infinite|0{0,2}[123456789][0123456789]{0,5}[mhd])$ ]]; then
  echo "vm-net-up: XNU_NET_LEASE: '$XNU_NET_LEASE' is not a lease time (infinite, or at most 6 digits and m, h or d, not zero)" >&2; exit 2
fi
allow_in=(); [ -z "$XNU_NET_ALLOW" ] || read -ra allow_in <<< "$XNU_NET_ALLOW"
cidr_re='^((0|[1-9][0-9]?|1[0-9][0-9]|2[0-4][0-9]|25[0-5])\.){3}(0|[1-9][0-9]?|1[0-9][0-9]|2[0-4][0-9]|25[0-5])/(0|[1-9]|[12][0-9]|3[0-2])$'
allows=()
for netcidr in "${allow_in[@]}"; do
  if [[ ! $netcidr =~ $cidr_re ]]; then
    echo "vm-net-up: XNU_NET_ALLOW: '$netcidr' is not an IPv4 network (a.b.c.d/0-32)" >&2; exit 2
  fi
  ip=${netcidr%/*}; pfx=${netcidr#*/}; IFS=. read -r a b co d <<< "$ip"
  bits=$(( (a << 24) | (b << 16) | (co << 8) | d ))
  if [ "$pfx" = 0 ]; then mask=0; else mask=$(( (0xffffffff << (32 - pfx)) & 0xffffffff )); fi
  net=$(( bits & mask ))
  allows+=("$(( (net >> 24) & 255 )).$(( (net >> 16) & 255 )).$(( (net >> 8) & 255 )).$(( net & 255 ))/$pfx")
  m=$pfx; [ "$m" -le 16 ] || m=16
  if [ "$m" = 0 ]; then lm=0; else lm=$(( (0xffffffff << (32 - m)) & 0xffffffff )); fi
  if [ $((net & lm)) -eq $((0xA9FE0000 & lm)) ] && [ "${XNU_NET_ALLOW_UNSAFE:-}" != 1 ]; then
    if [ "$pfx" = 0 ]; then what="all of IPv4, including 169.254.0.0/16 (link-local, the cloud metadata server)"
    else what="169.254.0.0/16 (link-local, the cloud metadata server)"; fi
    echo "vm-net-up: XNU_NET_ALLOW: '$netcidr' reaches $what: refused unless XNU_NET_ALLOW_UNSAFE=1" >&2; exit 2
  fi
done
host_ports=(); [ -z "$XNU_NET_HOST_PORTS" ] || read -ra host_ports <<< "$XNU_NET_HOST_PORTS"
for p in "${host_ports[@]}"; do
  if [[ ! $p =~ ^[1-9][0-9]{0,4}$ ]] || [ "$p" -gt 65535 ]; then
    echo "vm-net-up: XNU_NET_HOST_PORTS: '$p' is not a port (1-65535)" >&2; exit 2
  fi
done

LC_ALL=C	# [A-Za-z0-9-] are ASCII ranges whatever the caller's locale
NAME=${GUEST_NAME:-}
if [ -z "$NAME" ]; then
  # xnu-runnerd's host_tag rule: the first hostname label, every character outside [A-Za-z0-9-] a -, at most 20.
  h=$(uname -n); h=${h%%.*}; h=${h//[!A-Za-z0-9-]/-}; NAME=xnu-${h:0:20}-g${IF#xnu}
fi
# dnsmasq reads a hosts-file field of digits (with s, m, h, d or w) as a lease time, ignore as "no DHCP" and infinite as
# a lease time, not as a name: a name begins with a letter and is neither word
case $NAME in ''|[!A-Za-z]*|*-|*[!A-Za-z0-9-]*|ignore|infinite) false;; esac && [ ${#NAME} -le 63 ] ||
  { echo "vm-net-up: GUEST_NAME '$NAME' is not a guest name (a DNS label beginning with a letter: letters, digits, -, at most 63, no - at the end; not ignore or infinite)" >&2; exit 2; }
NET=192.168.$OCT
ip link show "$IF" >/dev/null 2>&1 || { echo "vm-net-up: no $IF (fki.ko without the link)"; exit 0; }
# the default route's interface: the word after "dev", wherever it is ("default dev wg0 scope link" has no gateway before
# it, and a multipath route names its interfaces on the next-hop lines)
up=$(ip route show default | awk '{ for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit } }')
# The link's MTU is the way out's when that is smaller than en0's 1500 (e.g. 1460), and DHCP tells the hosted
# system (option 26): its TCP then sends segments that fit from the first one, where the MSS clamp below only fixes the
# connections it sees open, and UDP (DNS over large answers, QUIC) is not cut into fragments at the uplink.
mtu=1500
if [ -n "$up" ]; then
  m=$(ip -o link show dev "$up" | awk '{ for (i = 1; i < NF; i++) if ($i == "mtu") { print $(i + 1); exit } }')
  case $m in ''|*[!0-9]*) ;; *) [ "$m" -lt 576 ] || [ "$m" -ge "$mtu" ] || mtu=$m;; esac
fi

# Positions in the firewall are rewritten by number. The lock keeps two starts of hosted systems from interleaving those
# rewrites; it is given up before dnsmasq, whose process would otherwise inherit its file descriptor and hold it forever.
exec 9<"${BASH_SOURCE[0]}"
flock -w 60 9 || { echo "vm-net-up: another vm-net-up.sh has held its lock for 60 s" >&2; exit 1; }

sysctlw() {
  local key=$1 val=$2 out
  if out=$(sudo sysctl -q -w "$key=$val" 2>&1); then return 0; fi
  case $key:$out in
    net.ipv6.conf.*disable_ipv6:*cannot\ stat*|net.ipv6.conf.*disable_ipv6:*No\ such\ file\ or\ directory*) ;;
    net.ipv6.conf.*disable_ipv6:*)
      echo "vm-net-up: sysctl $key=$val: $out: IPv6 stays on the link, stopping" >&2; exit 1;;
    *) echo "vm-net-up: sysctl $key=$val: $out" >&2;;
  esac
}
sysctlw net.ipv6.conf."$IF".disable_ipv6 1
sysctlw net.ipv4.conf."$IF".arp_ignore 1
sysctlw net.ipv4.conf."$IF".arp_announce 2
sysctlw net.ipv4.conf."$IF".rp_filter 1

iptw() { sudo iptables -w 5 "$@"; }
ipt() {
  local out
  if out=$(iptw "$@" 2>&1); then return 0; fi
  printf 'vm-net-up: iptables' >&2; printf ' %s' "$@" >&2; printf ': %s\n' "$out" >&2
  return 1
}
rules() {	# rules TABLE CHAIN: the chain's rules as iptables -S prints them, without "-A CHAIN "; line number is rule number
  local out line
  if ! out=$(iptw -t "$1" -S "$2" 2>&1); then
    printf 'vm-net-up: iptables -t %s -S %s: %s\n' "$1" "$2" "$out" >&2; return 1
  fi
  while IFS= read -r line; do
    case $line in "-A $2 "*) printf '%s\n' "${line#"-A $2 "}";; esac
  done <<< "$out"
}
qrules() {	# qrules TABLE CHAIN: rules when the chain can be listed, nothing otherwise
  local out line
  out=$(iptw -t "$1" -S "$2" 2>/dev/null) || return 1
  while IFS= read -r line; do
    case $line in "-A $2 "*) printf '%s\n' "${line#"-A $2 "}";; esac
  done <<< "$out"
}
copies() {	# copies TABLE CHAIN RULE: the rule's rule numbers, low first
  local s
  s=$(rules "$1" "$2") || return 1
  printf '%s\n' "$s" | grep -nxF -e "$3" | cut -d: -f1
}
not_written() {
  echo "vm-net-up: iptables -t $1 -S $2 does not show '$3' as it was written: its place cannot be kept" >&2
}
delete_others() {	# delete_others TABLE CHAIN RULE KEEP: every copy of RULE but rule number KEEP, high numbers first
  local nums n
  nums=$(copies "$1" "$2" "$3") || return 1
  for n in $(printf '%s\n' $nums | sort -rn); do
    [ "$n" = "$4" ] || ipt -t "$1" -D "$2" "$n" || return 1
  done
}
top() {	# top TABLE CHAIN RULE...: the rules are rules 1, 2, ... of the chain in this order, once each
  local t=$1 c=$2 i=1 rule s line a
  shift 2
  for rule in "$@"; do
    s=$(rules "$t" "$c") || return 1
    line=$(printf '%s\n' "$s" | sed -n "${i}p")
    if [ "$line" != "$rule" ]; then
      read -ra a <<< "$rule"
      ipt -t "$t" -I "$c" "$i" "${a[@]}" || return 1
      s=$(rules "$t" "$c") || return 1
      line=$(printf '%s\n' "$s" | sed -n "${i}p")
      [ "$line" = "$rule" ] || { not_written "$t" "$c" "$rule"; return 1; }
    fi
    delete_others "$t" "$c" "$rule" "$i" || return 1
    i=$((i + 1))
  done
}
last() {	# last TABLE CHAIN RULE: RULE is the chain's last rule, once
  local t=$1 c=$2 rule=$3 s line count nums n a
  s=$(rules "$t" "$c") || return 1
  line=$(printf '%s\n' "$s" | sed -n '$p')
  if [ "$line" != "$rule" ]; then
    read -ra a <<< "$rule"
    ipt -t "$t" -A "$c" "${a[@]}" || return 1
    s=$(rules "$t" "$c") || return 1
    line=$(printf '%s\n' "$s" | sed -n '$p')
    [ "$line" = "$rule" ] || { not_written "$t" "$c" "$rule"; return 1; }
  fi
  count=$(printf '%s\n' "$s" | wc -l); count=${count//[[:space:]]/}
  nums=$(copies "$t" "$c" "$rule") || return 1
  for n in $(printf '%s\n' $nums | sort -rn); do
    [ "$n" = "$count" ] || ipt -t "$t" -D "$c" "$n" || return 1
  done
}
place() {	# place TABLE CHAIN AFTER RULE...: the rules once each, in this order, the first after rule number AFTER
  local t=$1 c=$2 prev=$3 rule nums keep n a
  shift 3
  for rule in "$@"; do
    nums=$(copies "$t" "$c" "$rule") || return 1
    keep=
    for n in $nums; do [ "$n" -gt "$prev" ] && { keep=$n; break; }; done
    if [ -z "$keep" ]; then
      read -ra a <<< "$rule"
      ipt -t "$t" -I "$c" $((prev + 1)) "${a[@]}" || return 1
      nums=$(copies "$t" "$c" "$rule") || return 1
      for n in $nums; do [ "$n" -gt "$prev" ] && { keep=$n; break; }; done
      [ -n "$keep" ] || { not_written "$t" "$c" "$rule"; return 1; }
    fi
    delete_others "$t" "$c" "$rule" "$keep" || return 1
    nums=$(copies "$t" "$c" "$rule") || return 1
    [ -n "$nums" ] || { not_written "$t" "$c" "$rule"; return 1; }
    prev=${nums%%[!0-9]*}
  done
}
prune() {	# prune TABLE CHAIN IF DESIRED...: delete this link's rules that are not in DESIRED
  local t=$1 c=$2 ifc=$3 s line d found parts i prev
  shift 3
  s=$(rules "$t" "$c") || return 1
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    read -ra parts <<< "$line"
    found=
    for i in "${!parts[@]}"; do
      case ${parts[$i]} in -i|-o) [ "${parts[$((i + 1))]:-}" = "$ifc" ] && found=1;; esac
    done
    [ -n "$found" ] || continue
    for d in "$@"; do [ "$line" = "$d" ] && continue 2; done
    ipt -t "$t" -D "$c" "${parts[@]}" || return 1
  done <<< "$s"
}
link_net_token() {
  local tok=$1 d
  [[ $tok =~ ^192\.168\.[0-9]{1,3}\.0/24$ ]] || return 1
  d=${tok#192.168.}; d=${d%%.0/24}
  [ "$((10#$d))" -le 255 ]
}
old_layout_rule() {	# a rule exactly as an older vm-net-up.sh wrote it for this link, never one merely containing one
  local table=$1 chain=$2 ifc=$3 line=$4 parts
  read -ra parts <<< "$line"
  if [ "$table" = raw ] && [ "$chain" = PREROUTING ]; then
    case ${#parts[@]} in
      7)
        [ "${parts[0]}" = '!' ] && [ "${parts[1]}" = -s ] && link_net_token "${parts[2]}" &&
          [ "${parts[3]}" = -i ] && [ "${parts[4]}" = "$ifc" ] && [ "${parts[5]}" = -j ] && [ "${parts[6]}" = DROP ];;
      14)
        [ "${parts[0]}" = -s ] && [ "${parts[1]}" = 0.0.0.0/32 ] && [ "${parts[2]}" = -i ] &&
          [ "${parts[3]}" = "$ifc" ] && [ "${parts[4]}" = -p ] && [ "${parts[5]}" = udp ] &&
          [ "${parts[6]}" = -m ] && [ "${parts[7]}" = udp ] && [ "${parts[8]}" = --sport ] &&
          [ "${parts[9]}" = 68 ] && [ "${parts[10]}" = --dport ] && [ "${parts[11]}" = 67 ] &&
          [ "${parts[12]}" = -j ] && [ "${parts[13]}" = ACCEPT ];;
      *) return 1;;
    esac
    return
  fi
  [ "$table" = filter ] && [ "$chain" = FORWARD ] || return 1
  case ${#parts[@]} in
    4)
      { [ "${parts[0]}" = -i ] && [ "${parts[1]}" = "$ifc" ] && [ "${parts[2]}" = -j ] &&
        { [ "${parts[3]}" = ACCEPT ] || [ "${parts[3]}" = DROP ]; }; };;
    6)
      if [ "${parts[0]}" = -i ] && [ "${parts[1]}" = 'xnu+' ] && [ "${parts[2]}" = -o ] &&
        [ "${parts[3]}" = 'xnu+' ] && [ "${parts[4]}" = -j ] && [ "${parts[5]}" = DROP ]; then return 0; fi
      if [ "${parts[0]}" = -i ] && [ "${parts[1]}" = "$ifc" ] && [ "${parts[2]}" = -o ] &&
        [ "${parts[4]}" = -j ] && [ "${parts[5]}" = ACCEPT ]; then
        case ${parts[3]} in ''|-*) return 1;; *) return 0;; esac
      fi
      if [ "${parts[0]}" = -d ] && [ "${parts[2]}" = -i ] && [ "${parts[3]}" = "$ifc" ] &&
        [ "${parts[4]}" = -j ] && [ "${parts[5]}" = DROP ]; then
        case ${parts[1]} in
          169.254.0.0/16|10.0.0.0/8|172.16.0.0/12|192.168.0.0/16|100.64.0.0/10) return 0;;
        esac
      fi
      return 1;;
    7)
      [ "${parts[0]}" = '!' ] && [ "${parts[1]}" = -s ] && link_net_token "${parts[2]}" &&
        [ "${parts[3]}" = -i ] && [ "${parts[4]}" = "$ifc" ] && [ "${parts[5]}" = -j ] && [ "${parts[6]}" = DROP ];;
    8)
      if [ "${parts[0]}" = -i ] && [ "${parts[1]}" = "$ifc" ] && [ "${parts[2]}" = -m ] &&
        [ "${parts[3]}" = state ] && [ "${parts[4]}" = --state ] && [ "${parts[5]}" = INVALID ] &&
        [ "${parts[6]}" = -j ] && [ "${parts[7]}" = DROP ]; then return 0; fi
      if [ "${parts[0]}" = -o ] && [ "${parts[1]}" = "$ifc" ] && [ "${parts[2]}" = -m ] &&
        [ "${parts[3]}" = state ] && [ "${parts[4]}" = --state ] && [ "${parts[5]}" = RELATED,ESTABLISHED ] &&
        [ "${parts[6]}" = -j ] && [ "${parts[7]}" = ACCEPT ]; then return 0; fi
      if [ "${parts[0]}" = -d ] && [[ ${parts[1]} =~ $cidr_re ]] && [ "${parts[2]}" = -i ] &&
        [ "${parts[3]}" = "$ifc" ] && [ "${parts[4]}" = -o ] && [ "${parts[6]}" = -j ] &&
        [ "${parts[7]}" = ACCEPT ]; then
        case ${parts[5]} in ''|-*) return 1;; *) return 0;; esac
      fi
      return 1;;
    *) return 1;;
  esac
}
remove_old_layout() {	# remove_old_layout TABLE CHAIN IF: delete only rules exactly of an older layout, by their words
  local t=$1 c=$2 ifc=$3 s line parts
  s=$(rules "$t" "$c") || return 1
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    old_layout_rule "$t" "$c" "$ifc" "$line" || continue
    read -ra parts <<< "$line"
    ipt -t "$t" -D "$c" "${parts[@]}" || return 1
  done <<< "$s"
}
delete_exact_copies() {	# delete_exact_copies TABLE CHAIN RULE: every copy of exactly RULE
  local t=$1 c=$2 rule=$3 s line parts
  s=$(rules "$t" "$c") || return 1
  while IFS= read -r line; do
    [ "$line" = "$rule" ] || continue
    read -ra parts <<< "$line"
    ipt -t "$t" -D "$c" "${parts[@]}" || return 1
  done <<< "$s"
}
xnu_in_needs_chain_drop() {	# some link there still has a 29a1a86 block, which ends in INPUT only through the chain-wide drop
  local s=$1 line parts i l check found ifaces=()
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    read -ra parts <<< "$line"
    for i in "${!parts[@]}"; do
      [ "${parts[$i]}" = -i ] || continue
      l=${parts[$((i + 1))]:-}
      [ -n "$l" ] || continue
      found=
      for check in "${ifaces[@]}"; do [ "$check" = "$l" ] && found=1; done
      [ -n "$found" ] || ifaces+=("$l")
    done
  done <<< "$s"
  [ "${#ifaces[@]}" -gt 0 ] || return 1
  for l in "${ifaces[@]}"; do
    found=
    while IFS= read -r check; do
      [ "$check" = "-i $l -j DROP" ] && { found=1; break; }
    done <<< "$s"
    [ -n "$found" ] || return 0
  done
  return 1
}

# The octets this link had before, for the NAT cleanup after its new rules are in place. A table or chain that cannot be
# listed simply contributes nothing.
old_octets=()
add_old_octet() {
  local x=$1 seen
  [ "$x" != "$OCT" ] || return 0
  for seen in "${old_octets[@]}"; do [ "$seen" = "$x" ] && return 0; done
  old_octets+=("$x")
}
old_octets_from() {
  local t=$1 c=$2 line x xs xd rest
  while IFS= read -r line; do
    case $line in
      "! -s 192.168."*".0/24 -i $IF -j DROP")
        x=${line#! -s 192.168.}; x=${x%%.0/24 -i "$IF" -j DROP}
        case $x in ''|*[!0-9]*) ;; *) add_old_octet "$x";; esac;;
      "-s 192.168."*".0/24 -d 192.168."*".1/32 -i $IF "*)
        rest=${line#-s 192.168.}; xs=${rest%%.0/24*}
        rest=${line#* -d 192.168.}; xd=${rest%%.1/32*}
        case $xs in ''|*[!0-9]*) continue;; esac
        case $xd in ''|*[!0-9]*) continue;; esac
        [ "$xs" = "$xd" ] && add_old_octet "$xs";;
      "-d 192.168."*".1/32 -i $IF "*)
        x=${line#-d 192.168.}; x=${x%%.1/32 -i "$IF"*}
        case $x in ''|*[!0-9]*) ;; *) add_old_octet "$x";; esac;;
    esac
  done <<< "$(qrules "$t" "$c")"
}
old_octets_from filter FORWARD
old_octets_from filter XNU-FWD
old_octets_from raw PREROUTING
old_octets_from raw XNU-RAW
old_octets_from filter XNU-IN

# INPUT. XNU-IN has this link's rules, ending in its own drop, before INPUT jumps to it, so the jump never ends in a
# chain without one. Guest replies to host-opened connections, DHCP, DNS and ping are for this link's gateway alone.
# The host ports RETURN to INPUT, where XNU-CACHE decides them; the final drop keeps every other host address and
# service closed.
iptw -t filter -S XNU-IN >/dev/null 2>&1 || ipt -t filter -N XNU-IN || exit 1
input_rules=(
  "-s $NET.0/24 -d $NET.1/32 -i $IF -m state --state RELATED,ESTABLISHED -j ACCEPT"
  "-s 0.0.0.0/32 -d 255.255.255.255/32 -i $IF -p udp -m udp --sport 68 --dport 67 -j ACCEPT"
  "-s $NET.0/24 -d 255.255.255.255/32 -i $IF -p udp -m udp --dport 67 -j ACCEPT"
  "-s $NET.0/24 -d $NET.1/32 -i $IF -p udp -m udp --dport 67 -j ACCEPT"
  "-s $NET.0/24 -d $NET.1/32 -i $IF -p udp -m udp --dport 53 -j ACCEPT"
  "-s $NET.0/24 -d $NET.1/32 -i $IF -p tcp -m tcp --dport 53 -j ACCEPT"
  "-s $NET.0/24 -d $NET.1/32 -i $IF -p icmp -m icmp --icmp-type 8 -j ACCEPT"
)
for p in "${host_ports[@]}"; do
  input_rules+=("-s $NET.0/24 -d $NET.1/32 -i $IF -p tcp -m tcp --dport $p -j RETURN")
done
input_rules+=("-i $IF -j DROP")
# The new block, with its per-link drop, is in place before prune removes this link's old block: no window. A sibling
# link whose run is still to come keeps exactly the host access it had until then: nothing in XNU-IN under the oldest
# layout, or its block plus the chain-wide drop under the next one.
place filter XNU-IN 0 "${input_rules[@]}" || exit 1
prune filter XNU-IN "$IF" "${input_rules[@]}" || exit 1
s=$(rules filter XNU-IN) || exit 1
if xnu_in_needs_chain_drop "$s"; then
  last filter XNU-IN "-j DROP" || exit 1
else
  delete_exact_copies filter XNU-IN "-j DROP" || exit 1
fi
top filter INPUT "-i xnu+ -j XNU-IN" || exit 1

# FORWARD. A packet conntrack cannot place (a stray RST or ACK after the NAT entry expired) is not let out unNATed with
# the hosted system's private source address. The private-range drops are below explicit XNU_NET_ALLOW accepts, so one
# of those can name a private network when the host's setup requires it. With no default route there is no uplink rule.
forward_rules=(
  "! -s $NET.0/24 -i $IF -j DROP"
  "-i $IF -m state --state INVALID -j DROP"
  "-o $IF -m state --state RELATED,ESTABLISHED -j ACCEPT"
)
if [ -n "$up" ]; then
  for netcidr in "${allows[@]}"; do
    if [ "${netcidr#*/}" = 0 ]; then forward_rules+=("-i $IF -o $up -j ACCEPT")
    else forward_rules+=("-d $netcidr -i $IF -o $up -j ACCEPT"); fi
  done
fi
forward_rules+=(
  "-d 169.254.0.0/16 -i $IF -j DROP"
  "-d 10.0.0.0/8 -i $IF -j DROP"
  "-d 172.16.0.0/12 -i $IF -j DROP"
  "-d 192.168.0.0/16 -i $IF -j DROP"
  "-d 100.64.0.0/10 -i $IF -j DROP"
)
[ -z "$up" ] || forward_rules+=("-i $IF -o $up -j ACCEPT")
forward_rules+=("-i $IF -j DROP")
fw_rules=()
for rule in "${forward_rules[@]}"; do
  for seen in "${fw_rules[@]}"; do [ "$seen" = "$rule" ] && continue 2; done
  fw_rules+=("$rule")
done
iptw -t filter -S XNU-FWD >/dev/null 2>&1 || ipt -t filter -N XNU-FWD || exit 1
top filter XNU-FWD "-i xnu+ -o xnu+ -j DROP" || exit 1
place filter XNU-FWD 1 "${fw_rules[@]}" || exit 1
prune filter XNU-FWD "$IF" "${fw_rules[@]}" || exit 1
top filter FORWARD "-i xnu+ -j XNU-FWD" "-o xnu+ -j XNU-FWD" || exit 1
remove_old_layout filter FORWARD "$IF" || exit 1

# raw PREROUTING, before connection tracking: a forked child's packets for its parent's connections (same addresses and
# ports, in window) would otherwise update or close the parent's entries, and its packets to the host's own addresses
# are stopped too. The ACCEPT above the drop lets DHCP DISCOVER and REQUEST through, whose source is 0.0.0.0; they are
# to the host itself (INPUT), never forwarded. place() keeps that order without a removal-then-reinsert window, and a
# failure stops before the link comes up, and recovery never takes a drop away.
raw_accept="-s 0.0.0.0/32 -i $IF -p udp -m udp --sport 68 --dport 67 -j ACCEPT"
raw_drop="! -s $NET.0/24 -i $IF -j DROP"
if raw_err=$(iptw -t raw -S PREROUTING 2>&1 >/dev/null); then
  if { iptw -t raw -S XNU-RAW >/dev/null 2>&1 || ipt -t raw -N XNU-RAW; } &&
    place raw XNU-RAW 0 "$raw_accept" "$raw_drop" &&
    prune raw XNU-RAW "$IF" "$raw_accept" "$raw_drop" &&
    top raw PREROUTING "-i xnu+ -j XNU-RAW" &&
    remove_old_layout raw PREROUTING "$IF"; then
    :
  else
    echo "vm-net-up: raw PREROUTING for $IF could not be put in place: stopping before the link comes up" >&2; exit 1
  fi
elif [[ $raw_err == *"Table does not exist"* ]]; then
  echo "vm-net-up: no raw table: foreign sources are dropped in FORWARD only" >&2
else
  echo "vm-net-up: iptables -t raw -S PREROUTING: $raw_err" >&2; exit 1
fi

# NAT by the default route's interface alone. Rules for this network that name an older interface (or every one, when
# the host has no default route now) are removed after the new forwarding rules are in place.
nat_rule=
if [ -n "$up" ]; then
  nat_rule="-s $NET.0/24 -o $up -j MASQUERADE"
  read -ra parts <<< "$nat_rule"
  iptw -t nat -C POSTROUTING "${parts[@]}" 2>/dev/null || ipt -t nat -A POSTROUTING "${parts[@]}" || exit 1
fi
s=$(rules nat POSTROUTING) || exit 1
while IFS= read -r line; do
  case $line in
    "-s $NET.0/24 "*" -j MASQUERADE")
      [ "$line" = "$nat_rule" ] && continue
      read -ra parts <<< "$line"
      ipt -t nat -D POSTROUTING "${parts[@]}" || exit 1;;
  esac
done <<< "$s"

# An octet this link no longer has keeps its NAT rule only while another link still forwards that network.
other_link_forwards() {
  local x=$1 chain s line parts found=
  for chain in FORWARD XNU-FWD; do
    s=$(rules filter "$chain") || return 2
    while IFS= read -r line; do
      read -ra parts <<< "$line"
      if [ "${#parts[@]}" = 7 ] && [ "${parts[0]}" = '!' ] && [ "${parts[1]}" = -s ] &&
        [ "${parts[2]}" = "192.168.$x.0/24" ] && [ "${parts[3]}" = -i ] && [ "${parts[5]}" = -j ] && [ "${parts[6]}" = DROP ] &&
        [ "${parts[4]}" != "$IF" ]; then
        case ${parts[4]} in xnu[0-9]|xnu[0-9][0-9]) found=1;; esac
      fi
    done <<< "$s"
  done
  [ -n "$found" ]
}
for x in "${old_octets[@]}"; do
  other_link_forwards "$x"; rc=$?
  case $rc in 0) continue;; 1) ;; *) exit 1;; esac
  s=$(rules nat POSTROUTING) || exit 1
  while IFS= read -r line; do
    case $line in
      "-s 192.168.$x.0/24 "*" -j MASQUERADE")
        read -ra parts <<< "$line"
        ipt -t nat -D POSTROUTING "${parts[@]}" || exit 1;;
    esac
  done <<< "$s"
done

# The way out can have a smaller MTU than en0's 1500 (e.g. 1460). Without this the hosted system announces an MSS
# of 1460, the far end's full-size segments do not fit, and a TLS handshake with a large reply (github.com, npm) never ends.
iptw -t mangle -C FORWARD -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu 2>/dev/null ||
  ipt -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu || exit 1

sudo ip addr replace "$NET.1/24" dev "$IF"
sudo ip link set dev "$IF" mtu "$mtu"
sudo ip link set "$IF" up
sysctlw net.ipv4.ip_forward 1
exec 9<&-
# An uplink with hardware GRO (virtual NIC) hands Linux packets it has marked for segmentation. xnu0 takes one
# frame at a time, so Linux segments them again on the way to it, and for some of them __skb_gso_segment returns -EINVAL:
# validate_xmit_skb drops the packet (xnu0's tx_dropped) and every retransmission of it, and a download into the hosted
# system stalls after its first packets. With hardware GRO off on the uplink they arrive as they were sent.
if command -v ethtool >/dev/null && ethtool -k "$up" 2>/dev/null | grep -q '^rx-gro-hw: on'; then
  sudo ethtool -K "$up" rx-gro-hw off && echo "vm-net-up: hardware GRO off on $up (its packets cannot be forwarded to xnu0)"
fi
command -v dnsmasq >/dev/null || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q dnsmasq-base >/dev/null 2>&1
D=no
if command -v dnsmasq >/dev/null; then
  # the link has one guest, so a wildcard MAC gives the name to whichever client asks. dnsmasq reads the file at its start
  # (every run restarts it, below), after it has given up root: written next to it and moved into place, mode 0644
  # whatever the caller's umask
  H=/run/dnsmasq-$IF.hosts
  printf '%s\n' "*:*:*:*:*:*,$NAME" | sudo tee "$H.new" >/dev/null && sudo chmod 0644 "$H.new" && sudo mv -f "$H.new" "$H" ||
    { echo "vm-net-up: cannot write $H" >&2; exit 1; }
  # pkill does not wait for the one it ended, which holds 192.168.77.1's ports a moment longer. A dnsmasq started in that
  # moment fails ("Address already in use") and then there is none: every second start of the hosted system had no DHCP
  # and no DNS. Waited for by process id, taken before the kill: a process that is ending has no command line to be
  # found by any more while it still has its sockets.
  # (this link's only: "--interface=xnu1 " is not xnu10's), and dnsmasq's only: another process whose command line has that
  # text (an ssh carrying a job's script, an editor) is not one to end
  OLD=
  for p in $(pgrep -f "dnsmasq.*--interface=$IF " || true); do
    [ "$(cat "/proc/$p/comm" 2>/dev/null)" = dnsmasq ] && OLD="$OLD $p"
  done
  for p in $OLD; do sudo kill "$p" 2>/dev/null; done
  for _ in $(seq 1 50); do
    left=; for p in $OLD; do ! sudo kill -0 "$p" 2>/dev/null || left=1; done
    [ -n "$left" ] || break; sleep 0.1
  done
  # authoritative: the link is this hosted system's alone, so one asking for the address it had before (a lease file this
  # dnsmasq never wrote) is answered at once, not ignored until its client gives up and starts over (about 14 s).
  # no-ping: for the same reason no other machine can hold an address here, and dnsmasq's check that none does (an echo
  # request to it, and 3 s for an answer that never comes) held every boot's address back: 3 to 4 s of each start
  # no-hosts: the host's /etc/hosts is not the guest's business
  # fixed public resolvers: nor is the host's resolver, on a cloud host the metadata server, which answers internal names
  DNS=(--no-resolv --server=8.8.8.8 --server=1.1.1.1 --stop-dns-rebind)
  if sudo dnsmasq --interface="$IF" --bind-interfaces --except-interface=lo --dhcp-range="$NET.2,$NET.50,$XNU_NET_LEASE" \
    --dhcp-authoritative --no-ping --no-hosts "${DNS[@]}" --dhcp-option=3,"$NET.1" --dhcp-option=6,"$NET.1" --dhcp-option=26,"$mtu" \
    --dhcp-hostsfile="$H" --pid-file="/run/dnsmasq-$IF.pid" --dhcp-leasefile="/run/dnsmasq-$IF.leases"
  then D=yes; else D="DID NOT START (the hosted system gets no address and no DNS)"; fi
fi
[ -n "$up" ] && N="via $up" || N="none (this host has no default route)"
echo "vm-net-up: $IF $NET.1/24 mtu $mtu up, NAT $N, dnsmasq: $D"
