import json, os, subprocess, sys, tempfile, unittest

UNCHANGED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "unchanged.py")
A, B = "a" * 40, "b" * 40

def rec(commit=A, harness="h1", repo="stephenrkell/liballocs", ref="master",
        setting="ci", scheduled=True, build="ok", run=None, n=0):
    r = {"schema": 1, "project": "liballocs", "date": "2026-12-%02dT02:00:00Z" % (n + 1),
         "repo": repo, "ref": ref, "commit": commit, "scheduled": scheduled,
         "setting": setting, "core": 5, "harness": harness, "loadavg": 1.0,
         "liballocs_build": build, "benchmarks": {}}
    if harness is None:
        del r["harness"]
    if run is not None:
        r["harness_run"] = run
    return r

class T(unittest.TestCase):
    def run_unchanged(self, lines, commit=A, harness="h1", setting="ci", hist=True,
                      scheduled=False, env=None):
        dd = tempfile.TemporaryDirectory(); self.addCleanup(dd.cleanup)
        h = os.path.join(dd.name, "h.jsonl")
        if hist:
            with open(h, "wb") as f:
                for l in lines:
                    l = l if isinstance(l, (str, bytes)) else json.dumps(l)
                    f.write((l if isinstance(l, bytes) else l.encode()) + b"\n")
        p = subprocess.run([sys.executable, UNCHANGED, h, "--repo", "stephenrkell/liballocs",
                            "--ref", "master", "--commit", commit, "--setting", setting,
                            "--harness", harness] + ["--scheduled"] * scheduled,
                           capture_output=True, text=True, env=env)
        return p.returncode, p.stdout, p.stderr

    def validate(self, repo, ref):
        p = subprocess.run([sys.executable, UNCHANGED, "--validate", "--repo=" + repo,
                            "--ref=" + ref], capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr

    def resolve(self, ref, out):
        p = subprocess.run([sys.executable, UNCHANGED, "--resolve", ref], input=out,
                           capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr

    def test_no_history_file(self):
        rc, out, err = self.run_unchanged([], hist=False)
        self.assertEqual((rc, out, err), (1, "changed: no history\n", ""))

    def test_first_run_of_this_ref(self):
        h = [rec(repo="difcsi/liballocs"), rec(ref="dev"), rec(setting="test")]
        rc, out, err = self.run_unchanged(h)
        self.assertEqual((rc, out, err),
                         (1, "changed: no earlier run of stephenrkell/liballocs master at ci\n", ""))

    def test_same_commit_same_harness(self):
        rc, out, err = self.run_unchanged([rec(n=0), rec(n=3)])
        self.assertEqual((rc, out, err),
                         (0, "unchanged since 2026-12-04T02:00:00Z (aaaaaaa)\n", ""))

    def test_new_commit(self):
        rc, out, _ = self.run_unchanged([rec(A)], commit=B)
        self.assertEqual((rc, out), (1, "changed: commit aaaaaaa -> bbbbbbb\n"))

    def test_harness_changed(self):
        rc, out, _ = self.run_unchanged([rec(harness="h0")])
        self.assertEqual((rc, out), (1, "changed: harness changed\n"))

    def test_matches_older_record(self):
        rc, out, _ = self.run_unchanged([rec(A, n=0), rec(B, n=1)])
        self.assertEqual((rc, out), (0, "unchanged since 2026-12-01T02:00:00Z (aaaaaaa)\n"))

    def test_setting_is_part_of_the_key(self):
        rc, out, _ = self.run_unchanged([rec(setting="test")], setting="ci")
        self.assertEqual(rc, 1)
        self.assertEqual(out, "changed: no earlier run of stephenrkell/liballocs master at ci\n")

    def test_failed_build_record_does_not_count(self):
        rc, out, _ = self.run_unchanged([rec(build="failed")])
        self.assertEqual((rc, out), (1, "changed: the last run of this commit did not build\n"))

    def test_failed_harness_run_does_not_count(self):
        rc, out, _ = self.run_unchanged([rec(run="failed")], scheduled=True)
        self.assertEqual((rc, out), (1, "changed: the last run of this commit did not finish\n"))
        rc, out, _ = self.run_unchanged([rec(run="failed")])
        self.assertEqual(rc, 1)
        rc, out, _ = self.run_unchanged([rec(run="ok", n=0), rec(run="failed", n=1)])
        self.assertEqual((rc, out), (0, "unchanged since 2026-12-01T02:00:00Z (aaaaaaa)\n"))
        # records from before harness_run: the run completed
        rc, _, _ = self.run_unchanged([rec()], scheduled=True)
        self.assertEqual(rc, 0)

    def test_older_built_record_counts_despite_newer_failed(self):
        rc, out, _ = self.run_unchanged([rec(n=0), rec(build="failed", n=1)])
        self.assertEqual((rc, out), (0, "unchanged since 2026-12-01T02:00:00Z (aaaaaaa)\n"))

    def test_scheduled_needs_scheduled_record(self):
        rc, out, _ = self.run_unchanged([rec(scheduled=False)], scheduled=True)
        self.assertEqual((rc, out), (1, "changed: only an unscheduled run of this commit exists\n"))
        rc, out, _ = self.run_unchanged([rec(scheduled=True, n=0), rec(scheduled=False, n=1)],
                                        scheduled=True)
        self.assertEqual((rc, out), (0, "unchanged since 2026-12-01T02:00:00Z (aaaaaaa)\n"))

    def test_unscheduled_run_reports_newest_record(self):
        rc, out, _ = self.run_unchanged([rec(scheduled=True, n=0), rec(scheduled=False, n=1)])
        self.assertEqual((rc, out), (0, "unchanged since 2026-12-02T02:00:00Z (aaaaaaa)\n"))

    def test_unscheduled_record_counts(self):
        rc, _, _ = self.run_unchanged([rec(scheduled=False)])
        self.assertEqual(rc, 0)

    def test_missing_harness_field_is_empty(self):
        rc, _, _ = self.run_unchanged([rec(harness=None)], harness="")
        self.assertEqual(rc, 0)
        rc, out, _ = self.run_unchanged([rec(harness=None)], harness="x")
        self.assertEqual((rc, out), (1, "changed: harness changed\n"))

    def test_skips_corrupt_lines(self):
        rc, out, err = self.run_unchanged(["{not json", "[1, 2]", rec(n=2), ""])
        self.assertEqual((rc, out), (0, "unchanged since 2026-12-03T02:00:00Z (aaaaaaa)\n"))
        lines = err.strip().split("\n")
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"^unchanged\.py: line 1 skipped \(")
        self.assertRegex(lines[1], r"^unchanged\.py: line 2 skipped \(")

    def test_undecodable_line_skipped(self):
        env = dict(os.environ, LC_ALL="C")
        rc, out, err = self.run_unchanged([b"\xff{}", rec(n=1)], env=env)
        self.assertEqual((rc, out), (0, "unchanged since 2026-12-02T02:00:00Z (aaaaaaa)\n"))
        self.assertRegex(err, r"^unchanged\.py: line 1 skipped \([^\n]*\)\n$")

    def test_history_is_a_directory(self):
        dd = tempfile.TemporaryDirectory(); self.addCleanup(dd.cleanup)
        p = subprocess.run([sys.executable, UNCHANGED, dd.name, "--repo", "r/r", "--ref", "m",
                            "--commit", A, "--setting", "ci", "--harness", ""],
                           capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout), (2, ""))
        self.assertRegex(p.stderr, r"^unchanged\.py: error: IsADirectoryError: [^\n]*\n$")

    def test_validate_ok(self):
        for repo, ref in [("stephenrkell/liballocs", "master"), ("a.b/c_d-e", "refs/tags/v1.0"),
                          ("x/y", A)]:
            self.assertEqual(self.validate(repo, ref), (0, "", ""), (repo, ref))

    def test_validate_bad_repo(self):
        for repo in ["a/b\n--evil x", "a/b\t", "", "a/b/c/d", "a", "a/b/", "a/b c", "a/b\n"]:
            rc, out, err = self.validate(repo, "master")
            # never echoes the value
            self.assertEqual((rc, out, err),
                             (2, "", "unchanged.py: error: repo is not owner/name\n"), repr(repo))

    def test_validate_bad_ref(self):
        for ref in ["-x", "", "master\n::error::x", "a\tb", "a b", "a\x7fb", "x\x01"]:
            rc, out, err = self.validate("a/b", ref)
            self.assertEqual((rc, out), (2, ""), repr(ref))
            self.assertEqual(err, "unchanged.py: error: ref is empty, starts with -, or holds "
                             "whitespace or control characters\n")

    def test_usage_error(self):
        p = subprocess.run([sys.executable, UNCHANGED, "h.jsonl", "--repo", "r"],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 2)

    def test_resolve_prefers_branch(self):
        out = ("%s\trefs/tags/default/master\n%s\trefs/tags/master\n%s\trefs/heads/master\n"
               % ("c" * 40, B, A))
        self.assertEqual(self.resolve("master", out), (0, A + "\n", ""))

    def test_resolve_tag_peeled(self):
        out = "%s\trefs/tags/v1\n%s\trefs/tags/v1^{}\n" % (A, B)
        self.assertEqual(self.resolve("v1", out), (0, B + "\n", ""))
        self.assertEqual(self.resolve("v1", "%s\trefs/tags/v1\n" % A), (0, A + "\n", ""))

    def test_resolve_full_sha(self):
        self.assertEqual(self.resolve(B.upper(), ""), (0, B + "\n", ""))

    def test_resolve_nothing(self):
        rc, out, err = self.resolve("nope", "%s\trefs/heads/x/nope\n" % A)
        self.assertEqual((rc, out), (1, ""))
        self.assertEqual(err, "unchanged.py: no branch or tag nope\n")

if __name__ == "__main__":
    unittest.main()
