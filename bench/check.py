#!/usr/bin/env python3
"""Compare the newest spec run in a JSON-lines history with a baseline of recent runs."""
import argparse, json, os, statistics, sys

LABELS = ("base", "cil", "allocs")
# rss is checked only where base peak rss is at least this: a few MB of liballocs start-up
# memory move a small footprint by far more than any threshold
RSS_FLOOR_KB = 65536
# the summary is public: SPEC's fair use rule wants estimates marked and the trademark named
NOTE = ("Ratios from non-reportable runs: SPEC CPU® 2017 estimates, not official SPEC results. "
        "SPEC® and SPEC CPU® are registered trademarks of the Standard Performance "
        "Evaluation Corporation; see www.spec.org/cpu2017/.")

def load(path):
    recs = []
    # a broken byte must not hide the whole history: that line just fails to parse
    with open(path, encoding="utf-8", errors="replace") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                r = json.loads(line)
                if not isinstance(r, dict) or not isinstance(r.get("benchmarks"), dict):
                    raise ValueError("no benchmarks")
            except ValueError as e:
                print("check.py: line %d skipped (%s)" % (n, e), file=sys.stderr)
                continue
            recs.append(r)
    return recs

def res(r, b, l):
    return ((r["benchmarks"].get(b) or {}).get(l)) or {}

def all_ok(r, b):
    return all(res(r, b, l).get("status") == "ok" for l in LABELS)

def ratio(num, den):
    if not isinstance(num, (int, float)) or not isinstance(den, (int, float)) or den <= 0:
        return None
    return num / den

def tratio(r, b, a, c):
    return ratio(res(r, b, a).get("time_s"), res(r, b, c).get("time_s"))

def overheads(r, b):
    # (time, rss) allocs/base, None unless all three labels are ok
    if not all_ok(r, b):
        return None, None
    return (tratio(r, b, "allocs", "base"),
            ratio(res(r, b, "allocs").get("rss_kb"), res(r, b, "base").get("rss_kb")))

def small(r, b, floor):
    k = res(r, b, "base").get("rss_kb")
    return isinstance(k, (int, float)) and k < floor

def x(v):
    return "–" if v is None else "%.2fx" % v

def pct(new, base):
    return "–" if new is None or base is None else "%+.1f%%" % ((new / base - 1) * 100)

def sched_ci(r):
    return r.get("scheduled") is True and r.get("setting") == "ci"

def run_failed(r):
    # run.sh did not finish (records without harness_run did)
    return r.get("harness_run", "ok") == "failed"

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("history")
    ap.add_argument("--threshold", type=float, default=0.05)
    ap.add_argument("--window", type=int, default=5)
    ap.add_argument("--alert", action="store_true")
    ap.add_argument("--summary")
    ap.add_argument("--rss-floor-kb", type=int, default=RSS_FLOOR_KB)
    a = ap.parse_args(argv)

    try:
        recs = load(a.history)
    except OSError as e:
        print("check.py: cannot read history: %s" % e, file=sys.stderr)
        return 2
    if not recs:
        print("check.py: no usable records in %s" % a.history, file=sys.stderr)
        return 2
    new, earlier = recs[-1], recs[:-1]
    # scheduled ci runs that built and finished; newly broken is against the last of them
    qual = [r for r in earlier if sched_ci(r) and not run_failed(r)
            and r.get("liballocs_build") == "ok"]
    prev = qual[-1] if qual else None
    # time and rss only against the same harness (no harness field: its own group)
    harness = new.get("harness", "")
    same = [r for r in qual if r.get("harness", "") == harness]
    base_recs = same[-a.window:]
    warming = len(base_recs) < a.window
    changed = warming and len(same) < len(qual)

    # build failed, harness run failed and newly broken are red during warm-up too
    red, rows = [], []
    if new.get("liballocs_build") == "failed":
        red.append("liballocs build failed")
    if run_failed(new):
        red.append("harness run failed")
    gone = {b for b in (prev["benchmarks"] if prev else ()) if b not in new["benchmarks"] and all_ok(prev, b)}
    for b in sorted(set(new["benchmarks"]) | gone):
        t, m = overheads(new, b)
        bt, bm = [], []
        for r in base_recs:
            rt, rm = overheads(r, b)
            if rt is not None and rm is not None:
                bt.append(rt); bm.append(rm)
        mt = statistics.median(bt) if bt else None
        mm = statistics.median(bm) if bm else None
        if not warming and mt is not None and t is not None and t > mt * (1 + a.threshold):
            red.append("%s: time regression %s vs baseline %s" % (b, x(t), x(mt)))
        sm = m is not None and small(new, b, a.rss_floor_kb)
        if not warming and not sm and mm is not None and m is not None and m > mm * (1 + a.threshold):
            red.append("%s: rss regression %s vs baseline %s" % (b, x(m), x(mm)))
        if prev is not None and not run_failed(new) and all_ok(prev, b) and not all_ok(new, b):
            red.append("%s: newly broken" % b)
        bad = ["missing"] if b in gone else \
              ["%s: %s" % (l, res(new, b, l).get("status", "missing"))
               for l in LABELS if res(new, b, l).get("status") != "ok"]
        rows.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            b, x(tratio(new, b, "cil", "base")), x(tratio(new, b, "allocs", "cil")),
            x(t), x(m), ", ".join(bad) or "ok", pct(t, mt),
            "not checked (small)" if sm else pct(m, mm)))

    out = ["**repo** %s · **ref** %s · **commit** %s · **date** %s · **setting** %s · **core** %s · **loadavg** %s"
           % (new.get("repo"), new.get("ref"), str(new.get("commit"))[:7], new.get("date"),
              new.get("setting"), new.get("core"), new.get("loadavg")), "",
           "| benchmark | cil/base | allocs/cil | allocs/base | rss allocs/base | status | Δ time vs baseline | Δ rss vs baseline |",
           "|---|---|---|---|---|---|---|---|"] + rows + [""]
    informational = not sched_ci(new)
    fail = bool(red) and not informational
    if informational:
        out.append("not a scheduled ci run: informational")
    if warming:
        out.append("warming up%s (%d/%d): no time or rss check yet"
                   % (" after a harness change" if changed else "", len(base_recs), a.window))
    for line in red:
        out.append("- " + line)
    if fail and not a.alert:
        out.append("would fail (%d)" % len(red))
    elif fail:
        out.append("FAIL (%d)" % len(red))
    elif not red:
        out.append("no regressions")
    out += ["", NOTE]
    text = "\n".join(out) + "\n"
    if a.summary:
        with open(a.summary, "a") as f:
            f.write(text)
    else:
        sys.stdout.write(text)
    return 1 if fail and a.alert else 0

if __name__ == "__main__":
    sys.exit(main())
