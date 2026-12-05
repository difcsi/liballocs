#!/usr/bin/env python3
"""Has this exact run (repo, ref, commit, setting, harness) been recorded already?

usage: unchanged.py HISTORY --repo R --ref F --commit SHA --setting S --harness H
       unchanged.py --resolve REF < git-ls-remote-output

The first prints "unchanged since <date> (<sha7>)" and exits 0 when HISTORY holds a
matching record, else "changed: <reason>" and exits 1. The second prints the commit
REF names in `git ls-remote` output (a branch before a tag; a 40-hex REF is itself).
"""
import argparse, json, re, sys

def load(path):
    recs = []
    try:
        f = open(path)
    except FileNotFoundError:
        return None
    with f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                r = json.loads(line)
                if not isinstance(r, dict):
                    raise ValueError("not an object")
            except ValueError as e:
                print("unchanged.py: line %d skipped (%s)" % (n, e), file=sys.stderr)
                continue
            recs.append(r)
    return recs

def verdict(recs, repo, ref, commit, setting, harness):
    """-> (unchanged?, line)"""
    if recs is None:
        return False, "changed: no history"
    same = [r for r in recs if r.get("repo") == repo and r.get("ref") == ref
            and r.get("setting") == setting]
    if not same:
        return False, "changed: no earlier run of %s %s at %s" % (repo, ref, setting)
    hit = [r for r in same if r.get("commit") == commit and r.get("harness", "") == harness]
    if hit:
        return True, "unchanged since %s (%s)" % (hit[-1].get("date"), commit[:7])
    last = same[-1]
    if last.get("commit") != commit:
        return False, "changed: commit %s -> %s" % (str(last.get("commit"))[:7], commit[:7])
    return False, "changed: harness changed"

def resolve(ref, ls_remote):
    """-> the commit ref names in `git ls-remote` output, or None"""
    if re.fullmatch(r"[0-9a-fA-F]{40}", ref):
        return ref.lower()
    refs = {}
    for line in ls_remote.splitlines():
        w = line.split("\t")
        if len(w) == 2:
            refs[w[1]] = w[0]
    for name in ("refs/heads/" + ref, "refs/tags/%s^{}" % ref, "refs/tags/" + ref):
        if name in refs:
            return refs[name]
    return None

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("history", nargs="?")
    ap.add_argument("--resolve", metavar="REF")
    for o in ("--repo", "--ref", "--commit", "--setting", "--harness"):
        ap.add_argument(o)
    a = ap.parse_args(argv)
    if a.resolve is not None:
        sha = resolve(a.resolve, sys.stdin.read())
        if sha is None:
            print("unchanged.py: no branch or tag %s" % a.resolve, file=sys.stderr)
            return 1
        print(sha)
        return 0
    if a.history is None or None in (a.repo, a.ref, a.commit, a.setting, a.harness):
        ap.error("HISTORY and --repo, --ref, --commit, --setting, --harness are required")
    same, line = verdict(load(a.history), a.repo, a.ref, a.commit, a.setting, a.harness)
    print(line)
    return 0 if same else 1

if __name__ == "__main__":
    sys.exit(main())
