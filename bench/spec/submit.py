#!/usr/bin/env python3
# runcpu's submit command: run one benchmark command pinned to $BENCH_CORE
# (a taskset -c list; under liballocs for label allocs), then append
#   <benchmark> <label> <maxrss_kb> <exit_status>
# to $BENCH_OUT/rss/rss.txt. <benchmark> is the NNN.name_r in the cwd
# (runcpu's run dir). Exits with the command's status. Prints nothing:
# runcpu redirects our output into the benchmark's.
# usage: submit.py <label> <command...>

import os, re, resource, subprocess, sys

def cpus(spec):
    # taskset -c syntax: 3 or 2,5 or 4-7
    s = set()
    for part in spec.split(","):
        lo, _, hi = part.partition("-")
        s.update(range(int(lo), int(hi or lo) + 1))
    return s

def main(argv):
    if len(argv) < 3:
        sys.stderr.write("usage: %s <label> <command...>\n" % argv[0])
        return 2
    label, cmd = argv[1], argv[2:]
    out = os.environ["BENCH_OUT"]
    env = dict(os.environ)
    if label == "allocs":
        env["LD_PRELOAD"] = os.environ["BENCH_TREE"] + "/lib/liballocs_preload.so"
        env["META_BASE"] = out + "/meta"
    bench = next((c for c in reversed(os.getcwd().split("/"))
                  if re.fullmatch(r"\d{3}\.\w+", c)), "unknown")
    # pin ourselves, not via taskset: under LD_PRELOAD taskset would start
    # liballocs too, before exec'ing the command
    os.sched_setaffinity(0, cpus(os.environ.get("BENCH_CORE", "5")))
    try:
        status = subprocess.call(cmd, env=env)
    except OSError:
        status = 127            # as the shell says it, and still recorded
    if status < 0:
        status = 128 - status   # killed by a signal, as the shell says it
    # ru_maxrss covers every child (and grandchild) waited for
    kb = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    line = "%s %s %d %d\n" % (bench, label, kb, status)
    # one write on O_APPEND, so lines stay whole and in order
    fd = os.open(out + "/rss/rss.txt", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)
    return status

if __name__ == "__main__":
    sys.exit(main(sys.argv))
