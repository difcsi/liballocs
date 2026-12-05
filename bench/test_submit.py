# Tests for spec/submit.py. Run: cd bench && python3 -m unittest test_submit -v

import os, subprocess, sys, tempfile, unittest

SUBMIT = os.path.join(os.path.dirname(os.path.realpath(__file__)), "spec", "submit.py")

class SubmitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "out")
        self.tree = os.path.join(self.tmp.name, "tree")
        os.makedirs(os.path.join(self.out, "rss"))
        os.makedirs(os.path.join(self.tree, "lib"))
        # an empty .so: ld.so complains and carries on
        open(os.path.join(self.tree, "lib", "liballocs_preload.so"), "w").close()
        # runcpu's run dir
        self.cwd = os.path.join(self.out, "benchspec", "CPU", "505.mcf_r", "run",
                                "run_base_test_base-m64.0000")
        os.makedirs(self.cwd)

    def tearDown(self):
        self.tmp.cleanup()

    def submit(self, label, *cmd):
        env = dict(os.environ, BENCH_CORE="0", BENCH_TREE=self.tree, BENCH_OUT=self.out)
        env.pop("LD_PRELOAD", None)
        env.pop("META_BASE", None)
        # keep the child's stderr (ld.so's complaint) out of our output
        return subprocess.run([sys.executable, SUBMIT, label] + list(cmd), cwd=self.cwd,
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def rss_lines(self):
        with open(os.path.join(self.out, "rss", "rss.txt")) as f:
            return f.read().splitlines()

    def env_txt(self):
        with open(os.path.join(self.cwd, "env.txt")) as f:
            return f.read().rstrip("\n")

    def test_records_rss_and_status(self):
        p = self.submit("base", sys.executable, "-c",
                        "b=bytearray(50*2**20); import sys; sys.exit(3)")
        self.assertEqual(p.returncode, 3)
        lines = self.rss_lines()
        self.assertEqual(len(lines), 1)
        bench, label, kb, status = lines[0].split(" ")
        self.assertEqual((bench, label, status), ("505.mcf_r", "base", "3"))
        self.assertGreaterEqual(int(kb), 50 * 1024)

    def test_appends_in_order(self):
        self.submit("cil", "true")
        self.submit("cil", "false")
        self.assertEqual([l.split(" ")[3] for l in self.rss_lines()], ["0", "1"])

    def test_missing_command(self):
        p = self.submit("base", "./no-such-command")
        self.assertEqual(p.returncode, 127)
        self.assertEqual(self.rss_lines()[0].split(" ")[3], "127")

    def test_pins(self):
        p = self.submit("base", "sh", "-c", "taskset -pc $$ | sed 's/.*: //' > env.txt")
        self.assertEqual(p.returncode, 0)
        self.assertEqual(self.env_txt(), "0")

    def test_allocs_sets_preload(self):
        self.submit("allocs", "sh", "-c", 'echo "$LD_PRELOAD $META_BASE" > env.txt')
        self.assertEqual(self.env_txt(), "%s/lib/liballocs_preload.so %s/meta"
                         % (self.tree, self.out))

    def test_base_does_not_preload(self):
        self.submit("base", "sh", "-c", 'echo "[${LD_PRELOAD-unset}]" > env.txt')
        self.assertEqual(self.env_txt(), "[unset]")

if __name__ == "__main__":
    unittest.main()
