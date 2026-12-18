#!/usr/bin/env python3
"""Turn one run.sh output directory into a run record (one JSON line).

usage: collect.py --out-dir D --repo R --ref F --commit SHA --setting S
                  --core N [--harness H] [--dispatch] [--tree-build-failed] [--run-failed]
                  [--append HISTORY]

Reads runcpu's <out-dir>/result/*.csv (any number per label; the label is
taken from the runcpu command each CSV records) and <out-dir>/rss/rss.txt
(lines "<benchmark> <label> <maxrss_kb> <exit_status>", in run order).
runcpu's CSV leaves a run that failed (RE, VE, ...) as an empty row, so
each run's error codes are also read from its log, CPU2017.<run>.log.
harness_run is "failed" with --run-failed (run.sh exited non-zero) or when a
label left no CSVs: such a record is not a measurement.
The record goes to stdout only without --append: the job log is public, and
SPEC's fair use rule forbids unlabelled run times there.
"""

import argparse
import csv
import datetime
import glob
import json
import os
import re
import shlex
import statistics
import sys

LABELS = ("base", "cil", "allocs")
# run.sh's default benchmarks, for a run that left no CSVs
DEFAULT_BENCHMARKS = ("500.perlbench_r", "502.gcc_r", "505.mcf_r", "525.x264_r",
                      "557.xz_r", "519.lbm_r", "538.imagick_r", "544.nab_r")
BENCH_RE = re.compile(r"^\d{3}\.\w+$")


def warn(msg):
    print("collect.py: warning: " + msg, file=sys.stderr)


def option(args, name):
    for i, a in enumerate(args):
        if a.startswith(name + "="):
            return a[len(name) + 1:]
        if a == name and i + 1 < len(args):
            return args[i + 1]
    return None


def parse_csv(path):
    """-> (label, requested benchmarks, iterations or None, run number or None,
    {benchmark: [(status, time_s)]}, number of runs runcpu dropped)"""
    with open(path, newline="", errors="replace") as f:
        rows = list(csv.reader(f))
    label, requested, iterations, run, results = None, [], None, None, {}
    dropped = 0
    for row in rows:
        if len(row) >= 2 and row[0] == "runcpu command:":
            args = shlex.split(row[1])
            label = option(args, "--label")
            n = option(args, "--iterations")
            iterations = int(n) if n and n.isdigit() else None
            requested = [a for a in args if BENCH_RE.match(a)]
        elif len(row) >= 2 and row[0] == "Run number:":
            run = row[1].strip()
    ret = lambda: (label, requested, iterations, run, results, dropped)
    try:
        start = rows.index(["Full Results Table"])
    except ValueError:
        warn("%s: no \"Full Results Table\"; ignoring it" % path)
        return ret()
    i = start + 1
    while i < len(rows) and not any(rows[i]):
        i += 1
    if i == len(rows):
        warn("%s: empty \"Full Results Table\"; ignoring it" % path)
        return ret()
    head = rows[i]
    try:
        bcol = head.index("Benchmark")
        tcol = next(j for j, h in enumerate(head)
                    if re.match(r"^(Est\. )?Base Run Time$", h))
        scol = head.index("Base Status")
    except (ValueError, StopIteration):
        warn("%s: unexpected \"Full Results Table\" header; ignoring it" % path)
        return ret()
    for row in rows[i + 1:]:
        if not any(row):
            break
        row = row + [""] * (len(head) - len(row))
        bench, status = row[bcol], row[scol].strip()
        if status in ("", "NR"):    # not run, or a run runcpu dropped
            dropped += status == ""
            continue
        try:
            t = float(row[tcol])
        except ValueError:
            t = None
        results.setdefault(bench, []).append((status, t))
    return ret()


def parse_log(path):
    """-> {benchmark: [error code, ...]} from runcpu's per-run log"""
    codes = {}
    try:
        f = open(path, errors="replace")
    except FileNotFoundError:
        return codes
    with f:
        for line in f:
            m = re.match(r"^ Error (\S+) \S+ \S+ .*errorcode=(\S+)", line)
            if m:
                codes.setdefault(m.group(1), []).append(m.group(2))
    return codes


def parse_rss(path):
    """-> {(benchmark, label): [maxrss_kb, ...]} in file order"""
    rss = {}
    if not os.path.exists(path):
        return rss
    with open(path) as f:
        for n, line in enumerate(f, 1):
            w = line.split()
            if not w:
                continue
            try:
                rss.setdefault((w[0], w[1]), []).append(int(w[2]))
            except (IndexError, ValueError):
                warn("%s:%d: malformed line ignored" % (path, n))
    return rss


def median(xs):
    m = statistics.median(xs)
    return int(m) if isinstance(m, float) and m.is_integer() and \
        all(isinstance(x, int) for x in xs) else m


def status_of(results, errors, iterations):
    # runcpu's codes: S ok, CE compile error, VE miscompare, NR not run;
    # RE, TE, PE, EE (run, timing, meter, environment errors) and anything
    # else mean the run failed, as do fewer ok iterations than asked for
    codes = [s for s, _ in results] + errors
    if "CE" in codes:
        return "build-failed"
    if "VE" in codes:
        return "validate-failed"
    if not codes or any(s != "S" for s in codes) or \
            any(t is None for _, t in results) or \
            (iterations is not None and len(codes) < iterations):
        return "run-failed"
    return "ok"


def rss_of(bench, label, lines, iterations):
    if not lines:
        return None
    if len(lines) < iterations:
        warn("%s %s: %d rss lines for %d iterations; using the overall max "
             "for each (check rss.txt for missing commands)"
             % (bench, label, len(lines), iterations))
        return max(lines)
    # lines beyond a whole number per iteration come first, from one-off
    # setup commands
    extra = len(lines) % iterations
    if extra:
        print("note: %s %s: ignoring %d setup rss line(s)" % (bench, label, extra),
              file=sys.stderr)
        lines = lines[extra:]
    n = len(lines) // iterations
    return median([max(lines[i * n:(i + 1) * n]) for i in range(iterations)])


def collect(out_dir, tree_build_failed):
    """-> ({benchmark: {label: result}}, labels that left no CSVs)"""
    by_label = {l: {} for l in LABELS}
    errors = {l: {} for l in LABELS}
    iterations = {l: None for l in LABELS}
    requested = set()
    logs, missing, seen = set(), set(), set()
    found = sorted(glob.glob(os.path.join(out_dir, "result", "*.csv")))
    for path in found:
        label, req, n, run, results, dropped = parse_csv(path)
        if label not in LABELS:
            warn("%s: label %r is not one of %s; ignoring it"
                 % (path, label, ", ".join(LABELS)))
            continue
        requested.update(req)
        seen.add(label)
        iterations[label] = n
        for bench, res in results.items():
            by_label[label].setdefault(bench, []).extend(res)
            requested.add(bench)
        # intrate and fprate CSVs of one run share its log
        log = os.path.join(os.path.dirname(path), "%s.%s.log"
                           % (os.path.basename(path).split(".")[0], run))
        if run and log not in logs:
            logs.add(log)
            for bench, codes in parse_log(log).items():
                errors[label].setdefault(bench, []).extend(codes)
        if dropped and (not run or not os.path.exists(log)) and log not in missing:
            missing.add(log)
            warn("%s: %d failed run(s) but no log %s: recording them as "
                 "run-failed, not telling a miscompare (VE) from a crash (keep "
                 "runcpu's logs in result/)" % (path, dropped, log))
    if not found and not tree_build_failed:
        warn("no runcpu CSVs under %s: recording every benchmark as "
             "run-failed (did run.sh run? pass --tree-build-failed if the "
             "tree did not build)" % os.path.join(out_dir, "result"))
    absent = [] if tree_build_failed else [l for l in LABELS if l not in seen]
    if found and absent:
        warn("no runcpu CSVs for %s: recording the harness run as failed (did "
             "run.sh stop early?)" % ", ".join(absent))
    benches = sorted(requested) or list(DEFAULT_BENCHMARKS)
    rss = parse_rss(os.path.join(out_dir, "rss", "rss.txt"))
    out = {}
    for bench in benches:
        out[bench] = {}
        for label in LABELS:
            res = by_label[label].get(bench, [])
            status = "build-failed" if tree_build_failed else \
                status_of(res, errors[label].get(bench, []), iterations[label])
            t = r = None
            if status == "ok":
                t = median([x for _, x in res])
                r = rss_of(bench, label, rss.get((bench, label)), len(res))
            out[bench][label] = {"status": status, "time_s": t, "rss_kb": r}
    return out, absent


def main():
    p = argparse.ArgumentParser(description="Collect one SPEC run into a run record.")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--ref", required=True)
    p.add_argument("--commit", required=True)
    p.add_argument("--setting", required=True)
    p.add_argument("--core", required=True, type=int)
    p.add_argument("--harness", default="")
    p.add_argument("--dispatch", action="store_true")
    p.add_argument("--tree-build-failed", action="store_true")
    p.add_argument("--run-failed", action="store_true", help="run.sh exited non-zero")
    p.add_argument("--append", metavar="HISTORY")
    a = p.parse_args()

    benchmarks, absent = collect(a.out_dir, a.tree_build_failed)
    with open("/proc/loadavg") as f:
        loadavg = float(f.read().split()[0])
    rec = {
        "schema": 1,
        "project": "liballocs",
        "date": datetime.datetime.now(datetime.timezone.utc)
                .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": a.repo,
        "ref": a.ref,
        "commit": a.commit,
        "scheduled": not a.dispatch,
        "setting": a.setting,
        "core": a.core,
        "harness": a.harness,
        "loadavg": loadavg,
        "liballocs_build": "failed" if a.tree_build_failed else "ok",
        "harness_run": "not-run" if a.tree_build_failed else
                       "failed" if a.run_failed or absent else "ok",
        "benchmarks": benchmarks,
    }
    line = json.dumps(rec) + "\n"
    if a.append:
        # one write to an O_APPEND file: the line lands whole or not at all;
        # after an unterminated line (a killed writer) it starts a new one
        data = line.encode()
        fd = os.open(a.append, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                data = b"\n" + data
            if os.write(fd, data) != len(data):
                sys.exit("collect.py: short write to " + a.append)
        finally:
            os.close(fd)
    else:
        sys.stdout.write(line)


if __name__ == "__main__":
    main()
