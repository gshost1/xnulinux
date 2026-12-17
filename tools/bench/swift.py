# SPDX-License-Identifier: GPL-2.0-only
"""Summarize three paired Swift build repetitions. Invalid samples never pass.

swift.py <folder> <prefix>: H/T/C against the paired build thresholds; exit 0 PASS, 1 a line OVER.
K arms, only when any <prefix>{K0,KZ,CC}<i>.jsonl exists (none: the H/T/C behaviour above, unchanged):
  K0 = stock Firecracker child of a huge=never copy of T<i> (small pages), KZ = the same copy with the zero-guard
  overlay, CC = M6's C again from T<i> in the K batch (the same-batch anchor). Per build ordinal, median real_s:
  K/T = (K/CC) x (C/T from the M6 batch), K/H likewise; the direct cross-batch K/T, K/H and CC/C are diagnostics.
  Lines as C: vs T +25 % first build / +15 % second, vs H +35 % / +20 %. A declared UNDECIDED band of BAND points
  around each line (set 2026-12-15 before any K result): at most line - BAND PASS, over line + BAND OVER,
  between UNDECIDED. Exit: an H/T/C line OVER 1 (first); else K: all PASS 0, any UNDECIDED 3, any OVER 4, a missing or
  invalid K file 5. host_wall_s rows are diagnostics.
"""
import json
import math
import statistics
import sys
from pathlib import Path

BAND = 5
K_ARMS = ("K0", "KZ", "CC")
LIMITS = {"T": (25, 15), "H": (35, 20)}


def read_pair(path, name):
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    if len(rows) != 2:
        raise ValueError(f"{path}: expected two builds")
    for i, row in enumerate(rows, 1):
        if (row["setup"], row["kind"], row["run"], row["of"], row["rc"]) != (name, "sap", i, 2, 0):
            raise ValueError(f"{path}: invalid build {i}")
        for field in ("real_s", "host_wall_s"):
            v = row[field]
            if not math.isfinite(v) or v <= 0:
                raise ValueError(f"{path}: invalid {field}")
    return rows


def read_kinds(folder, prefix, kinds):
    return {kind: [read_pair(folder / f"{prefix}{kind}{i}.jsonl", f"{prefix}{kind}{i}")
                   for i in range(1, 4)] for kind in kinds}


def medians(pairs, field, build):
    times = {k: [row[build - 1][field] for row in rows] for k, rows in pairs.items()}
    return times, {k: statistics.median(v) for k, v in times.items()}


def judge(folder, prefix):
    pairs = read_kinds(folder, prefix, "HTC")
    verdict = True
    for field in ("real_s", "host_wall_s"):
        for build in (1, 2):
            times, med = medians(pairs, field, build)
            print(json.dumps(dict(metric=field, build=build, samples=times, median=med)))
            for a, b, limit in (("T", "H", 15), ("C", "T", 25 if build == 1 else 15),
                                ("C", "H", 35 if build == 1 else 20)):
                ok = med[a] * 100 <= med[b] * (100 + limit) + 1e-9
                if field == "real_s":
                    verdict &= ok
                print(f"{field} #{build} {a}/{b} {(med[a]/med[b]-1)*100:+.3f}% limit +{limit}% "
                      f"{'PASS' if ok else 'OVER'}" + (" (diagnostic)" if field == "host_wall_s" else ""))
    return verdict


def k_present(folder, prefix):
    return any((folder / f"{prefix}{k}{i}.jsonl").exists() for k in K_ARMS for i in range(1, 4))


def banded(pct, limit):
    if pct <= limit - BAND + 1e-9:
        return "PASS"
    if pct > limit + BAND + 1e-9:
        return "OVER"
    return "UNDECIDED"


def judge_k(folder, prefix):
    """K0 / KZ verdicts ({arm: PASS|UNDECIDED|OVER}) from the same-batch chain; raises on a missing or bad file."""
    pairs = read_kinds(folder, prefix, "HTC")
    pairs.update(read_kinds(folder, prefix, K_ARMS))
    rank = {"PASS": 0, "UNDECIDED": 1, "OVER": 2}
    verdict = {"K0": "PASS", "KZ": "PASS"}
    print(f"K arms: K/T = (K/CC) x (C/T), K/H = (K/CC) x (C/H); UNDECIDED band +-{BAND} points around each line")
    for field in ("real_s", "host_wall_s"):
        diag = " (diagnostic)" if field == "host_wall_s" else ""
        for build in (1, 2):
            times, med = medians(pairs, field, build)
            print(json.dumps(dict(metric=field, build=build, arms="K", samples={k: times[k] for k in K_ARMS},
                                  median=med)))
            print(f"{field} #{build} CC/C {(med['CC']/med['C']-1)*100:+.3f}% (batch drift, diagnostic)")
            for arm in ("K0", "KZ"):
                same = med[arm] / med["CC"]
                print(f"{field} #{build} {arm}/CC {(same-1)*100:+.3f}% (same batch){diag}")
                for ref, lines in LIMITS.items():
                    limit = lines[build - 1]
                    pct = (same * med["C"] / med[ref] - 1) * 100
                    v = banded(pct, limit)
                    if field == "real_s" and rank[v] > rank[verdict[arm]]:
                        verdict[arm] = v
                    print(f"{field} #{build} {arm}/{ref} {pct:+.3f}% ({arm}/CC x C/{ref}) limit +{limit}% "
                          f"band {limit - BAND}..{limit + BAND} " + (v if not diag else f"{v}{diag}"))
                    print(f"{field} #{build} {arm}/{ref} direct {(med[arm]/med[ref]-1)*100:+.3f}% "
                          f"(cross-batch, diagnostic)")
    return verdict


def main(argv):
    folder, prefix = Path(argv[1]), argv[2]
    ok = judge(folder, prefix)
    if not k_present(folder, prefix):
        return 0 if ok else 1
    try:
        kv = judge_k(folder, prefix)
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(f"K INVALID: {e}")
        print(json.dumps(dict(k_verdict=None, invalid=str(e), band_points=BAND)))
        return 1 if not ok else 5
    print(json.dumps(dict(k_verdict=kv, band_points=BAND)))
    if not ok:
        return 1
    return 4 if "OVER" in kv.values() else 3 if "UNDECIDED" in kv.values() else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
