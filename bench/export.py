#!/usr/bin/env python3
"""Turn the bench history (JSON lines) into the dashboard's per-project data file.
Usage: export.py HISTORY OUT.json"""
import json, os, sys, tempfile

PROJECT = "liballocs"
METRICS = {"time_overhead": "x", "rss_overhead": "x"}
NOTE = "SPEC CPU2017 estimates; not official SPEC results."
# (metric, field, numerator, denominator), in output order
VARIANTS = [("time_overhead", "time_s", "cil", "base"),
            ("time_overhead", "time_s", "allocs", "cil"),
            ("time_overhead", "time_s", "allocs", "base"),
            ("rss_overhead", "rss_kb", "allocs", "base")]


def warn(msg):
    print("export.py: " + msg, file=sys.stderr)


def read_records(path):
    try:
        f = open(path, encoding="utf-8", errors="replace")    # a bad byte: a bad line
    except FileNotFoundError:
        warn("no history file %s; exporting empty history" % path)
        return []
    recs = []
    with f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except ValueError:
                warn("line %d: invalid JSON, skipped" % n)
                continue
            if not isinstance(r, dict) or not isinstance(r.get("benchmarks"), dict):
                warn("line %d: no benchmarks, skipped" % n)
                continue
            recs.append(r)
    return recs


def point(rec, bm, field, num, den):
    p = {"date": rec["date"], "commit": str(rec.get("commit", ""))[:7],
         "value": None, "status": "ok"}
    if rec.get("liballocs_build") == "failed" or bm is None:
        p["status"] = "build-failed"
        return p
    a, b = bm.get(num) or {}, bm.get(den) or {}
    # non-ok status of the numerator, else of the denominator
    for lab in (a, b):
        st = lab.get("status", "build-failed")
        if st != "ok":
            p["status"] = st
            return p
    try:
        p["value"] = round(a[field] / b[field], 4)
    except (KeyError, TypeError, ZeroDivisionError):
        p["status"] = "run-failed"
    return p


def build(recs):
    # an unfinished harness run is not a measurement (no harness_run: finished)
    recs = [r for r in recs if r.get("scheduled") is True and r.get("setting") == "ci"
            and r.get("harness_run", "ok") != "failed"]
    seen = set()
    pts = {}  # (benchmark, variant index) -> points
    for r in recs:
        names = set(r["benchmarks"])
        if r.get("liballocs_build") == "failed" and not names:
            names = seen  # nothing built: fail every benchmark seen so far
        seen = seen | names
        for b in names:
            for i, (_, field, num, den) in enumerate(VARIANTS):
                pts.setdefault((b, i), []).append(
                    point(r, r["benchmarks"].get(b), field, num, den))
    series = [{"benchmark": b, "metric": VARIANTS[i][0],
               "variant": VARIANTS[i][2] + "/" + VARIANTS[i][3], "points": pts[(b, i)]}
              for b, i in sorted(pts)]
    return {"project": PROJECT, "updated": recs[-1]["date"] if recs else None,
            "metrics": METRICS, "series": series, "note": NOTE}


def write_atomic(path, data):
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".export-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        um = os.umask(0)
        os.umask(um)
        os.chmod(tmp, 0o644 & ~um)  # mkstemp makes 0600; the web side must read it
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def main(argv):
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    write_atomic(argv[1], build(read_records(argv[0])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
