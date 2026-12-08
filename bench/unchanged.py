#!/usr/bin/env python3
"""Has this exact run (repo, ref, commit, setting, harness) been recorded already?

usage: unchanged.py HISTORY --repo R --ref F --commit SHA --setting S --harness H [--scheduled]
       unchanged.py --validate --repo=R --ref=F
       unchanged.py --resolve REF < git-ls-remote-output

The first prints "unchanged since <date> (<sha7>)" and exits 0 when HISTORY holds a
record that counts (same five fields, tree built, harness run finished, scheduled
if --scheduled), else "changed: <reason>" and exits 1. --validate exits 0 if R is
owner/name and F a plausible ref. --resolve prints the commit REF names in `git
ls-remote` output (a branch before a tag; a 40-hex REF is itself). Exit 2: usage or
any other error.
"""
import argparse, json, re, sys

def load(path):
    recs = []
    try:
        f = open(path, encoding="utf-8", errors="replace")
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

def verdict(recs, repo, ref, commit, setting, harness, scheduled):
    """-> (unchanged?, line)"""
    if recs is None:
        return False, "changed: no history"
    same = [r for r in recs if r.get("repo") == repo and r.get("ref") == ref
            and r.get("setting") == setting]
    if not same:
        return False, "changed: no earlier run of %s %s at %s" % (repo, ref, setting)
    exact = [r for r in same if r.get("commit") == commit and r.get("harness", "") == harness]
    # a failed build or harness run is retried (records without harness_run finished);
    # a scheduled run needs a scheduled record (the weekly series)
    built = [r for r in exact if r.get("liballocs_build") != "failed"
             and r.get("harness_run", "ok") != "failed"]
    hit = [r for r in built if not scheduled or r.get("scheduled") is True]
    if hit:
        return True, "unchanged since %s (%s)" % (hit[-1].get("date"), commit[:7])
    if built:
        return False, "changed: only an unscheduled run of this commit exists"
    if exact and exact[-1].get("liballocs_build") != "failed":
        return False, "changed: the last run of this commit did not finish"
    if exact:
        return False, "changed: the last run of this commit did not build"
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

def invalid(repo, ref):
    """-> what is wrong with repo/ref, never echoing them, or None"""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        return "repo is not owner/name"
    if not re.fullmatch(r"[^\s\x00-\x1f\x7f-][^\s\x00-\x1f\x7f]*", ref):
        return "ref is empty, starts with -, or holds whitespace or control characters"
    return None

def run(a, ap):
    if a.validate:
        if a.repo is None or a.ref is None:
            ap.error("--validate needs --repo and --ref")
        why = invalid(a.repo, a.ref)
        if why:
            print("unchanged.py: error: " + why, file=sys.stderr)
            return 2
        return 0
    if a.resolve is not None:
        sha = resolve(a.resolve, sys.stdin.read())
        if sha is None:
            print("unchanged.py: no branch or tag %s" % a.resolve, file=sys.stderr)
            return 1
        print(sha)
        return 0
    if a.history is None or None in (a.repo, a.ref, a.commit, a.setting, a.harness):
        ap.error("HISTORY and --repo, --ref, --commit, --setting, --harness are required")
    same, line = verdict(load(a.history), a.repo, a.ref, a.commit, a.setting, a.harness,
                         a.scheduled)
    print(line)
    return 0 if same else 1

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("history", nargs="?")
    ap.add_argument("--resolve", metavar="REF")
    ap.add_argument("--validate", action="store_true")
    ap.add_argument("--scheduled", action="store_true")
    for o in ("--repo", "--ref", "--commit", "--setting", "--harness"):
        ap.add_argument(o)
    a = ap.parse_args(argv)
    # exit 1 means "changed" only: anything unexpected is 2
    try:
        return run(a, ap)
    except Exception as e:
        print("unchanged.py: error: %s: %s" % (type(e).__name__, e), file=sys.stderr)
        return 2

if __name__ == "__main__":
    sys.exit(main())
