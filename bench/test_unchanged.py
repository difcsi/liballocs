import json, os, subprocess, sys, tempfile, unittest

UNCHANGED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "unchanged.py")
A, B = "a" * 40, "b" * 40

def rec(commit=A, harness="h1", repo="stephenrkell/liballocs", ref="master",
        setting="ci", scheduled=True, build="ok", n=0):
    r = {"schema": 1, "project": "liballocs", "date": "2026-12-%02dT02:00:00Z" % (n + 1),
         "repo": repo, "ref": ref, "commit": commit, "scheduled": scheduled,
         "setting": setting, "core": 5, "harness": harness, "loadavg": 1.0,
         "liballocs_build": build, "benchmarks": {}}
    if harness is None:
        del r["harness"]
    return r

class T(unittest.TestCase):
    def run_unchanged(self, lines, commit=A, harness="h1", setting="ci", hist=True):
        dd = tempfile.TemporaryDirectory(); self.addCleanup(dd.cleanup)
        h = os.path.join(dd.name, "h.jsonl")
        if hist:
            with open(h, "w") as f:
                for l in lines:
                    f.write((l if isinstance(l, str) else json.dumps(l)) + "\n")
        p = subprocess.run([sys.executable, UNCHANGED, h, "--repo", "stephenrkell/liballocs",
                            "--ref", "master", "--commit", commit, "--setting", setting,
                            "--harness", harness], capture_output=True, text=True)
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

    def test_failed_build_record_counts(self):
        rc, _, _ = self.run_unchanged([rec(build="failed")])
        self.assertEqual(rc, 0)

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
