#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# On the arm64 Linux host of a pool (xnu-runnerd): does the host stay flat while the pool boots every guest fresh after
# --guest-max-age? A guest loses memory it does not give back, so the pool recycles it; that only works for days if the
# host loses nothing per guest boot and teardown. `sample` takes one row of host numbers, `check` reads a file of rows.
#
# Usage: xnu-pool-watch.sh --header
#        xnu-pool-watch.sh sample [--pid PID] [--recycles N] [--label TEXT]
#        xnu-pool-watch.sh check FILE [--only-label TEXT] [--skip N] [--min-recycles K] [--require NAME[,NAME...]] [limits]
#
# --header prints the header row and sample prints one row, tab-separated, on stdout; the caller appends them to a file.
# The columns, in this order (a - where a value cannot be read; that is no failure):
#   epoch, label (TEXT, tabs and newlines made spaces), recycles (N as given: the daemon's status says it),
#   mem_avail_kb, mem_free_kb, slab_kb, sunreclaim_kb, cma_free_kb (/proc/meminfo), dm_devs (/sys/block/dm-*),
#   loop_devs (/sys/block/loop* with a backing file), vartmp_free_kb (df's available on /var/tmp),
#   pid_rss_kb, pid_fds, pid_threads (of PID, e.g. xnu-runnerd's), kmsg_bad (kernel log lines that say BUG:, Oops,
#   Kernel panic, an RCU stall, scheduling while atomic, Call trace:, Unable to handle kernel, Internal error:,
#   soft lockup, Out of memory: Killed process, blocked for more than or unregister_netdevice: waiting; the log is read
#   with dmesg, and with sudo -n dmesg when a normal user may not (Ubuntu's dmesg_restrict); - when neither may),
#   leases (lines in the dnsmasq lease file XNU_WATCH_LEASES, default /var/lib/misc/dnsmasq.xnu0.leases).
# /proc and /sys are read under XNU_WATCH_ROOT (default empty: the host's own); df, dmesg and sudo are found through PATH.
#
# Device counts, the daemon's fds, leases and free memory move with the number of guests running at that minute, so the
# compared rows must be taken in the same pool state, for example every guest warm and idle; the caller labels those
# rows (say `settled`) and checks with --only-label settled: only rows whose label is exactly TEXT are compared.
# check compares the first compared row after the first N of them (--skip, default 0: the run's warm-up) with the last
# one, one line per measure, and ends with a line "POOL WATCH: PASS|FAIL | rows <rows compared> | span ... ". Limits
# (whole numbers): --mem-drop-mb 512 (mem_avail_kb), --sunreclaim-grow-mb 128, --slab-grow-mb 256, --cma-drop-mb 64,
# --disk-drop-mb 2048 (vartmp_free_kb), --rss-grow-mb 64, --fd-grow 16, --thread-grow 8, --lease-grow 8; dm_devs and
# loop_devs may not be above the first row's. The kernel log is a ring that drops old lines (3 -> 1 -> 2 is a new line
# behind two that left), so kmsg_bad may not rise from one row to the next anywhere from the first compared row to the
# last (labelled or not, - rows skipped; a fall is no failure); the line gives the total of the rises and the first row
# with one. A measure that is - in either compared row (kmsg_bad: in all but one row of that span) is "not measured";
# --require NAME,... (given twice: both lists; a name given again counts once) makes those FAIL when not measured.
# mem_avail per recycle (mem_per_recycle) is minus the least-squares slope of mem_avail_kb against recycles over the
# first compared row of each recycles value, printed with the slope's standard error (± kB), because two rows are not
# enough on a real host: mem_avail_kb steps by up to 150 MB at a recycle (the last row of one guest against the first
# row of the next), not between neighbouring settled rows. It may be at most --mem-per-recycle-mb 16 (the standard error
# does not decide), so a slow leak shows before it adds up to --mem-drop-mb. Fewer than 4 such points is "not
# measured". recycles falling anywhere in that span (a daemon restart resets its count) prints a warn:
# line and leaves the fit not measured; with --min-recycles K above 0 it is a FAIL, and recycles must also have grown by
# at least K. The lowest mem_avail_kb from the first compared row to the last (labelled or not) is reported.
# Status: 0 PASS, 1 FAIL, 2 a refused argument or a file that cannot be used (which line says why).
set -u
export LC_ALL=C	# [0-9] and df's columns as written, whatever the caller's locale
COLS=(epoch label recycles mem_avail_kb mem_free_kb slab_kb sunreclaim_kb cma_free_kb dm_devs loop_devs vartmp_free_kb
  pid_rss_kb pid_fds pid_threads kmsg_bad leases)
refuse() { echo "xnu-pool-watch: $*" >&2; exit 2; }
whole() { case $1 in ''|*[!0-9]*) return 1;; esac; }
or_dash() { if whole "${1-}"; then echo "$1"; else echo -; fi; }
header() { local IFS=$'\t'; echo "${COLS[*]}"; }

sample() {
  local pid='' recycles=- label=- R=${XNU_WATCH_ROOT:-} m p b n out
  while [ $# -gt 0 ]; do
    [ $# -ge 2 ] || refuse "sample: $1 needs a value"
    case $1 in
      --pid) whole "$2" || refuse "sample: --pid '$2' is not a process number"; pid=$2;;
      --recycles) whole "$2" || refuse "sample: --recycles '$2' is not a whole number"; recycles=$2;;
      --label) label=${2//$'\t'/ }; label=${label//$'\n'/ }; [ -n "$label" ] || label=-;;
      *) refuse "sample: unknown option '$1' (options are spelled in full: --pid, --recycles, --label)";;
    esac
    shift 2
  done
  local row=("$(date +%s)" "$label" "$recycles")
  m=$(awk '{ v[$1] = $2 } END { n = split("MemAvailable: MemFree: Slab: SUnreclaim: CmaFree:", k, " ")
    for (i = 1; i <= n; i++) printf "%s ", (k[i] in v) ? v[k[i]] : "-" }' "$R/proc/meminfo" 2>/dev/null)
  read -r -a m <<< "$m"
  for p in 0 1 2 3 4; do row+=("$(or_dash "${m[$p]-}")"); done
  if [ -d "$R/sys/block" ]; then
    n=0; for p in "$R"/sys/block/dm-*; do if [ -e "$p" ] || [ -L "$p" ]; then n=$((n + 1)); fi; done; row+=("$n")
    n=0
    for p in "$R"/sys/block/loop*; do
      b=''; [ ! -r "$p/loop/backing_file" ] || { read -r b || :; } < "$p/loop/backing_file"; [ -z "$b" ] || n=$((n + 1))
    done
    row+=("$n")
  else row+=(- -); fi
  row+=("$(or_dash "$(df -Pk /var/tmp 2>/dev/null | awk 'NR == 2 { print $4 }')")")
  if [ -n "$pid" ] && [ -r "$R/proc/$pid/status" ]; then
    row+=("$(or_dash "$(awk '$1 == "VmRSS:" { print $2 }' "$R/proc/$pid/status" 2>/dev/null)")")
    if out=$(ls -A "$R/proc/$pid/fd" 2>/dev/null); then
      if [ -z "$out" ]; then row+=(0); else row+=("$(( $(printf '%s\n' "$out" | wc -l) ))"); fi
    else row+=(-); fi
    row+=("$(or_dash "$(awk '$1 == "Threads:" { print $2 }' "$R/proc/$pid/status" 2>/dev/null)")")
  else row+=(- - -); fi
  if out=$(dmesg 2>/dev/null) || out=$(sudo -n dmesg 2>/dev/null); then
    row+=("$(printf '%s\n' "$out" | grep -cE 'BUG:|Oops|Kernel panic|rcu_sched.*stall|rcu:.*stall|scheduling while atomic|Call trace:|Unable to handle kernel|Internal error:|soft lockup|Out of memory: Killed process|blocked for more than|unregister_netdevice: waiting')")
  else row+=(-); fi
  p=${XNU_WATCH_LEASES:-/var/lib/misc/dnsmasq.xnu0.leases}
  if [ -f "$p" ] && [ -r "$p" ]; then row+=("$(or_dash "$(grep -c '' < "$p")")"); else row+=(-); fi
  local IFS=$'\t'; echo "${row[*]}"
}

check() {
  local f=${1-} o
  local skip=0 min_recycles=0 mem_drop_mb=512 sunreclaim_grow_mb=128 slab_grow_mb=256 cma_drop_mb=64 disk_drop_mb=2048
  local rss_grow_mb=64 fd_grow=16 thread_grow=8 lease_grow=8 mem_per_recycle_mb=16 only_label='' labelled=0 require=''
  local names re
  names=$(IFS='|'; echo "${COLS[*]:3}|mem_per_recycle"); re="^($names)(,($names))*\$"
  [ -n "$f" ] || refuse "check: name the file of rows"
  shift
  while [ $# -gt 0 ]; do
    case $1 in
      --skip|--min-recycles|--mem-drop-mb|--sunreclaim-grow-mb|--slab-grow-mb|--cma-drop-mb|--disk-drop-mb|--rss-grow-mb|--fd-grow|--thread-grow|--lease-grow|--mem-per-recycle-mb)
        [ $# -ge 2 ] || refuse "check: $1 needs a value"
        whole "$2" || refuse "check: $1 '$2' is not a whole number"
        o=${1#--}; printf -v "${o//-/_}" %s "$2"; shift 2;;
      --only-label) [ $# -ge 2 ] || refuse "check: $1 needs a value"; only_label=$2; labelled=1; shift 2;;
      --require)
        [ $# -ge 2 ] || refuse "check: $1 needs a value"
        [[ $2 =~ $re ]] || refuse "check: --require '$2' is not a list of measured columns (${names//|/, })"
        require=${require:+$require,}$2; shift 2;;
      *) refuse "check: unknown option '$1' (options are spelled in full)";;
    esac
  done
  [ -f "$f" ] && [ -r "$f" ] || refuse "check: $f: no readable file"
  XNU_WATCH_ONLY_LABEL=$only_label awk -F '\t' -v hdr="$(header)" -v skip="$skip" -v min_recycles="$min_recycles" \
    -v file="$f" -v labelled="$labelled" -v require="$require" -v mpr="$mem_per_recycle_mb" \
    -v mem="$mem_drop_mb" -v sunr="$sunreclaim_grow_mb" -v slab="$slab_grow_mb" -v cma="$cma_drop_mb" \
    -v disk="$disk_drop_mb" -v rss="$rss_grow_mb" -v fds="$fd_grow" -v thr="$thread_grow" -v lease="$lease_grow" '
    function bad(msg) { printf "xnu-pool-watch: check: %s: %s\n", file, msg > "/dev/stderr"; unusable = 1; exit 2 }
    function add(list, name) { return list == "" ? name : list ", " name }
    function unmeasure(name) { unmeasured = add(unmeasured, name); um[name] = 1 }
    function up1(v,    c) { c = int(v * 10); if (c < v * 10) c++; return sprintf("%.1f", c / 10) }	# never below v
    function measure(i, kind, limit, what,    d, ok) {	# kind: grow or drop (by at most limit), or none (not above)
      if (first[i] == "-" || last[i] == "-") { unmeasure(col[i]); return }
      d = kind == "drop" ? first[i] - last[i] : last[i] - first[i]
      ok = kind == "none" ? last[i] <= first[i] : d <= limit
      if (!ok) failed = add(failed, col[i])
      printf "%-6s %s %s -> %s (%s)\n", ok ? "ok:" : "FAIL:", col[i], first[i], last[i], what
    }
    BEGIN { ncol = split(hdr, col, "\t"); only = ENVIRON["XNU_WATCH_ONLY_LABEL"] }
    NR == 1 { if ($0 != hdr) bad("line 1 is not the header (" col[1] "\t" col[2] "\t...)"); next }
    {
      if (NF != ncol) bad("line " NR " has " NF " fields, not " ncol)
      if ($1 !~ /^[0-9]+$/) bad("line " NR ": " col[1] " \"" $1 "\" is not a number")
      for (i = 3; i <= ncol; i++) if ($i !~ /^([0-9]+|-)$/) bad("line " NR ": " col[i] " \"" $i "\" is neither a number nor -")
      data++; cmp = 0
      if ((!labelled || ($2 "") == (only "")) && ++lrows > skip) { cmp = 1; if (++n == 1) for (i = 1; i <= ncol; i++) first[i] = $i }
      if (n) {	# from the first compared row on; taken up to the last compared row
        if ($4 != "-" && (plow == "" || $4 + 0 < plow + 0)) { plow = $4; plowline = NR }
        if ($15 != "-") {
          if (pkn++ == 0) pkfirst = $15
          else if ($15 + 0 > pkprev + 0) { pkrise += $15 - pkprev; if (pkre == "") { pkre = $1; pkrl = $2 } }
          pkprev = $15
        }
        if ($3 != "-") {
          if (prprev != "" && $3 + 0 < prprev + 0 && prfe == "") { prfe = $1; prfl = $2; prfrom = prprev; prto = $3 }
          prprev = $3
        }
      }
      if (cmp) {
        for (i = 1; i <= ncol; i++) last[i] = $i; low = plow; lowline = plowline
        kn = pkn; kfirst = pkfirst; klast = pkprev; krise = pkrise; kre = pkre; krl = pkrl
        rfe = prfe; rfl = prfl; rfrom = prfrom; rto = prto
        if ($3 != "-" && $4 != "-" && !(($3 + 0) in seen)) {	# the first compared row of each recycles value: a fit point
          seen[$3 + 0]; if (np++ == 0) { x0 = $3; y0 = $4 }
          x = $3 - x0; y = $4 - y0; sx += x; sy += y; sxx += x * x; sxy += x * y; syy += y * y
        }
      }
    }
    END {
      if (unusable) exit 2
      if (NR == 0) bad("empty, not even the header")
      if (n < 2 && !labelled) bad(data + 0 " data rows, " n + 0 " after skipping " skip ": 2 are needed")
      if (n < 2) bad(data + 0 " data rows, " lrows + 0 " labelled \"" only "\", " n + 0 " of them after skipping " skip ": 2 are needed")
      measure(4, "drop", mem * 1024, "may fall by at most " mem * 1024 " kB, --mem-drop-mb " mem)
      measure(6, "grow", slab * 1024, "may grow by at most " slab * 1024 " kB, --slab-grow-mb " slab)
      measure(7, "grow", sunr * 1024, "may grow by at most " sunr * 1024 " kB, --sunreclaim-grow-mb " sunr)
      measure(8, "drop", cma * 1024, "may fall by at most " cma * 1024 " kB, --cma-drop-mb " cma)
      measure(9, "none", 0, "may not be above the first")
      measure(10, "none", 0, "may not be above the first")
      measure(11, "drop", disk * 1024, "may fall by at most " disk * 1024 " kB, --disk-drop-mb " disk)
      measure(12, "grow", rss * 1024, "may grow by at most " rss * 1024 " kB, --rss-grow-mb " rss)
      measure(13, "grow", fds, "may grow by at most " fds ", --fd-grow " fds)
      measure(14, "grow", thr, "may grow by at most " thr ", --thread-grow " thr)
      if (kn < 2) unmeasure(col[15])
      else if (kre == "") printf "%-6s %s %s -> %s, no rise over %d measured rows (any rise from one row to the next fails)\n", \
        "ok:", col[15], kfirst, klast, kn
      else {
        failed = add(failed, col[15])
        printf "%-6s %s %s -> %s, rises %d in total, the first at epoch %s (label %s) (any rise from one row to the next fails)\n", \
          "FAIL:", col[15], kfirst, klast, krise, kre, krl
      }
      measure(16, "grow", lease, "may grow by at most " lease ", --lease-grow " lease)
      if (rfe != "") printf "warn:  %s fell from %s to %s at epoch %s (label %s): the count cannot be trusted\n", col[3], rfrom, rto, rfe, rfl
      if (rfe != "" || np < 4) {
        unmeasure("mem_per_recycle")
        print "info:  mem_avail per recycle: not measured (" (rfe != "" ? "recycles fell" : np + 0 " of the 4 points needed") "; recycles " first[3] " -> " last[3] ")"
      } else {
        dxx = np * sxx - sx * sx; dxy = np * sxy - sx * sy; per = -dxy / dxx; ok = per <= mpr * 1024
        se = (np * syy - sy * sy - dxy * dxy / dxx) / (np - 2) / dxx	# (Syy - b*Sxy) / (n-2) / Sxx, its sums times np
        se = sqrt(se > 0 ? se : 0)	# a perfect line can round below 0
        if (!ok) failed = add(failed, "mem_per_recycle")
        r = first[3] == "-" || last[3] == "-" || first[4] == "-" || last[4] == "-" ? 0 : last[3] - first[3]
        fvl = r < 1 ? "-" : sprintf("%.1f kB (%s %s -> %s over %s recycles)", (first[4] - last[4]) / r, col[4], first[4], last[4], r)
        printf "%-6s mem_avail per recycle: %s kB ± %.1f kB (fit over %d points, the first compared row of each recycles value; first-vs-last %s; may be at most %s kB, --mem-per-recycle-mb %s%s)\n", \
          ok ? "ok:" : "FAIL:", ok ? sprintf("%.1f", per) : up1(per), se, np, fvl, mpr * 1024, mpr, \
          labelled ? "" : "; rows of every label: give --only-label for a steadier fit"
      }
      nreq = split(require, req, ",")
      for (j = 1; j <= nreq; j++) {
        if (req[j] in rq) continue	# a name given again counts once
        rq[req[j]]
        if (req[j] in um) { failed = add(failed, req[j]); printf "%-6s %s not measured (--require)\n", "FAIL:", req[j] }
      }
      if (min_recycles > 0) {
        ok = first[3] != "-" && last[3] != "-" && last[3] - first[3] >= min_recycles && rfe == ""
        if (!ok) failed = add(failed, col[3])
        printf "%-6s %s %s -> %s (must grow by at least %s and never fall, --min-recycles)\n", ok ? "ok:" : "FAIL:", col[3], first[3], last[3], min_recycles
      }
      if (low == "") print "info:  lowest " col[4] ": not measured in any row"
      else print "info:  lowest " col[4] " " low " kB, line " lowline
      k = split(failed, names, ", ")
      printf "POOL WATCH: %s | rows %d | span %d s | recycles %s -> %s | %d failed: %s | not measured: %s\n", \
        k ? "FAIL" : "PASS", n, last[1] - first[1], first[3], last[3], k, k ? failed : "none", unmeasured == "" ? "none" : unmeasured
      exit k ? 1 : 0
    }' "$f"
}

case ${1-} in
  --header) [ $# = 1 ] || refuse "--header takes nothing more"; header;;
  sample) shift; sample "$@";;
  check) shift; check "$@";;
  *) refuse "usage: xnu-pool-watch.sh --header | sample [--pid PID] [--recycles N] [--label TEXT] | check FILE [--only-label TEXT] [--skip N] [--min-recycles K] [--require NAME[,NAME...]] [limits]";;
esac
