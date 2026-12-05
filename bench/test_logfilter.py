# Tests for spec/logfilter.sh. Run: cd bench && python3 -m unittest test_logfilter -v

import os, subprocess, unittest

FILTER = os.path.join(os.path.dirname(os.path.realpath(__file__)), "spec", "logfilter.sh")

# one of each shape the job log may show (runcpu's console, run.sh's messages)
KEPT = [
    "  Building 500.perlbench_r base base: (build_base_base.0000) [2026-12-05 05:55:25]",
    "  Building 557.xz_r base allocs: (build_base_allocs.0001) [2026-12-05 06:01:02]",
    "  Setting up 505.mcf_r test base cil (1 copy): run_base_test_cil.0000",
    "  Setting up 519.lbm_r refrate base allocs (1 copy): run_base_refrate_allocs.0000",
    "  Running 525.x264_r train base base (1 copy) [2026-12-05 05:57:03]",
    "Build successes for intrate: 500.perlbench_r(base), 505.mcf_r(base)",
    "Build errors for intrate: 502.gcc_r(base; CE), 557.xz_r(base; CE)",
    "Build errors for fprate: None",
    "*** Error building 502.gcc_r base",
    "Success: 1x519.lbm_r 1x538.imagick_r 1x544.nab_r",
    "Error: 1x502.gcc_r",
    "runcpu finished at 2026-12-05 05:59:11; 227 total seconds elapsed",
    "500.perlbench_r: copy 0 non-zero return code (exit code=132, signal=0)",
    "run.sh: runcpu exited 1 for label allocs",
    "run.sh: no results for label cil",
]

# what a dumped stderr, miscompare or environment can look like
DROPPED = [
    "Error: something printed by a program",
    "Success: x",
    "Error: 1x502.gcc_r and then some output",
    "Success: 1x519.lbm_r ",
    " # 12: SECRET=run.sh: value",
    " #12: PATH=/x/run.sh: y",
    "foo run.sh: bar",
    "bench/spec/run.sh: from a path",
    "run.sh: tab\there",
    "run.sh: caf\u00e9",
    "Building this is not a progress line",
    "  Building this is not a progress line",
    "  Running 500.perlbench_r test base base (1 copy) [2026-12-05 05:57:03] extra",
    "  Running 500.perlbench_r test base other (1 copy) [2026-12-05 05:57:03]",
    "Build errors for intrate: anything at all",
    "*** Error building 502.gcc_r base: with output",
    "runcpu finished at whenever",
    "500.perlbench_r: copy 0 non-zero return code (exit code=1, signal=0) and more",
    "Contents of inp.err",
    "  Building 500.perlbench_r base base: (build_base_base.0000) [2026-12-05 05:55:25] extra",
    "  Setting up 505.mcf_r test base cil (1 copy): run_base_test_cil.0000 extra",
    "runcpu finished at 2026-12-05 05:59:11; 227 total seconds elapsed extra",
    "  Running 5000.perlbench_r test base base (1 copy) [2026-12-05 05:57:03]",
    "",
]

def run(lines):
    p = subprocess.run([FILTER], input="".join(l + "\n" for l in lines),
                       capture_output=True, text=True)
    return p.stdout.splitlines()

class LogFilterTest(unittest.TestCase):
    def test_keeps_progress_lines(self):
        self.assertEqual(run(KEPT), KEPT)

    def test_drops_everything_else(self):
        self.assertEqual(run(DROPPED), [])

    def test_mixed(self):
        self.assertEqual(run(DROPPED + KEPT + DROPPED), KEPT)

    # grep without -a would print only "Binary file ... matches"
    def test_binary_bytes(self):
        self.assertEqual(run(KEPT + ["run.sh: a\0b", "\0", "run.sh: \x7f"] + KEPT), KEPT + KEPT)

if __name__ == "__main__":
    unittest.main()
