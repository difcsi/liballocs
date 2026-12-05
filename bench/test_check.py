import json, os, subprocess, sys, tempfile, unittest

CHECK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "check.py")

def rec(ratio=1.2, rss=1.0, scheduled=True, setting="ci", build="ok",
        status="ok", bench="505.mcf_r", n=0, run=None, harness=None):
    ok = {"status": "ok", "time_s": 40.0, "rss_kb": 1000}
    al = {"status": status, "time_s": 40.0 * ratio, "rss_kb": 1000 * rss} \
        if status == "ok" else {"status": status, "time_s": None, "rss_kb": None}
    r = {"schema": 1, "project": "liballocs", "date": "2026-12-%02dT02:00:00Z" % (n + 1),
         "repo": "stephenrkell/liballocs", "ref": "master", "commit": "a" * 40,
         "scheduled": scheduled, "setting": setting, "core": 5, "loadavg": 1.0,
         "liballocs_build": build,
         "benchmarks": {bench: {"base": dict(ok), "cil": dict(ok), "allocs": al}}}
    # None: a record from before the field
    if run is not None:
        r["harness_run"] = run
    if harness is not None:
        r["harness"] = harness
    return r

class T(unittest.TestCase):
    def run_check(self, lines, *args):
        dd = tempfile.TemporaryDirectory(); self.addCleanup(dd.cleanup); d = dd.name
        h, s = os.path.join(d, "h.jsonl"), os.path.join(d, "s.md")
        with open(h, "w") as f:
            for l in lines:
                f.write((l if isinstance(l, str) else json.dumps(l)) + "\n")
        p = subprocess.run([sys.executable, CHECK, h, "--summary", s, *args],
                           capture_output=True, text=True)
        summ = ""
        if os.path.exists(s):
            with open(s) as f:
                summ = f.read()
        return p.returncode, summ, p.stderr

    def base5(self, **kw):
        return [rec(n=i, **kw) for i in range(5)]

    def test_regression_red(self):
        rc, s, _ = self.run_check(self.base5() + [rec(1.30, n=6)], "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("regression", s)

    def test_within_noise_green(self):
        rc, s, _ = self.run_check(self.base5() + [rec(1.25, n=6)], "--alert")
        self.assertEqual(rc, 0)
        self.assertNotIn("would fail", s)

    def test_rss_regression_red(self):
        rc, s, _ = self.run_check(self.base5() + [rec(1.2, 1.2, n=6)], "--alert")
        self.assertEqual(rc, 1)

    def test_newly_broken_red(self):
        prev = self.base5() + [rec(n=6)]
        rc, s, _ = self.run_check(prev + [rec(status="validate-failed", n=7)], "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("allocs: validate-failed", s)

    def test_already_broken_green(self):
        h = self.base5() + [rec(status="validate-failed", n=6),
                            rec(status="validate-failed", n=7)]
        rc, s, _ = self.run_check(h, "--alert")
        self.assertEqual(rc, 0)

    def test_no_alert_never_fails(self):
        rc, s, _ = self.run_check(self.base5() + [rec(1.30, n=6)])
        self.assertEqual(rc, 0)
        self.assertIn("would fail", s)

    def test_warming_up(self):
        h = [rec(n=i) for i in range(3)] + [rec(1.50, n=6)]
        rc, s, _ = self.run_check(h, "--alert")
        self.assertEqual(rc, 0)
        self.assertIn("warming up (3/5)", s)

    def test_baseline_ignores_dispatch_and_paper(self):
        # junk at 2.0 interleaved and trailing: the last 5 raw records include it
        h = []
        for i in range(5):
            h += [rec(n=i), rec(2.0, scheduled=False, n=i)]
        h += [rec(2.0, setting="paper", n=8), rec(2.0, scheduled=False, n=9)]
        rc, s, _ = self.run_check(h + [rec(1.25, n=10)], "--alert")
        self.assertEqual(rc, 0)
        self.assertNotIn("warming up", s)
        rc, s, _ = self.run_check(h + [rec(1.30, n=10)], "--alert")
        self.assertEqual(rc, 1)

    def test_baseline_ignores_failed_build(self):
        # failed-build records at 2.0 sit in the last raw positions
        h = self.base5()
        h[3] = rec(2.0, build="failed", n=3)
        h += [rec(2.0, build="failed", n=6)]
        # 4 good records left: warming up, and the 2.0 ones are not in the baseline
        rc, s, _ = self.run_check(h + [rec(1.25, n=7)], "--alert")
        self.assertEqual(rc, 0)
        self.assertIn("warming up (4/5)", s)
        h = [rec(n=9)] + h        # 5 good records: window is exactly them
        rc, s, _ = self.run_check(h + [rec(1.25, n=7)], "--alert")
        self.assertEqual(rc, 0)
        self.assertNotIn("warming up", s)
        rc, s, _ = self.run_check(h + [rec(1.30, n=7)], "--alert")
        self.assertEqual(rc, 1)

    def test_missing_benchmark_red(self):
        h = self.base5() + [rec(n=6)]
        rc, s, _ = self.run_check(h + [rec(n=7, bench="519.lbm_r")], "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("505.mcf_r: newly broken", s)
        self.assertIn("| 505.mcf_r | – | – | – | – | missing |", s)

    def test_skips_corrupt_lines(self):
        h = self.base5()[:2] + ['{"schema": 1, "da'] + self.base5()[2:] + [rec(1.30, n=6)]
        rc, s, err = self.run_check(h, "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("line 3", err)

    def test_tree_build_failed_red(self):
        rc, s, _ = self.run_check(self.base5() + [rec(build="failed", n=6)], "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("liballocs build failed", s)

    def test_non_scheduled_run_is_informational(self):
        h = self.base5() + [rec(1.50, scheduled=False, n=6)]
        rc, s, _ = self.run_check(h, "--alert")
        self.assertEqual(rc, 0)
        self.assertIn("not a scheduled ci run: informational", s)
        self.assertIn("1.50x", s)

    def test_harness_run_failed_red(self):
        h = self.base5() + [rec(n=6)]
        rc, s, _ = self.run_check(h + [rec(status="run-failed", run="failed", n=7)], "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("- harness run failed", s)
        self.assertNotIn("newly broken", s)

    def test_baseline_ignores_failed_harness_run(self):
        # three unfinished runs at 2.0 would make the window's median 2.0
        h = self.base5() + [rec(2.0, run="failed", n=5 + i) for i in range(3)]
        rc, s, _ = self.run_check(h + [rec(1.30, run="ok", n=9)], "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("time regression 1.30x vs baseline 1.20x", s)

    def test_newly_broken_skips_failed_harness_run(self):
        h = self.base5() + [rec(status="run-failed", run="failed", n=6)]
        rc, s, _ = self.run_check(h + [rec(status="validate-failed", n=7)], "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("505.mcf_r: newly broken", s)

    def test_baseline_per_harness(self):
        h = self.base5(harness="h1")
        rc, s, _ = self.run_check(h + [rec(1.50, harness="h2", n=6)], "--alert")
        self.assertEqual(rc, 0)
        self.assertIn("warming up after a harness change (0/5)", s)
        self.assertNotIn("time regression", s)
        h += [rec(1.50, harness="h2", n=6 + i) for i in range(5)]
        rc, s, _ = self.run_check(h + [rec(1.55, harness="h2", n=11)], "--alert")
        self.assertEqual((rc, "warming" in s), (0, False))
        # back to h1: its own five records, not the h2 ones at 1.50
        rc, s, _ = self.run_check(h + [rec(1.30, harness="h1", n=11)], "--alert")
        self.assertEqual((rc, "warming" in s), (1, False))
        rc, s, _ = self.run_check(h + [rec(1.60, harness="h2", n=11)], "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("time regression 1.60x vs baseline 1.50x", s)

    def test_records_without_harness_are_their_own_group(self):
        h = self.base5() + [rec(1.50, harness="h1", n=6)]
        rc, s, _ = self.run_check(h, "--alert")
        self.assertEqual(rc, 0)
        self.assertIn("warming up after a harness change (0/5)", s)
        rc, s, _ = self.run_check(self.base5() + [rec(1.50, harness="", n=6)], "--alert")
        self.assertEqual(rc, 1)

    def test_build_failed_red_while_warming(self):
        h = [rec(n=0), rec(build="failed", status="build-failed", n=1)]
        rc, s, _ = self.run_check(h, "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("warming up (1/5)", s)
        self.assertIn("- liballocs build failed", s)

    def test_newly_broken_red_while_warming(self):
        rc, s, _ = self.run_check([rec(n=0), rec(status="validate-failed", n=1)], "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("505.mcf_r: newly broken", s)

    def test_newly_broken_skips_failed_build(self):
        h = self.base5() + [rec(build="failed", status="build-failed", n=6)]
        rc, s, _ = self.run_check(h + [rec(status="validate-failed", n=7)], "--alert")
        self.assertEqual(rc, 1)
        self.assertIn("505.mcf_r: newly broken", s)

    def test_undecodable_line_skipped(self):
        dd = tempfile.TemporaryDirectory(); self.addCleanup(dd.cleanup)
        h = os.path.join(dd.name, "h.jsonl")
        with open(h, "wb") as f:
            for l in [rec(n=i) for i in range(5)] + [b"\xff{}", rec(1.30, n=6)]:
                f.write((l if isinstance(l, bytes) else json.dumps(l).encode()) + b"\n")
        for lc in ("C", "C.UTF-8"):
            p = subprocess.run([sys.executable, CHECK, h, "--alert"], capture_output=True,
                               text=True, env=dict(os.environ, LC_ALL=lc))
            self.assertEqual(p.returncode, 1, lc)
            self.assertIn("time regression 1.30x", p.stdout)
            self.assertRegex(p.stderr, r"^check\.py: line 6 skipped \([^\n]*\)\n$")

if __name__ == "__main__":
    unittest.main()
