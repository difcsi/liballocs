import json, os, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SPREAD = os.path.join(HERE, "spread.py")
sys.path.insert(0, HERE)
import spread

def rec(ovh=None, setting="ci", build="ok", run=None, commit="a" * 40, harness="h1",
        broken=(), n=0):
    # ovh: {benchmark: (allocs/base time, allocs/base rss)}; broken: benchmarks with allocs run-failed
    ok = {"status": "ok", "time_s": 40.0, "rss_kb": 1000}
    bs = {}
    for b, (t, m) in (ovh or {"519.lbm_r": (1.2, 1.1)}).items():
        al = {"status": "run-failed", "time_s": None, "rss_kb": None} if b in broken \
            else {"status": "ok", "time_s": 40.0 * t, "rss_kb": 1000 * m}
        bs[b] = {"base": dict(ok), "cil": dict(ok), "allocs": al}
    r = {"schema": 1, "project": "liballocs", "date": "2026-12-%02dT02:00:00Z" % (n + 1),
         "repo": "difcsi/liballocs", "ref": "master", "commit": commit,
         "scheduled": False, "setting": setting, "core": 5, "loadavg": 0.1,
         "harness": harness, "liballocs_build": build, "benchmarks": bs}
    if run is not None:
        r["harness_run"] = run
    return r

class T(unittest.TestCase):
    def run_spread(self, lines, *args):
        dd = tempfile.TemporaryDirectory(); self.addCleanup(dd.cleanup)
        h = os.path.join(dd.name, "c.jsonl")
        with open(h, "wb") as f:
            for l in lines:
                f.write((l if isinstance(l, bytes) else json.dumps(l).encode()) + b"\n")
        p = subprocess.run([sys.executable, SPREAD, h, *args], capture_output=True,
                           text=True, env=dict(os.environ, LC_ALL="C"))
        return p.returncode, p.stdout, p.stderr

    def last(self, out):
        return out.rstrip("\n").split("\n")[-1]

    def runs(self, vals, **kw):
        # one record per value: 519.lbm_r time overhead v, rss fixed
        return [rec({"519.lbm_r": (v, 1.1)}, n=i, **kw) for i, v in enumerate(vals)]

    def test_threshold_rounding(self):
        self.assertEqual(spread.threshold(0.02505), 0.06)    # 2x = 0.0501 -> up
        self.assertEqual(spread.threshold(0.025), 0.05)      # exactly the floor stays
        self.assertEqual(spread.threshold(0.0), 0.05)
        self.assertEqual(spread.threshold(0.03), 0.06)
        self.assertEqual(spread.threshold(1.03 / 1.0 - 1), 0.06)   # 0.0600...05, not 0.07
        self.assertEqual(spread.threshold(0.0300001), 0.07)

    def test_threshold_end_to_end_float_error(self):
        rc, out, _ = self.run_spread(self.runs([1.0, 1.03, 1.01, 1.02, 1.0]))
        self.assertEqual(rc, 0)
        self.assertEqual(self.last(out), "threshold: 0.06")
        self.assertRegex(out, r"519\.lbm_r +5 +3\.0% +0\.0%")

    def test_floor(self):
        rc, out, _ = self.run_spread(self.runs([1.2, 1.201, 1.2, 1.2, 1.2]))
        self.assertEqual((rc, self.last(out)), (0, "threshold: 0.05"))

    def test_rss_spread_counts(self):
        h = [rec({"519.lbm_r": (1.2, m)}, n=i) for i, m in enumerate([1.0, 1.0, 1.04, 1.0, 1.0])]
        rc, out, _ = self.run_spread(h)
        self.assertEqual((rc, self.last(out)), (0, "threshold: 0.08"))

    def test_largest_over_benchmarks(self):
        h = [rec({"519.lbm_r": (1.2, 1.1), "505.mcf_r": (v, 1.1)}, n=i)
             for i, v in enumerate([1.0, 1.1, 1.0, 1.0, 1.0])]
        rc, out, _ = self.run_spread(h)
        self.assertEqual(self.last(out), "threshold: 0.20")

    def test_ok_in_one_run_not_measured(self):
        h = [rec({"519.lbm_r": (1.2, 1.1), "505.mcf_r": (2.0 + i, 1.1)}, n=i,
                 broken=() if i == 0 else ("505.mcf_r",)) for i in range(5)]
        rc, out, _ = self.run_spread(h)
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"505\.mcf_r +1 +not measured")
        # 2.0 vs 3.0 etc. would give a spread far above 0.05 if it counted
        self.assertEqual(self.last(out), "threshold: 0.05")

    def test_needs_all_three_labels_ok(self):
        h = self.runs([1.0, 1.0, 1.0, 1.0, 1.0])
        h[1]["benchmarks"]["519.lbm_r"]["cil"]["status"] = "run-failed"
        h[1]["benchmarks"]["519.lbm_r"]["allocs"]["time_s"] = 80.0
        rc, out, _ = self.run_spread(h)
        self.assertRegex(out, r"519\.lbm_r +4 ")
        self.assertEqual(self.last(out), "threshold: 0.05")

    def test_zero_overhead_not_measured(self):
        for f in ("time_s", "rss_kb"):
            h = [rec({"519.lbm_r": (1.2, 1.1), "505.mcf_r": (1.0, 1.0)}, n=i) for i in range(5)]
            h[2]["benchmarks"]["505.mcf_r"]["allocs"][f] = 0
            rc, out, err = self.run_spread(h)
            self.assertEqual(rc, 0, f)
            self.assertRegex(out, r"505\.mcf_r +5 +not measured +not measured")
            self.assertIn("505.mcf_r: zero", err)
            self.assertEqual(self.last(out), "threshold: 0.05")

    def test_mixed_commits(self):
        h = self.runs([1.0] * 5)
        h[2]["commit"] = "b" * 40
        rc, out, err = self.run_spread(h)
        self.assertEqual(rc, 2)
        self.assertIn("a" * 7, err); self.assertIn("b" * 7, err)
        self.assertNotIn("threshold", out)

    def test_mixed_harness(self):
        h = self.runs([1.0] * 5)
        h[4]["harness"] = "h2"
        rc, out, err = self.run_spread(h)
        self.assertEqual(rc, 2)
        self.assertIn("h1", err); self.assertIn("h2", err)

    def test_unusable_records_ignored(self):
        # a far-off commit/harness in them would also be exit 2 if they counted
        good = self.runs([1.0, 1.01, 1.0, 1.0, 1.0])
        bad = [rec({"519.lbm_r": (3.0, 1.1)}, setting="test", commit="c" * 40),
               rec({"519.lbm_r": (3.0, 1.1)}, build="failed", harness="h9"),
               rec({"519.lbm_r": (3.0, 1.1)}, run="failed", commit="d" * 40),
               rec({"519.lbm_r": (3.0, 1.1)}, setting="paper")]
        rc, out, _ = self.run_spread(good[:2] + bad + good[2:])
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"519\.lbm_r +5 +1\.0%")
        self.assertEqual(self.last(out), "threshold: 0.05")

    def test_harness_run_ok_and_absent_usable(self):
        h = self.runs([1.0] * 5)
        h[0]["harness_run"] = "ok"
        rc, out, _ = self.run_spread(h)
        self.assertRegex(out, r"519\.lbm_r +5 ")

    def test_bad_lines_skipped(self):
        h = self.runs([1.0, 1.01, 1.0, 1.0, 1.0])
        rc, out, err = self.run_spread(h[:2] + [b"\xff{}", b'{"schema": 1, "da'] + h[2:])
        self.assertEqual(rc, 0)
        self.assertRegex(out, r"519\.lbm_r +5 ")
        self.assertIn("line 3 skipped", err); self.assertIn("line 4 skipped", err)

    def test_fewer_than_5_provisional(self):
        rc, out, _ = self.run_spread(self.runs([1.0, 1.04, 1.0]))
        self.assertEqual(rc, 1)
        self.assertRegex(self.last(out), r"^threshold: 0\.08 .*provisional: only 3 runs")

    def test_no_usable_runs(self):
        rc, out, err = self.run_spread([rec(setting="test")])
        self.assertEqual(rc, 2)
        self.assertIn("no usable", err)

    def test_nothing_measured(self):
        rc, out, err = self.run_spread([rec(broken=("519.lbm_r",), n=i) for i in range(5)])
        self.assertEqual(rc, 2)
        self.assertIn("not measured", out)

    def test_noisy_benchmark(self):
        names = ["505.mcf_r", "519.lbm_r", "538.imagick_r", "557.xz_r"]
        noise = {"505.mcf_r": 1.01, "519.lbm_r": 1.01, "538.imagick_r": 1.02, "557.xz_r": 1.10}
        h = [rec({b: (noise[b] if i == 1 else 1.0, 1.0) for b in names}, n=i) for i in range(5)]
        rc, out, _ = self.run_spread(h)
        self.assertEqual(rc, 0)
        lines = [l for l in out.split("\n") if "far noisier" in l]
        self.assertEqual(len(lines), 1)
        self.assertIn("557.xz_r", lines[0])
        self.assertEqual(self.last(out), "threshold: 0.20")
        # 3x the median exactly is not "more than" (binary-exact spreads)
        noise = {"505.mcf_r": 1.0625, "519.lbm_r": 1.0625, "557.xz_r": 1.1875}
        h = [rec({b: (noise[b] if i == 1 else 1.0, 1.0) for b in noise}, n=i) for i in range(5)]
        self.assertNotIn("far noisier", self.run_spread(h)[1])
        noise["557.xz_r"] = 1.25
        h = [rec({b: (noise[b] if i == 1 else 1.0, 1.0) for b in noise}, n=i) for i in range(5)]
        self.assertIn("557.xz_r", self.run_spread(h)[1].split("far noisier")[0].split("\n")[-1])

    def test_noisy_needs_3_benchmarks(self):
        h = [rec({"519.lbm_r": (1.0, 1.0), "505.mcf_r": (1.5 if i else 1.0, 1.0)}, n=i)
             for i in range(5)]
        self.assertNotIn("far noisier", self.run_spread(h)[1])

    def test_markdown(self):
        h = [rec({"519.lbm_r": (1.2, 1.1), "505.mcf_r": (v, 1.1)}, n=i,
                 broken=("505.mcf_r",) if i else ()) for i, v in enumerate([1.0] * 5)]
        rc, out, _ = self.run_spread(h, "--markdown")
        self.assertEqual(rc, 0)
        self.assertIn("| benchmark | runs | time spread | RSS spread |\n|---|---|---|---|\n", out)
        self.assertIn("| 505.mcf_r | 1 | not measured | not measured |", out)
        self.assertIn("| 519.lbm_r | 5 | 0.0% | 0.0% |", out)
        self.assertEqual(self.last(out), "threshold: 0.05")

if __name__ == "__main__":
    unittest.main()
