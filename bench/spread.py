#!/usr/bin/env python3
"""Spread of the allocs/base overheads over repeated runs of one commit, and the threshold it gives.

usage: spread.py HISTORY [--markdown] [--rss-floor-kb N]

Uses the `ci` records whose tree built and whose harness run finished; they must all be of
one commit and one harness. Prints per benchmark the runs with an overhead (all three labels
ok, as in check.py) and the spread (max/min - 1) of the time and RSS overheads over them,
then, as the last line, "threshold: T" with T = max(0.05, 2 x the largest spread), rounded up
to a whole percent. A benchmark whose median base RSS is under N kB (default 65536, 0 = none;
check.py leaves its RSS out) keeps its RSS spread, marked not checked, but it does not count. Exit 0; 1 with fewer than 5 runs (T is provisional); 2 on no usable runs,
no benchmark with 2 runs, or mixed commits or harnesses.
"""
import argparse, math, statistics, sys
from check import RSS_FLOOR_KB, load, overheads, res, run_failed

MIN_RUNS = 5

def threshold(largest):
    # in whole percent; round() first so 2 x 0.03 + float error stays 6, not 7
    return max(5, math.ceil(round(2 * largest * 100, 9))) / 100

def spr(vs):
    return max(vs) / min(vs) - 1 if len(vs) >= 2 else None

def p(v):
    return "not measured" if v is None else "%.1f%%" % (v * 100)

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("history")
    ap.add_argument("--markdown", action="store_true")
    ap.add_argument("--rss-floor-kb", type=int, default=RSS_FLOOR_KB)
    a = ap.parse_args(argv)

    try:
        recs = load(a.history)
    except OSError as e:
        print("spread.py: cannot read history: %s" % e, file=sys.stderr)
        return 2
    use = [r for r in recs if r.get("setting") == "ci" and r.get("liballocs_build") == "ok"
           and not run_failed(r)]
    if not use:
        print("spread.py: no usable records in %s" % a.history, file=sys.stderr)
        return 2
    # a spread across commits or harnesses is not noise
    for what, key in (("commit", lambda r: str(r.get("commit"))),
                      ("harness", lambda r: str(r.get("harness", "")))):
        vals = sorted({key(r) for r in use})
        if len(vals) > 1:
            print("spread.py: records of more than one %s: %s" % (what, ", ".join(vals)),
                  file=sys.stderr)
            return 2

    rows, largest = [], {}
    for b in sorted({b for r in use for b in r["benchmarks"]}):
        ts, ms = [], []
        for r in use:
            t, m = overheads(r, b)
            if t is not None and m is not None:
                ts.append(t); ms.append(m)
        # an allocs time or rss of 0 has no spread (max/min would divide by it)
        if min(ts + ms, default=1) <= 0:
            print("spread.py: %s: zero allocs time or rss in a run: not measured" % b,
                  file=sys.stderr)
            st = sm = None
        else:
            st, sm = spr(ts), spr(ms)
        ks = [k for k in (res(r, b, "base").get("rss_kb") for r in use)
              if isinstance(k, (int, float))]
        small = bool(ks) and statistics.median(ks) < a.rss_floor_kb
        if st is not None:
            largest[b] = st if small else max(st, sm)
        rows.append((b, str(len(ts)), p(st), p(sm) + (", not checked (small)" if small else "")))

    head = ("benchmark", "runs", "time spread", "RSS spread")
    if a.markdown:
        print("| %s |\n|---|---|---|---|" % " | ".join(head))
        for row in rows:
            print("| %s |" % " | ".join(row))
    else:
        for row in [head] + rows:
            print("%-16s %4s %12s %12s" % row)
    if not largest:
        print("spread.py: no benchmark has an overhead in 2 runs or more", file=sys.stderr)
        return 2
    if len(largest) >= 3:
        med = statistics.median(largest.values())
        for b, s in sorted(largest.items()):
            if s > 3 * med:
                print("%s is far noisier than the rest (%s vs median %s): consider leaving it"
                      " out of the red check rather than raising the threshold for all"
                      % (b, p(s), p(med)))
    t = "threshold: %.2f" % threshold(max(largest.values()))
    if len(use) < MIN_RUNS:
        print("%s (provisional: only %d runs)" % (t, len(use)))
        return 1
    print(t)
    return 0

if __name__ == "__main__":
    sys.exit(main())
