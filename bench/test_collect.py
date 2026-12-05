import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

here = os.path.dirname(os.path.abspath(__file__))
data = os.path.join(here, "testdata", "collect")
labels = ("base", "cil", "allocs")
PARTIAL = ("collect.py: warning: no runcpu CSVs for cil, allocs: recording the harness "
           "run as failed (did run.sh stop early?)\n")
default_benchmarks = ("500.perlbench_r", "502.gcc_r", "505.mcf_r", "525.x264_r",
                      "557.xz_r", "519.lbm_r", "538.imagick_r", "544.nab_r")


def collect(out_dir, *extra):
    p = subprocess.run(
        [sys.executable, os.path.join(here, "collect.py"), "--out-dir", out_dir,
         "--repo", "stephenrkell/liballocs", "--ref", "master",
         "--commit", "0123456789abcdef0123456789abcdef01234567",
         "--setting", "ci", "--core", "5"] + list(extra),
        capture_output=True, text=True)
    return p


def record(out_dir, *extra):
    p = collect(out_dir, *extra)
    if p.returncode != 0:
        raise AssertionError("collect.py failed: " + p.stderr)
    lines = p.stdout.split("\n")
    assert lines[1:] == [""], "expected one line: %r" % p.stdout
    return json.loads(lines[0]), p.stderr


class TestCollect(unittest.TestCase):
    def test_ok_record(self):
        r, err = record(os.path.join(data, "ok"))
        self.assertEqual(err, "")
        self.assertEqual(r["schema"], 1)
        self.assertEqual(r["project"], "liballocs")
        self.assertRegex(r["date"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(r["repo"], "stephenrkell/liballocs")
        self.assertEqual(r["ref"], "master")
        self.assertEqual(r["commit"], "0123456789abcdef0123456789abcdef01234567")
        self.assertIs(r["scheduled"], True)
        self.assertEqual(r["setting"], "ci")
        self.assertEqual(r["core"], 5)
        self.assertIsInstance(r["loadavg"], float)
        self.assertEqual(r["liballocs_build"], "ok")
        self.assertEqual(r["harness_run"], "ok")
        self.assertEqual(list(r).index("harness_run"), list(r).index("liballocs_build") + 1)
        self.assertEqual(sorted(r["benchmarks"]),
                         ["502.gcc_r", "505.mcf_r", "519.lbm_r"])
        for b in r["benchmarks"].values():
            self.assertEqual(sorted(b), sorted(labels))
            for res in b.values():
                self.assertEqual(sorted(res), ["rss_kb", "status", "time_s"])
                self.assertEqual(res["status"], "ok")
        mcf = r["benchmarks"]["505.mcf_r"]
        # iterations 43.5, 41.0, 41.2 (base); 42.0, 41.9, 40.1 (cil)
        self.assertEqual(mcf["base"]["time_s"], 41.2)
        self.assertEqual(mcf["cil"]["time_s"], 41.9)
        self.assertEqual(mcf["allocs"]["time_s"], 60.25)
        self.assertEqual(mcf["base"]["rss_kb"], 612344)
        self.assertEqual(r["benchmarks"]["519.lbm_r"]["allocs"]["time_s"], 30.5)

    def test_dispatch_not_scheduled(self):
        r, _ = record(os.path.join(data, "ok"), "--dispatch")
        self.assertIs(r["scheduled"], False)

    def test_harness_recorded(self):
        r, _ = record(os.path.join(data, "ok"), "--harness", "abc+def")
        self.assertEqual(r["harness"], "abc+def")
        self.assertEqual(list(r).index("harness"), list(r).index("core") + 1)
        r, _ = record(os.path.join(data, "ok"))
        self.assertEqual(r["harness"], "")

    def test_multi_command_rss_max(self):
        r, _ = record(os.path.join(data, "ok"))
        gcc = r["benchmarks"]["502.gcc_r"]
        # base: three commands per iteration, maxima 300, 280, 400, each
        # first in its iteration (interleaved chunks would give 60)
        self.assertEqual(gcc["base"]["rss_kb"], 300)
        # cil: maxima 5100, 5000, 5300
        self.assertEqual(gcc["cil"]["rss_kb"], 5100)
        self.assertIsInstance(gcc["base"]["rss_kb"], int)

    def test_failed_benchmark(self):
        r, err = record(os.path.join(data, "failed"))
        self.assertEqual(err, "")
        b = r["benchmarks"]
        self.assertEqual(b["538.imagick_r"]["allocs"],
                         {"status": "build-failed", "time_s": None, "rss_kb": None})
        self.assertEqual(b["505.mcf_r"]["allocs"],
                         {"status": "validate-failed", "time_s": None, "rss_kb": None})
        self.assertEqual(b["502.gcc_r"]["allocs"],
                         {"status": "run-failed", "time_s": None, "rss_kb": None})
        # requested, but absent from every allocs csv
        self.assertEqual(b["544.nab_r"]["allocs"]["status"], "run-failed")
        # 2 of 3 iterations ok and no error in the log: still a failed run
        self.assertEqual(b["557.xz_r"]["allocs"],
                         {"status": "run-failed", "time_s": None, "rss_kb": None})
        for name in ("502.gcc_r", "505.mcf_r", "538.imagick_r", "544.nab_r",
                     "557.xz_r"):
            for l in ("base", "cil"):
                self.assertEqual(b[name][l]["status"], "ok", name + " " + l)
        # a non-zero exit in rss.txt with an ok csv: the csv wins
        self.assertEqual(b["505.mcf_r"]["cil"]["status"], "ok")
        self.assertEqual(b["505.mcf_r"]["cil"]["rss_kb"], 612400)
        self.assertEqual(r["liballocs_build"], "ok")

    def test_tree_build_failed(self):
        with tempfile.TemporaryDirectory() as d:
            r, err = record(d, "--tree-build-failed")
        self.assertEqual(err, "")
        self.assertEqual(r["liballocs_build"], "failed")
        self.assertEqual(r["harness_run"], "not-run")
        self.assertEqual(sorted(r["benchmarks"]), sorted(default_benchmarks))
        for b in r["benchmarks"].values():
            self.assertEqual(b, {l: {"status": "build-failed", "time_s": None,
                                     "rss_kb": None} for l in labels})

    def test_append_one_line(self):
        with tempfile.TemporaryDirectory() as d:
            hist = os.path.join(d, "history.jsonl")
            with open(hist, "w") as f:
                f.write('{"schema": 1, "n": 1}\n{"schema": 1, "n": 2}\n')
            p = collect(os.path.join(data, "ok"), "--append", hist)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(hist) as f:
                text = f.read()
            self.assertEqual(os.listdir(d), ["history.jsonl"])
        self.assertTrue(text.endswith("}\n") and not text.endswith("\n\n"))
        lines = text.split("\n")[:-1]
        self.assertEqual(len(lines), 3)
        self.assertEqual(json.loads(lines[1])["n"], 2)
        last = json.loads(lines[2])
        self.assertEqual(last, json.loads(p.stdout))
        self.assertEqual(last["benchmarks"]["505.mcf_r"]["base"]["time_s"], 41.2)

    def test_rss_setup_lines_ignored(self):
        r, err = record(os.path.join(data, "setup"))
        # seven lines for three iterations: the first is a setup command
        # (dropping the last instead would give 300)
        self.assertEqual(r["benchmarks"]["505.mcf_r"]["base"]["rss_kb"], 250)
        # the fixture has base only
        self.assertEqual(err, PARTIAL + "note: 505.mcf_r base: ignoring 1 setup rss line(s)\n")

    def test_rss_fewer_lines_than_iterations_warns(self):
        r, err = record(os.path.join(data, "fewer"))
        # two lines for three iterations: overall max for every iteration
        self.assertEqual(r["benchmarks"]["505.mcf_r"]["base"]["rss_kb"], 700000)
        self.assertTrue(err.startswith(PARTIAL))   # the fixture has base only
        err = err[len(PARTIAL):]
        self.assertRegex(err, r"^collect\.py: warning: 505\.mcf_r base: 2 rss lines for 3 iterations")
        self.assertEqual(len(err.strip().split("\n")), 1)

    def test_no_csvs_warns(self):
        with tempfile.TemporaryDirectory() as d:
            r, err = record(d)
        self.assertEqual(r["liballocs_build"], "ok")
        self.assertEqual(r["harness_run"], "failed")
        self.assertEqual(sorted(r["benchmarks"]), sorted(default_benchmarks))
        for b in r["benchmarks"].values():
            for res in b.values():
                self.assertEqual(res["status"], "run-failed")
        self.assertRegex(err, r"^collect\.py: warning: no runcpu CSVs under "
                         + re.escape(os.path.join(d, "result")) + ": ")
        self.assertEqual(len(err.strip().split("\n")), 1)

    def test_run_failed(self):
        # run.sh exited non-zero: the results it left are kept, the run is not a measurement
        r, err = record(os.path.join(data, "ok"), "--run-failed")
        self.assertEqual(err, "")
        self.assertEqual(r["harness_run"], "failed")
        self.assertEqual(r["liballocs_build"], "ok")
        self.assertEqual(r["benchmarks"]["505.mcf_r"]["base"]["time_s"], 41.2)

    def test_label_without_csvs_is_a_failed_run(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            shutil.copytree(os.path.join(data, "ok"), out)
            for f in glob.glob(os.path.join(out, "result", "CPU2017.003.*")):   # cil's
                os.remove(f)
            r, err = record(out)
        self.assertEqual(r["harness_run"], "failed")
        self.assertEqual(err, "collect.py: warning: no runcpu CSVs for cil: recording the "
                         "harness run as failed (did run.sh stop early?)\n")
        self.assertEqual(r["benchmarks"]["505.mcf_r"]["cil"]["status"], "run-failed")
        self.assertEqual(r["benchmarks"]["505.mcf_r"]["allocs"]["status"], "ok")

    def test_append_after_unterminated_line(self):
        # a writer killed mid-line must not take the next record with it
        with tempfile.TemporaryDirectory() as d:
            hist = os.path.join(d, "history.jsonl")
            with open(hist, "w") as f:
                f.write('{"schema": 1, "n": 1}\n{"schema": 1, "da')
            p = collect(os.path.join(data, "ok"), "--append", hist)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(hist) as f:
                text = f.read()
        lines = text.split("\n")
        self.assertEqual(lines[1:], ['{"schema": 1, "da', p.stdout[:-1], ""])
        self.assertEqual(json.loads(lines[2]), json.loads(p.stdout))

    def test_missing_log_warns(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            shutil.copytree(os.path.join(data, "failed"), out)
            os.remove(os.path.join(out, "result", "CPU2017.003.log"))
            r, err = record(out)
        # without the log a miscompare is only a failed run
        self.assertEqual(r["benchmarks"]["505.mcf_r"]["allocs"]["status"], "run-failed")
        self.assertEqual(r["benchmarks"]["538.imagick_r"]["allocs"]["status"],
                         "build-failed")
        self.assertRegex(err, r"^collect\.py: warning: .*CPU2017\.003\.intrate\.train\.csv: "
                         r"4 failed run\(s\) but no log .*CPU2017\.003\.log")
        # base and cil dropped no runs, so their missing logs are fine
        self.assertEqual(len(err.strip().split("\n")), 1)


if __name__ == "__main__":
    unittest.main()
