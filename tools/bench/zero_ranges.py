# SPDX-License-Identifier: GPL-2.0-only
"""zero_ranges.py <memfile> [guard_mib=128] > ranges.txt : the list for the patched Firecracker (fc-zero-overlay.patch,
env FC_ZERO_RANGES). Scans the snapshot memory file in 2 MiB blocks; a block is listed when it is all zero AND every block
within guard_mib on each side is all zero too (a band of file-backed 4 KiB memory stays around non-zero data, so the
guest's ~idle writes next to its working set keep 4 KiB copy-on-write). Contiguous blocks are merged. stdout: "<offset>
<length>" per line (bytes) after a "# fc-zero-ranges size=.. mtime_ns=.. ctime_ns=.. ino=.." header that binds the list
to this memory file (fc-zero-guard.patch refuses a list whose header does not match the file); stderr: one JSON line (blocks, zero, listed MiB, seconds). Run on a stable, read-only snapshot."""
import json, os, sys, time
B = 2 << 20
f, guard = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 128
g = guard * (1 << 20) // B; Z = bytes(B); t0 = time.time()
bind = lambda st: f"size={st.st_size} mtime_ns={st.st_mtime_ns} ctime_ns={st.st_ctime_ns} ino={st.st_ino}"
st0 = os.stat(f); size = st0.st_size; n = size // B; nz = bytearray(n)  # 1 = block has data
with open(f, "rb", buffering=0) as fh:
    for i in range(n):
        if fh.readinto(buf := bytearray(B)) != B or buf != Z: nz[i] = 1
if bind(os.stat(f)) != bind(st0): sys.exit(f"{f} changed during the scan; no list written")
# blocks within g of any non-zero block are not listed
near = bytearray(n); last = -10**12
for i in range(n):
    if nz[i]: last = i
    if i - last <= g: near[i] = 1
last = 10**12
for i in range(n - 1, -1, -1):
    if nz[i]: last = i
    if last - i <= g: near[i] = 1
out, i, listed = [], 0, 0
while i < n:
    if not near[i]:
        j = i
        while j < n and not near[j]: j += 1
        out.append((i * B, (j - i) * B)); listed += j - i; i = j
    else: i += 1
sys.stdout.write(f"# fc-zero-ranges {bind(st0)}\n")
sys.stdout.write("".join(f"{o} {l}\n" for o, l in out))
print(json.dumps({"memfile": f, "size_MiB": size >> 20, "blocks": n, "nonzero_blocks": sum(nz), "zero_blocks": n - sum(nz),
                  "guard_mib": guard, "listed_MiB": listed * 2, "ranges": len(out), "secs": round(time.time() - t0, 1)}), file=sys.stderr)
