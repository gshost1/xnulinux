#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# scripts/xnu-pool-watch.sh as it is. sample reads a stand-in /proc and /sys under $T/root (XNU_WATCH_ROOT), a lease
# file under $T, and stand-ins for df, dmesg and sudo (the real sudo is never called); check reads files of rows written
# here. Nothing listens, nothing runs.
. "$(dirname "$0")/lib.sh"
W=$REPO/scripts/xnu-pool-watch.sh; R=$T/root; export XNU_WATCH_ROOT=$R XNU_WATCH_LEASES=$T/leases
watch() { /bin/bash "$W" "$@" > "$T/out" 2> "$T/err"; }

# the stand-in host: meminfo, two device-mapper devices, three loops (one with no backing file), process 4242 with 5 fds
mkdir -p "$R/proc/4242/fd" "$R/sys/block/dm-0" "$R/sys/block/dm-1" "$R/sys/block/sda" \
  "$R/sys/block/loop0/loop" "$R/sys/block/loop1/loop" "$R/sys/block/loop2/loop"
meminfo() { printf 'MemTotal: 9000 kB\nMemFree: 2000 kB\nMemAvailable: 3000 kB\nSlab: 400 kB\nSUnreclaim: 100 kB\n'; }
{ meminfo; echo 'CmaFree: 64 kB'; } > "$R/proc/meminfo"
echo /var/tmp/a.img > "$R/sys/block/loop0/loop/backing_file"; echo /var/tmp/b.img > "$R/sys/block/loop1/loop/backing_file"
: > "$R/sys/block/loop2/loop/backing_file"
printf 'Name:\txnu-runnerd\nVmRSS:\t   12345 kB\nThreads:\t7\n' > "$R/proc/4242/status"
for i in 0 1 2 3 4; do : > "$R/proc/4242/fd/$i"; done
printf '1 a\n2 b\n' > "$T/leases"
stub df <<'EOF'
[ "$*" = '-Pk /var/tmp' ] || exit 1
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/vda1 20000000 1000 98765 1%% /\n'
EOF
kmsg() { printf '%s\n' "$@" > "$T/dmesg-out"; }	# kmsg LINE...: what dmesg prints
kmsg 'BUG: unable to handle page fault' 'Internal error: Oops: 96000004' 'Call trace:' \
  'rcu: INFO: rcu_sched detected stalls on CPUs' 'a bug: in lower case' 'eth0: link up'
echo 0 > "$T/dmesg-rc"; echo 0 > "$T/sudo-rc"
stub dmesg <<'EOF'
[ "$(cat "$T/dmesg-rc")" = 0 ] || { echo 'dmesg: read kernel buffer failed: Operation not permitted' >&2; exit 1; }
cat "$T/dmesg-out"
EOF
stub sudo <<'EOF'
[ "$*" = '-n dmesg' ] && [ "$(cat "$T/sudo-rc")" = 0 ] || { echo 'sudo: a password is required' >&2; exit 1; }
printf '%s\n' 'BUG: from sudo' 'Oops: from sudo' 'eth0: link up'
EOF
field() { awk -F '\t' -v n="$1" 'NR == 1 { for (i = 1; i <= NF; i++) if ($i == n) c = i } NR == 2 { print $c }' "$T/hdr" "$T/out"; }
nfields() { awk -F '\t' '{ print NF }' "$1"; }

watch --header; s=$?; cp "$T/out" "$T/hdr"
check '--header: the columns in order' [ $s = 0 -a "$(cat "$T/hdr")" = "$(printf 'epoch\tlabel\trecycles\tmem_avail_kb\tmem_free_kb\tslab_kb\tsunreclaim_kb\tcma_free_kb\tdm_devs\tloop_devs\tvartmp_free_kb\tpid_rss_kb\tpid_fds\tpid_threads\tkmsg_bad\tleases')" ]
watch sample --pid 4242 --recycles 5 --label 'run 1'; s=$?
check 'sample: status 0, one row with as many fields as the header' [ $s = 0 -a "$(wc -l < "$T/out")" = 1 -a "$(nfields "$T/out")" = "$(nfields "$T/hdr")" ]
check '... epoch is now' [ "$(field epoch)" -ge $(($(date +%s) - 5)) -a "$(field epoch)" -le "$(date +%s)" ]
for kv in label='run 1' recycles=5 mem_avail_kb=3000 mem_free_kb=2000 slab_kb=400 sunreclaim_kb=100 cma_free_kb=64 \
  dm_devs=2 loop_devs=2 vartmp_free_kb=98765 pid_rss_kb=12345 pid_fds=5 pid_threads=7 kmsg_bad=4 leases=2; do
  check "... ${kv%%=*} is ${kv#*=}" [ "$(field "${kv%%=*}")" = "${kv#*=}" ]
done
check '... read with dmesg, sudo not called' not called '^sudo'

# one log line per pattern, each the only line it matches: kmsg_bad 1; ordinary lines: 0
for l in 'BUG: Bad page state in process cc1' 'Oops: 0000 [#1] SMP' 'Kernel panic - not syncing: Fatal exception' \
  'INFO: rcu_sched self-detected stall on CPU' 'rcu: INFO: rcu_preempt detected stalls on CPUs/tasks' \
  'scheduling while atomic: kworker/0:1/42/0x00000002' 'Call trace:' \
  'Unable to handle kernel paging request at virtual address 0000000000000010' \
  'Internal error: SP/PC alignment exception: 8a000000 [#1] SMP' 'soft lockup - CPU#1 stuck for 23s! [kworker/1:2:77]' \
  'Out of memory: Killed process 4242 (qemu-system) total-vm:9000000kB' \
  'INFO: task kworker/0:1:42 blocked for more than 120 seconds.' \
  'unregister_netdevice: waiting for tap0 to become free. Usage count = 1'; do
  kmsg "$l"; watch sample; s=$?
  check "a log of only '$l': kmsg_bad 1" [ $s = 0 -a "$(field kmsg_bad)" = 1 ]
done
kmsg 'Booting Linux on physical CPU 0x0' 'a bug: in lower case' 'rcu: Hierarchical RCU implementation.' 'eth0: link up' \
  'Out of memory' 'unregister_netdevice: done'
watch sample; s=$?
check 'a log of ordinary lines: kmsg_bad 0' [ $s = 0 -a "$(field kmsg_bad)" = 0 ]
echo 1 > "$T/dmesg-rc"; watch sample; s=$?
check 'dmesg refused, sudo -n dmesg allowed: kmsg_bad from sudo -n dmesg (2)' [ $s = 0 -a "$(field kmsg_bad)" = 2 ]
check '... sudo only ever called as sudo -n dmesg (never a password prompt)' \
  [ "$(grep -c '^sudo' "$T/calls")" -ge 1 -a "$(grep '^sudo' "$T/calls" | grep -vcx 'sudo -n dmesg')" = 0 ]
echo 0 > "$T/dmesg-rc"

watch sample; s=$?
check 'sample without --pid: pid_rss_kb, pid_fds, pid_threads are -; label and recycles are -' \
  [ $s = 0 -a "$(field pid_rss_kb)$(field pid_fds)$(field pid_threads)$(field label)$(field recycles)" = ----- ]
watch sample --pid 99999; s=$?
check 'sample --pid of a process that is gone: the pid columns are -' [ $s = 0 -a "$(field pid_rss_kb)$(field pid_fds)$(field pid_threads)" = --- ]
echo 1 > "$T/dmesg-rc"; echo 1 > "$T/sudo-rc"; mv "$T/leases" "$T/leases.kept"; meminfo > "$R/proc/meminfo"; watch sample; s=$?
check 'dmesg and sudo -n dmesg failing, no lease file, no CmaFree line: kmsg_bad, leases, cma_free_kb are -, status 0' \
  [ $s = 0 -a "$(field kmsg_bad)$(field leases)$(field cma_free_kb)" = --- -a "$(field mem_avail_kb)" = 3000 ]
check '... and still no empty field' not grep -qE $'(^|\t)(\t|$)' "$T/out"
mv "$R/proc/meminfo" "$R/proc/meminfo.kept"; mv "$R/sys" "$T/sys.kept"; echo "exit 1" | stub df; watch sample; s=$?
check 'no meminfo, no /sys/block, df failing: all of their columns are -' \
  [ $s = 0 -a "$(field mem_avail_kb)$(field slab_kb)$(field dm_devs)$(field loop_devs)$(field vartmp_free_kb)" = ----- ]
watch sample --label "$(printf 'a\tb\nc')"; s=$?
check 'a label with a tab and a newline: made spaces, the row keeps its fields' [ $s = 0 -a "$(field label)" = 'a b c' -a "$(nfields "$T/out")" = 16 ]
watch sample --recycles abc; s=$?
check 'sample --recycles abc: refused (2), no row' [ $s = 2 -a ! -s "$T/out" ]
watch sample --pid; a=$?; watch sample --pi 4242; b=$?; watch sample --bogus 1; c=$?; watch --header sample; d=$?; watch bogus; e=$?
check 'sample --pid with no value, --pi (shortened), an unknown option, --header with more, an unknown command: each 2' \
  [ "$a$b$c$d$e" = 22222 ]

# check: files of rows. row [COLUMN=VALUE...]: a flat host's row with those values changed
NAMES=(epoch label recycles mem_avail_kb mem_free_kb slab_kb sunreclaim_kb cma_free_kb dm_devs loop_devs vartmp_free_kb
  pid_rss_kb pid_fds pid_threads kmsg_bad leases)
row() {
  local v=(1000 w 0 8000000 4000000 500000 100000 131072 2 2 10000000 50000 20 10 0 3) a i
  for a in "$@"; do for i in "${!NAMES[@]}"; do [ "${NAMES[$i]}" != "${a%%=*}" ] || v[$i]=${a#*=}; done; done
  local IFS=$'\t'; echo "${v[*]}"
}
rows() { cat "$T/hdr"; row; row epoch=2000 recycles=4 mem_avail_kb=6000000; row epoch=4600 recycles=40 "$@"; }	# the last row's changes
last() { tail -1 "$T/out"; }
refused_with() { [ "$s" = 2 ] && [ ! -s "$T/out" ] && grep -qF -- "$1" "$T/err"; }	# the last run: status 2, nothing on stdout, MESSAGE
rows > "$T/flat"; watch check "$T/flat"; s=$?
check 'check on a flat file: PASS, status 0' [ $s = 0 ]
check '... the last line (the fit not measured: named)' [ "$(last)" = 'POOL WATCH: PASS | rows 3 | span 3600 s | recycles 0 -> 40 | 0 failed: none | not measured: mem_per_recycle' ]
check '... a line per measure, each ok' [ "$(grep -c '^ok: ' "$T/out")" = 12 -a "$(grep -c '^FAIL: ' "$T/out")" = 0 ]
check '... per recycle not measured from 3 recycles values' grep -q '^info: *mem_avail per recycle: not measured (3 of the 4 points needed; recycles 0 -> 40)$' "$T/out"
check '... and the lowest mem_avail_kb of all rows, with its line' grep -q '^info: *lowest mem_avail_kb 6000000 kB, line 3$' "$T/out"
rows mem_avail_kb=7475712 > "$T/f"; watch check "$T/f"; s=$?
check 'mem_avail_kb falling by exactly the limit: PASS' [ $s = 0 ]

# one FAIL per limit (and the limit raised: PASS) and per fixed rule
for c in 'mem_avail_kb=7475711 --mem-drop-mb' 'slab_kb=762145 --slab-grow-mb' 'sunreclaim_kb=231073 --sunreclaim-grow-mb' \
  'cma_free_kb=65535 --cma-drop-mb' 'vartmp_free_kb=7902847 --disk-drop-mb' 'pid_rss_kb=115537 --rss-grow-mb' \
  'pid_fds=37 --fd-grow' 'pid_threads=19 --thread-grow' 'leases=12 --lease-grow' dm_devs=3 loop_devs=3 kmsg_bad=1; do
  set -- $c; n=${1%%=*}; rows "$1" > "$T/f"; watch check "$T/f"; s=$?
  check "$n over its limit: FAIL (1), named in the last line and on its own line" \
    [ $s = 1 -a "$(last | sed 's/.*| \(.*\) | not measured.*/\1/')" = "1 failed: $n" -a "$(grep -c "^FAIL: *$n " "$T/out")" = 1 ]
  [ $# = 1 ] || { watch check "$T/f" "$2" 100000; s=$?; check "... with $2 100000: PASS" [ $s = 0 ]; }
done

{ cat "$T/hdr"; row mem_avail_kb=9000000; row epoch=2000; row epoch=3000; } > "$T/f"
watch check "$T/f"; a=$?; watch check "$T/f" --skip 1; b=$?
check '--skip 1: the warm-up row is not the first compared (FAIL without it, PASS with it)' [ $a = 1 -a $b = 0 ]
check '... rows and span count from the first row compared' last | grep -q '^POOL WATCH: PASS | rows 2 | span 1000 s'
watch check "$T/f" --skip 2; s=$?
check '--skip leaving one row: unusable (2), says so' refused_with '1 after skipping 2: 2 are needed'

watch check "$T/flat" --min-recycles 40; a=$?; watch check "$T/flat" --min-recycles 41; b=$?
check '--min-recycles 40 on recycles 0 -> 40: PASS; 41: FAIL' [ $a = 0 -a $b = 1 ]
check '... named recycles' last | grep -q '| 1 failed: recycles |'
rows recycles=- > "$T/f"; watch check "$T/f"; a=$?; watch check "$T/f" --min-recycles 1; b=$?
check 'recycles - in the last row: no verdict without --min-recycles, FAIL with it' [ $a = 0 -a $b = 1 ]

{ cat "$T/hdr"; row cma_free_kb=-; row epoch=2000 pid_rss_kb=- pid_fds=999; } > "$T/f"; watch check "$T/f"; s=$?
check 'a measure that is - in the first or the last row: not measured, fails nothing' \
  [ $s = 1 -a "$(last | sed 's/.*| //')" = 'not measured: cma_free_kb, pid_rss_kb, mem_per_recycle' ]
check '... (only pid_fds failed)' last | grep -q '| 1 failed: pid_fds |'
cp "$T/f" "$T/holes"
failed() { last | sed 's/.*| \([0-9]* failed: .*\) | not measured.*/\1/'; }

# the kernel log is a ring: any rise from one measured row to the next counts, and the first such row is named
{ cat "$T/hdr"; row; row epoch=2000 label=hour-10 kmsg_bad=1; row epoch=3000; } > "$T/f"; watch check "$T/f"; s=$?
check 'kmsg_bad 0 -> 1 -> 0 (the line fell out of the ring): FAIL, named kmsg_bad' [ $s = 1 -a "$(failed)" = '1 failed: kmsg_bad' ]
check '... the line names the row of the highest' grep -q '^FAIL: *kmsg_bad 0 -> 0, rises 1 in total, the first at epoch 2000 (label hour-10) ' "$T/out"
{ cat "$T/hdr"; row; row epoch=2000 kmsg_bad=-; row epoch=3000; } > "$T/f"; watch check "$T/f"; s=$?
grep -q '^ok: *kmsg_bad 0 -> 0, no rise over 2 measured rows ' "$T/out"; g=$?
check 'kmsg_bad 0 -> - -> 0: the - row is skipped, PASS' [ $s = 0 -a $g = 0 ]
{ cat "$T/hdr"; row kmsg_bad=-; row epoch=2000 kmsg_bad=1; row epoch=3000 kmsg_bad=-; } > "$T/f"; watch check "$T/f"; a=$?
a=$a$(last | sed 's/.*| //')
{ cat "$T/hdr"; row; row epoch=2000 kmsg_bad=-; row epoch=3000 kmsg_bad=-; } > "$T/f"; watch check "$T/f"; b=$?
b=$b$(last | sed 's/.*| //')
check 'kmsg_bad measured in one row only (- in all the others): not measured' \
  [ "$a" = '0not measured: kmsg_bad, mem_per_recycle' -a "$b" = '0not measured: kmsg_bad, mem_per_recycle' ]
{ cat "$T/hdr"; row kmsg_bad=-; row epoch=2000 kmsg_bad=1; row epoch=3000 kmsg_bad=2; } > "$T/f"; watch check "$T/f"; s=$?
check 'kmsg_bad - in the first row: measured from the next, 1 -> 2 FAIL' [ $s = 1 -a "$(failed)" = '1 failed: kmsg_bad' ]
{ cat "$T/hdr"; row kmsg_bad=9; row epoch=2000; row epoch=3000; } > "$T/f"; watch check "$T/f" --skip 1; s=$?
check '... a skipped warm-up row does not count' [ $s = 0 ]
{ cat "$T/hdr"; row kmsg_bad=3; row epoch=2000 kmsg_bad=1; row epoch=3000 label=late kmsg_bad=2; } > "$T/f"; watch check "$T/f"; s=$?
grep -q '^FAIL: *kmsg_bad 3 -> 2, rises 1 in total, the first at epoch 3000 (label late) ' "$T/out"; g=$?
check 'kmsg_bad 3 -> 1 -> 2 (two lines left the ring, a new one came): FAIL, the row named' [ $s = 1 -a "$(failed)" = '1 failed: kmsg_bad' -a $g = 0 ]
{ cat "$T/hdr"; row kmsg_bad=3; row epoch=2000 kmsg_bad=1; row epoch=3000 label=late kmsg_bad=2; row epoch=4000 kmsg_bad=4; } > "$T/f"
watch check "$T/f"; s=$?
check '... 3 -> 1 -> 2 -> 4: the total of the rises (3), the first row' grep -q '^FAIL: *kmsg_bad 3 -> 4, rises 3 in total, the first at epoch 3000 (label late) ' "$T/out"
{ cat "$T/hdr"; row kmsg_bad=3; row epoch=2000 kmsg_bad=1; row epoch=3000 kmsg_bad=1; } > "$T/f"; watch check "$T/f"; s=$?
check 'kmsg_bad 3 -> 1 -> 1: a fall is no failure' [ $s = 0 ]

# --only-label: rows taken in the same pool state. B: a healthy host whose last row has one guest more booting
{ cat "$T/hdr"; row label=settled; row epoch=2000 label=boot dm_devs=3 loop_devs=3 mem_avail_kb=6700000
  row epoch=3000 label=settled recycles=1
  row epoch=4000 label=boot recycles=2 dm_devs=3 loop_devs=3 mem_avail_kb=6500000 kmsg_bad=1; } > "$T/b"
watch check "$T/b"; s=$?
check 'B (healthy, last row mid-boot): without --only-label FAIL' \
  [ $s = 1 -a "$(failed)" = '4 failed: mem_avail_kb, dm_devs, loop_devs, kmsg_bad' ]
watch check "$T/b" --only-label settled; s=$?
check '... with --only-label settled: PASS, the two settled rows compared' last | grep -q '^POOL WATCH: PASS | rows 2 | span 2000 s | recycles 0 -> 1 |'
grep -q '^info: *lowest mem_avail_kb 6700000 kB, line 3$' "$T/out"; g=$?; grep -q '^ok: *kmsg_bad 0 -> 0, no rise over 3 measured rows ' "$T/out"; k=$?
check '... lowest mem_avail_kb and highest kmsg_bad from all rows between them, none after' \
  [ $g$k = 00 ]
sed '3s/\t0\t3$/\t1\t3/' "$T/b" > "$T/f"; watch check "$T/f" --only-label settled; s=$?
grep -q 'rises 1 in total, the first at epoch 2000 (label boot) ' "$T/out"; g=$?
check '... a kmsg_bad rise in an unlabelled row between them: FAIL, that row named' \
  [ $s = 1 -a "$(failed)" = '1 failed: kmsg_bad' -a $g = 0 ]
# C: a leaky host (one dm and loop, 400 MB kept over 6 recycles) whose last row has one guest fewer
{ cat "$T/hdr"; row label=settled; row epoch=1500 label=settled recycles=2 mem_avail_kb=7863466
  row epoch=1700 label=settled recycles=4 mem_avail_kb=7726933
  row epoch=2000 label=settled recycles=6 dm_devs=3 loop_devs=3 mem_avail_kb=7590400
  row epoch=3000 label=boot recycles=7 mem_avail_kb=8890400; } > "$T/c"
watch check "$T/c"; a=$?; watch check "$T/c" --only-label settled; b=$?
check 'C (leaky, last row one guest fewer): PASS without --only-label, FAIL with it' [ $a = 0 -a $b = 1 ]
check '... named dm_devs, loop_devs and mem_per_recycle' [ "$(failed)" = '3 failed: dm_devs, loop_devs, mem_per_recycle' ]
# --only-label compares text: a substring, a regex or a number-looking compare would take the dm_devs 9 rows at the end
{ cat "$T/hdr"; row label=settled; row epoch=1500 label=1; row epoch=2000 label=settled; row epoch=2500 label=1
  for l in settled2 un.settled 01 1.0; do row epoch=3000 label=$l dm_devs=9; done; } > "$T/f"
watch check "$T/f" --only-label settled; a=$?$(last | cut -d'|' -f2); watch check "$T/f" --only-label 1; b=$?$(last | cut -d'|' -f2)
check '--only-label settled, and 1: exactly those rows (not settled2, un.settled, 01, 1.0)' [ "$a" = '0 rows 2 ' -a "$b" = '0 rows 2 ' ]
for l in 01 un.settled; do
  watch check "$T/f" --only-label $l; s=$?; check "... --only-label $l: its one row only" refused_with "8 data rows, 1 labelled \"$l\""
done
watch check "$T/flat" --only-label settled; s=$?
check '--only-label with no such rows: unusable (2), with the counts' refused_with '3 data rows, 0 labelled "settled", 0 of them after skipping 0: 2 are needed'
watch check "$T/b" --only-label settled --skip 1; s=$?
check '... --skip counts the labelled rows' refused_with '4 data rows, 2 labelled "settled", 1 of them after skipping 1: 2 are needed'
watch check "$T/flat" --skip 99; s=$?
check '--skip past the end: says both counts' refused_with '3 data rows, 0 after skipping 99: 2 are needed'

# D: mem_avail per recycle, the slow leak under --mem-drop-mb: minus the least-squares slope of the first row of each recycle
{ cat "$T/hdr"; row; row epoch=1500 recycles=4 mem_avail_kb=7836160; row epoch=1700 recycles=8 mem_avail_kb=7672320
  row epoch=2000 recycles=12 mem_avail_kb=7508480; } > "$T/d"; watch check "$T/d"; s=$?
check 'D (40 MB per recycle x 12, under --mem-drop-mb): FAIL, named mem_per_recycle' [ $s = 1 -a "$(failed)" = '1 failed: mem_per_recycle' ]
check '... the line says it (a perfect line: ± 0.0)' grep -qF 'FAIL:  mem_avail per recycle: 40960.0 kB ± 0.0 kB (fit over 4 points, the first compared row of each recycles value; first-vs-last 40960.0 kB (mem_avail_kb 8000000 -> 7508480 over 12 recycles); may be at most 16384 kB' "$T/out"
watch check "$T/d" --mem-per-recycle-mb 40; s=$?
check '... with --mem-per-recycle-mb 40: PASS' [ $s = 0 ]
# E: noise. The first row after each of 8 recycles is flat within 50 MB; a later row of each recycle, 300 MB lower, is no point
{ cat "$T/hdr"; i=0
  for d in 0 50000 -40000 40000 -30000 30000 -20000 20000; do
    row epoch=$((1000 + i * 100)) recycles=$i mem_avail_kb=$((8000000 + d)); row epoch=$((1050 + i * 100)) recycles=$i mem_avail_kb=7700000
    i=$((i + 1))
  done; } > "$T/f"
watch check "$T/f"; s=$?; grep -q '^ok: *mem_avail per recycle: 833\.3 kB ± [0-9]*\.[0-9] kB (fit over 8 points, .*; first-vs-last 42857\.1 kB ' "$T/out"; g=$?
check 'E (noise, first-vs-last 42857 kB per recycle): the fit gives 833.3, PASS' [ $s = 0 -a $g = 0 ]
{ cat "$T/hdr"; for i in 0 1 2 3 4 5 6 7 8 9; do row epoch=$((1000 + i)) recycles=$i mem_avail_kb=$((8000000 - 16384 * i - (i == 5))); done; } > "$T/f"
watch check "$T/f"; s=$?; grep -q '^FAIL: *mem_avail per recycle: 16384\.1 kB ' "$T/out"; g=$?
check 'a fitted 16384.006 kB per recycle: FAIL, printed 16384.1, never equal to its limit' [ $s = 1 -a $g = 0 ]
{ cat "$T/hdr"; for i in 0 1 2 3; do row epoch=$((1000 + i)) recycles=$i mem_avail_kb=$((8000000 + 1024 * i)); done; } > "$T/f"
watch check "$T/f"; s=$?; grep -q '^ok: *mem_avail per recycle: -1024\.0 kB ± 0\.0 kB ' "$T/out"; g=$?
check 'mem_avail rising: a negative per recycle, PASS' [ $s = 0 -a $g = 0 ]
# the slope's standard error by hand: recycles 0 1 2 3 (mean 1.5, Sxx 2.25 + 0.25 + 0.25 + 2.25 = 5), mem_avail_kb
# 8000000 less 0 1000 1000 3000 (mean -1250 from the first; deviations 1250 250 250 -1750: Syy 1562500 + 62500 + 62500 +
# 3062500 = 4750000, Sxy -1875 - 125 + 125 - 2625 = -4500), so b = -4500 / 5 = -900 (900.0 kB per recycle) and
# se = sqrt((4750000 - 900 * 4500) / (4 - 2) / 5) = sqrt(70000) = 264.58
{ cat "$T/hdr"; i=0; for y in 8000000 7999000 7999000 7997000; do row epoch=$((1000 + i)) recycles=$i mem_avail_kb=$y; i=$((i + 1)); done; } > "$T/f"
watch check "$T/f"; s=$?
g=$(grep -c '^ok: *mem_avail per recycle: 900\.0 kB ± 264\.6 kB (fit over 4 points, .*--mem-per-recycle-mb 16; rows of every label: give --only-label for a steadier fit)$' "$T/out")
check 'a fit worked by hand: 900.0 kB ± 264.6 kB; without --only-label the line says rows of every label' [ $s = 0 -a "$g" = 1 ]
check '... a fit that was measured: the last line ends not measured: none' [ "$(last | sed 's/.*| //')" = 'not measured: none' ]
watch check "$T/f" --only-label w; s=$?; g=$(grep -c '^ok: *mem_avail per recycle: 900\.0 kB ± 264\.6 kB (.*--mem-per-recycle-mb 16)$' "$T/out")
check '... with --only-label w: the same fit, no label note' [ $s = 0 -a "$g" = 1 ]
{ cat "$T/hdr"; row; row epoch=2000 mem_avail_kb=7900000; } > "$T/f"; watch check "$T/f"; a=$?
grep -q '^info: *mem_avail per recycle: not measured (1 of the 4 points needed; recycles 0 -> 0)$' "$T/out"; b=$?
rows recycles=- > "$T/f"; watch check "$T/f"; c=$?; grep -q '^info: *mem_avail per recycle: not measured (2 of the 4 points needed; recycles 0 -> -)$' "$T/out"; d=$?
check 'recycles not grown, or -: per recycle not measured, fails nothing' [ "$a$b$c$d" = 0000 ]
watch check "$T/flat" --require mem_per_recycle; s=$?; grep -q '^FAIL: *mem_per_recycle not measured (--require)$' "$T/out"; g=$?
check '... --require mem_per_recycle with 3 recycles values: FAIL, named' [ $s = 1 -a "$(failed)" = '1 failed: mem_per_recycle' -a $g = 0 ]
# recycles falling: a daemon restart reset its count
{ cat "$T/hdr"; row; row epoch=2000 recycles=4; row epoch=3000 label=restart recycles=1; row epoch=4000 recycles=5
  row epoch=4500 recycles=0; row epoch=5000 recycles=6; } > "$T/f"
watch check "$T/f"; s=$?; g=$(grep -c '^warn:' "$T/out")$(grep -c '^warn: *recycles fell from 4 to 1 at epoch 3000 (label restart)' "$T/out")
check 'recycles 0 4 1 5 0 6: one warn: line naming the first fall, no FAIL without --min-recycles' [ $s = 0 -a "$g" = 11 ]
check '... per recycle not measured (5 recycles values, but they fell)' grep -q '^info: *mem_avail per recycle: not measured (recycles fell; recycles 0 -> 6)$' "$T/out"
watch check "$T/f" --min-recycles 1; s=$?
check '... with --min-recycles 1: FAIL, named recycles' [ $s = 1 -a "$(failed)" = '1 failed: recycles' ]

# --require: a named column not measured is a FAIL
watch check "$T/holes" --require cma_free_kb; s=$?; grep -q '^FAIL: *cma_free_kb not measured (--require)$' "$T/out"; g=$?
check '--require cma_free_kb where it is -: FAIL, named, its own line' \
  [ $s = 1 -a "$(failed)" = '2 failed: pid_fds, cma_free_kb' -a $g = 0 ]
{ cat "$T/hdr"; row kmsg_bad=-; row epoch=2000 kmsg_bad=-; } > "$T/f"; watch check "$T/f" --require leases,kmsg_bad; s=$?
check '--require leases,kmsg_bad with kmsg_bad - throughout: FAIL kmsg_bad only' [ $s = 1 -a "$(failed)" = '1 failed: kmsg_bad' ]
watch check "$T/holes" --require cma_free_kb --require pid_rss_kb; s=$?
check '--require given twice: both lists' [ $s = 1 -a "$(failed)" = '3 failed: pid_fds, cma_free_kb, pid_rss_kb' ]
watch check "$T/holes" --require cma_free_kb,cma_free_kb --require cma_free_kb; s=$?
check '--require of one name twice in a list and again in another: counted and printed once' \
  [ $s = 1 -a "$(failed)" = '2 failed: pid_fds, cma_free_kb' -a "$(grep -c 'not measured (--require)$' "$T/out")" = 1 ]
watch check "$T/flat" --require mem_avail_kb,leases; s=$?
check '--require of measured columns: PASS' [ $s = 0 ]
watch check "$T/flat" --require bogus; a=$?; grep -qF "'bogus' is not a list of measured columns (mem_avail_kb, " "$T/err"; b=$?
watch check "$T/flat" --require epoch; c=$?; watch check "$T/flat" --require mem_avail_kb,; d=$?; watch check "$T/flat" --require ''; e=$?
check '--require of an unknown column, epoch, a trailing comma, nothing: each 2, the columns named' [ "$a$b$c$d$e" = 20222 ]

unusable() {	# unusable 'what' 'message it must have' FILE-CONTENT
  printf '%s' "$3" > "$T/f"; watch check "$T/f"; s=$?
  check "check, $1: unusable (2), says '$2'" refused_with "$2"
}
unusable 'no header' 'line 1 is not the header' "$(row; row)"$'\n'
unusable 'an empty file' 'empty' ''
unusable 'one row' '1 data rows, 1 after skipping 0' "$(cat "$T/hdr"; row)"$'\n'
unusable 'a row with a field missing' 'line 3 has 15 fields, not 16' "$(cat "$T/hdr"; row; row | cut -f1-15; row)"$'\n'
unusable 'a word where a number must be' 'line 2: mem_avail_kb "abc" is neither a number nor -' "$(cat "$T/hdr"; row mem_avail_kb=abc; row)"$'\n'
unusable 'an epoch that is -' 'line 3: epoch "-" is not a number' "$(cat "$T/hdr"; row; row epoch=-)"$'\n'
watch check "$T/nothing"; a=$?; watch check; b=$?
check 'check of a file that is not there, and of no file: 2' [ "$a$b" = 22 ]
watch check "$T/flat" --bogus 1; a=$?; watch check "$T/flat" --mem-drop 1; b=$?; watch check "$T/flat" --skip; c=$?
watch check "$T/flat" --skip x; d=$?; watch check "$T/flat" --fd-grow=3; e=$?
check 'check with an unknown option, a shortened one, --skip with no value or a word, --fd-grow=3: each 2' [ "$a$b$c$d$e" = 22222 ]
watch check "$T/flat" --only-label; a=$?; watch check "$T/flat" --only-label=w; b=$?; watch check "$T/flat" --mem-per-recycle 1; c=$?
check 'check --only-label with no value, --only-label=w, --mem-per-recycle (shortened): each 2' [ "$a$b$c" = 222 ]
finish
