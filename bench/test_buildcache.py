# Tests for spec/buildcache.sh. Run: cd bench && python3 -m unittest test_buildcache -v

import os, subprocess, tempfile, time, unittest

LIB = os.path.join(os.path.dirname(os.path.realpath(__file__)), "spec", "buildcache.sh")
CFG = os.path.join(os.path.dirname(os.path.realpath(__file__)), "spec", "liballocs.cfg")

def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)

def read(path):
    with open(path, "rb") as f:
        return f.read()

class BuildCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        # no user or system git config: no signing, a fixed identity
        self.env = dict(os.environ, HOME=t, GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
                        SPEC=os.path.join(t, "spec"))
        for k in ("BENCH_CACHE", "BENCH_CACHE_KEEP", "CI_IMAGE_BUILT"):
            self.env.pop(k, None)
        write(os.path.join(t, "spec", "version.txt"), "1.0.2\n")
        self.cfg = os.path.join(t, "liballocs.cfg")
        write(self.cfg, read(CFG).decode())
        self.cache = os.path.join(t, "cache")
        self.out = os.path.join(t, "out")
        self.tree = self.make_tree("tree")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, d, *args):
        subprocess.run(["git", "-C", d, "-c", "protocol.file.allow=always"] + list(args),
                       env=self.env, check=True, capture_output=True)

    def commit(self, d, path, text):
        write(os.path.join(d, path), text)
        self.git(d, "add", path)
        self.git(d, "commit", "-q", "-m", path)

    def make_tree(self, name):
        # a tree with the three kinds of submodule: toolsub and cil (the
        # cil label's), and one only allocs depends on
        t = os.path.join(self.tmp.name, name)
        for sub in ("toolsub", "cil", "elftin"):
            o = os.path.join(self.tmp.name, "origin-" + sub)
            if not os.path.exists(o):
                self.git(self.tmp.name, "init", "-q", o)
                self.commit(o, "README", sub + "\n")
        self.git(self.tmp.name, "init", "-q", t)
        self.commit(t, "src/alloc.c", "int x;\n")
        self.commit(t, "contrib/Makefile", "all:\n")
        for sub in ("toolsub", "cil", "elftin"):
            self.git(t, "submodule", "add", "-q", os.path.join(self.tmp.name, "origin-" + sub),
                     "contrib/" + sub)
        self.git(t, "commit", "-q", "-m", "submodules")
        return t

    def sh(self, script, *args, env=None):
        p = subprocess.run(["bash", "-c", ". \"$0\"; " + script, LIB] + list(args),
                           env=env or self.env, capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr

    def key(self, label, tree=None, out=None, cfg=None):
        rc, so, se = self.sh('bc_key "$@"', label, tree or self.tree, out or self.out,
                             cfg or self.cfg)
        self.assertEqual((rc, se), (0, ""))
        self.assertRegex(so, r"^[0-9a-f]{16}\n$")
        return so.strip()

    def fake_out(self, out, label, built=("505.mcf_r",), failed=("557.xz_r",)):
        # runcpu's layout after a label's run: exe/ holds every label's binaries
        for b in built:
            name = b.split(".")[1][:-2]
            for l in (label, "other"):
                p = os.path.join(out, "benchspec", "CPU", b, "exe", f"{name}_r_base.{l}")
                write(p, f"{b} {l} binary\n")
                os.utime(p, (1000000000, 1000000000))
        for b in failed:
            os.makedirs(os.path.join(out, "benchspec", "CPU", b, "build"), exist_ok=True)
        write(os.path.join(out, f"liballocs-{label}.cfg"), "cfg\n__HASH__\nhashes\n")
        if label == "allocs":
            write(os.path.join(out, "meta", out.lstrip("/"), "mcf_r_base.allocs-meta.so"),
                  "meta\n")

    def store(self, label, material="m\n", out=None):
        return self.sh('bc_store "$@"', self.cache, label, out or self.out, material)

    # keys

    def test_base_key_ignores_tree(self):
        other = self.make_tree("tree2")
        self.commit(other, "src/alloc.c", "int y;\n")
        self.assertEqual(self.key("base"), self.key("base", tree=other))
        self.assertEqual(self.key("base"), self.key("base", tree="/nonexistent"))

    def test_base_key_changes_with_config(self):
        k = self.key("base")
        with open(self.cfg, "a") as f:
            f.write("# changed\n")
        self.assertNotEqual(k, self.key("base"))

    def test_key_changes_with_spec_version_and_image(self):
        k = self.key("base")
        self.env["CI_IMAGE_BUILT"] = "2026-12-01"
        k2 = self.key("base")
        write(os.path.join(self.tmp.name, "spec", "version.txt"), "1.1.0\n")
        self.assertEqual(len({k, k2, self.key("base")}), 3)

    def test_cil_key_follows_toolsub_and_cil(self):
        base, cil = self.key("base"), self.key("cil")
        self.commit(os.path.join(self.tree, "contrib", "cil"), "fix.ml", "x\n")
        self.assertEqual(base, self.key("base"))
        cil2 = self.key("cil")
        self.assertNotEqual(cil, cil2)
        self.commit(os.path.join(self.tree, "contrib", "toolsub"), "fix.ml", "x\n")
        self.assertNotEqual(cil2, self.key("cil"))

    def test_cil_key_ignores_other_tree_changes(self):
        k = self.key("cil")
        self.commit(self.tree, "src/alloc.c", "int y;\n")
        self.commit(os.path.join(self.tree, "contrib", "elftin"), "fix.c", "x\n")
        self.assertEqual(k, self.key("cil"))
        # but not how the tree builds cilpp
        self.commit(self.tree, "contrib/Makefile", "all: cilpp\n")
        self.assertNotEqual(k, self.key("cil"))

    def test_allocs_key_follows_tree_head(self):
        k = self.key("allocs")
        self.commit(self.tree, "src/alloc.c", "int y;\n")
        self.assertNotEqual(k, self.key("allocs"))

    def test_allocs_key_follows_build_config(self):
        k = self.key("allocs")
        write(os.path.join(self.tree, "config.mk"), "CFLAGS := -O0\n")
        self.assertNotEqual(k, self.key("allocs"))

    def test_allocs_key_follows_submodule(self):
        k = self.key("allocs")
        # a local commit, not recorded in the superproject: the real HEAD counts
        self.commit(os.path.join(self.tree, "contrib", "elftin"), "fix.c", "x\n")
        self.assertNotEqual(k, self.key("allocs"))

    def test_allocs_key_includes_out_dir(self):
        self.assertNotEqual(self.key("allocs"), self.key("allocs", out=self.out + "-b"))
        self.assertEqual(self.key("cil"), self.key("cil", out=self.out + "-b"))

    def test_key_follows_tree_path(self):
        # the cil and allocs compilers are named by path in the config
        other = os.path.join(self.tmp.name, "moved")
        subprocess.run(["cp", "-a", self.tree, other], check=True)
        self.assertNotEqual(self.key("cil"), self.key("cil", tree=other))
        self.assertNotEqual(self.key("allocs"), self.key("allocs", tree=other))

    def test_material_is_readable(self):
        rc, so, se = self.sh('bc_material "$@"', "allocs", self.tree, self.out, self.cfg)
        self.assertEqual(rc, 0)
        self.assertIn("spec-version 1.0.2\n", so)
        self.assertIn(f"out {self.out}\n", so)
        self.assertIn(" contrib/elftin\n", so)

    def test_dirty_tree_disables_cache_with_warning(self):
        write(os.path.join(self.tree, "src", "alloc.c"), "int z;\n")
        rc, so, se = self.sh('bc_key "$@"', "allocs", self.tree, self.out, self.cfg)
        self.assertEqual((rc, so), (1, ""))
        self.assertEqual(se, f"run.sh: warning: not reusing allocs builds: {self.tree} has "
                         "uncommitted changes (commit them to enable the build cache)\n")
        self.key("cil")    # not what cil depends on
        self.key("base")
        cil = os.path.join(self.tree, "contrib", "cil")
        write(os.path.join(cil, "README"), "changed\n")
        for label in ("cil", "allocs"):
            rc, so, se = self.sh('bc_key "$@"', label, self.tree, self.out, self.cfg)
            self.assertEqual((rc, so), (1, ""))
            self.assertIn(" has uncommitted changes (", se)
        rc, so, se = self.sh('bc_key "$@"', "cil", self.tree, self.out, self.cfg)
        self.assertEqual(se, f"run.sh: warning: not reusing cil builds: {cil} has "
                         "uncommitted changes (commit them to enable the build cache)\n")

    def test_dirty_submodule_disables_allocs_cache(self):
        write(os.path.join(self.tree, "contrib", "elftin", "README"), "changed\n")
        rc, so, se = self.sh('bc_key "$@"', "allocs", self.tree, self.out, self.cfg)
        self.assertEqual((rc, so), (1, ""))
        self.assertIn(os.path.join(self.tree, "contrib", "elftin") + " has uncommitted", se)
        self.key("cil")

    def test_not_a_git_tree_disables_cache_with_warning(self):
        plain = os.path.join(self.tmp.name, "plain")
        os.makedirs(os.path.join(plain, "contrib", "toolsub"))
        os.makedirs(os.path.join(plain, "contrib", "cil"))
        for label, d in (("cil", os.path.join(plain, "contrib", "toolsub")), ("allocs", plain)):
            rc, so, se = self.sh('bc_key "$@"', label, plain, self.out, self.cfg)
            self.assertEqual((rc, so), (1, ""))
            self.assertEqual(se, f"run.sh: warning: not reusing {label} builds: {d} is not a git "
                             "checkout (use a git checkout to enable the build cache)\n")
        self.key("base", tree=plain)

    def test_uninitialised_submodule_is_not_the_superproject(self):
        # git -C on an empty submodule dir would answer for the superproject
        t = self.make_tree("tree3")
        self.git(t, "submodule", "deinit", "-q", "-f", "contrib/cil")
        rc, so, se = self.sh('bc_key "$@"', "cil", t, self.out, self.cfg)
        self.assertEqual((rc, so), (1, ""))
        self.assertIn(os.path.join(t, "contrib", "cil") + " is not a git checkout", se)

    # entries

    def test_store_then_restore_roundtrip(self):
        self.fake_out(self.out, "allocs")
        rc, so, se = self.store("allocs", "material\n")
        self.assertEqual((rc, se), (0, ""))
        n, name = so.split()
        self.assertEqual(n, "1")
        entry = os.path.join(self.cache, name)
        self.assertRegex(name, r"^allocs-[0-9a-f]{16}$")
        out2 = os.path.join(self.tmp.name, "out2")
        os.makedirs(out2)
        rc, so, se = self.sh('bc_restore "$@"', entry, out2, "allocs")
        self.assertEqual((rc, so, se), (0, "505.mcf_r\n", ""))
        for rel in ("benchspec/CPU/505.mcf_r/exe/mcf_r_base.allocs", "liballocs-allocs.cfg",
                    "meta" + self.out + "/mcf_r_base.allocs-meta.so"):
            a, b = os.path.join(self.out, rel), os.path.join(out2, rel)
            self.assertEqual(read(a), read(b), rel)
        exe = "benchspec/CPU/505.mcf_r/exe/mcf_r_base.allocs"
        self.assertEqual(os.stat(os.path.join(out2, exe)).st_mtime, 1000000000)
        # only this label's binaries
        self.assertEqual(os.listdir(os.path.join(out2, "benchspec/CPU/505.mcf_r/exe")),
                         ["mcf_r_base.allocs"])
        self.assertFalse(os.path.exists(os.path.join(entry, "exe", "557.xz_r")))

    def test_base_entry_has_no_meta(self):
        self.fake_out(self.out, "base")
        rc, so, se = self.store("base")
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(os.path.join(self.cache, so.split()[1], "meta")))

    def test_store_does_not_overwrite(self):
        self.fake_out(self.out, "base")
        rc, so, se = self.store("base")
        self.assertEqual(rc, 0)
        entry = os.path.join(self.cache, so.split()[1])
        before = read(os.path.join(entry, "MANIFEST"))
        write(os.path.join(self.out, "benchspec/CPU/505.mcf_r/exe/mcf_r_base.base"), "new\n")
        rc, so, se = self.store("base")
        self.assertEqual((rc, so), (1, ""))
        self.assertEqual(read(os.path.join(entry, "MANIFEST")), before)
        self.assertEqual(read(os.path.join(entry, "exe/505.mcf_r/mcf_r_base.base")),
                         b"505.mcf_r base binary\n")
        self.assertEqual(sorted(os.listdir(self.cache)), [os.path.basename(entry)])

    def test_store_skips_failed_benchmarks(self):
        self.fake_out(self.out, "cil")
        rc, so, se = self.store("cil", "the material\n")
        entry = os.path.join(self.cache, so.split()[1])
        self.assertEqual(os.listdir(os.path.join(entry, "exe")), ["505.mcf_r"])
        m = read(os.path.join(entry, "MANIFEST")).decode()
        self.assertIn("the material\n", m)
        self.assertIn("build 505.mcf_r ok\n", m)
        self.assertIn("build 557.xz_r failed\n", m)

    def test_store_nothing_built_stores_nothing(self):
        self.fake_out(self.out, "cil", built=())
        rc, so, se = self.store("cil")
        self.assertEqual((rc, so, se), (1, "", ""))
        self.assertFalse(os.path.exists(self.cache) and os.listdir(self.cache))

    def test_evicts_oldest_beyond_keep(self):
        self.fake_out(self.out, "base")
        names = []
        for i in range(5):
            rc, so, se = self.store("base", f"m{i}\n")
            names.append(so.split()[1])
            os.utime(os.path.join(self.cache, names[-1], "MANIFEST"), (2000 + i, 2000 + i))
        self.fake_out(self.out, "cil")
        rc, so, se = self.store("cil")
        cil = so.split()[1]
        os.utime(os.path.join(self.cache, cil, "MANIFEST"), (1000, 1000))
        # using the oldest makes it the most recently used
        out2 = os.path.join(self.tmp.name, "out2")
        os.makedirs(out2)
        self.assertEqual(self.sh('bc_restore "$@"', os.path.join(self.cache, names[0]),
                                 out2, "base")[0], 0)
        rc, so, se = self.sh('bc_evict "$@"', self.cache, "base", "3")
        self.assertEqual((rc, so, se), (0, "", ""))
        self.assertEqual(sorted(os.listdir(self.cache)),
                         sorted([names[0], names[3], names[4], cil]))

    # run.sh's hooks

    def hooks(self, out, cache, *benchmarks, after="true"):
        env = dict(self.env)
        if cache is not None:
            env["BENCH_CACHE"] = cache
        script = ('cfg="$3/liballocs.cfg"; bc_before "$@"; echo "cfg=$cfg"; '
                  + after + '; bc_after "$1"')
        return self.sh(script, "base", self.tree, out, self.cfg, *benchmarks, env=env)

    def test_cache_unset_is_a_noop(self):
        os.makedirs(self.out)
        for cache in (None, ""):
            rc, so, se = self.hooks(self.out, cache, "505.mcf_r")
            self.assertEqual((rc, so, se), (0, f"cfg={self.out}/liballocs.cfg\n", ""))
            self.assertEqual(os.listdir(self.out), [])
        self.assertFalse(os.path.exists(self.cache))

    def test_miss_stores_then_hit_reuses(self):
        os.makedirs(self.out)
        build = ('mkdir -p "$3/benchspec/CPU/505.mcf_r/exe" && '
                 'echo bin > "$3/benchspec/CPU/505.mcf_r/exe/mcf_r_base.base"')
        rc, so, se = self.hooks(self.out, self.cache, "505.mcf_r", "557.xz_r", after=build)
        self.assertEqual((rc, se), (0, ""))
        lines = so.splitlines()
        self.assertEqual(lines[0], "run.sh: base: 0 build(s) reused, 2 to build")
        self.assertEqual(lines[1], f"cfg={self.out}/liballocs-base.cfg")
        self.assertRegex(lines[2], r"^run\.sh: base: stored 1 build\(s\) as base-[0-9a-f]{16}$")
        name = lines[2].split()[-1]
        self.assertEqual(read(os.path.join(self.cache, name, "liballocs-base.cfg")),
                         read(self.cfg))
        out2 = os.path.join(self.tmp.name, "out2")
        os.makedirs(out2)
        rc, so, se = self.hooks(out2, self.cache, "505.mcf_r", "557.xz_r")
        self.assertEqual((rc, se), (0, ""))
        self.assertEqual(so.splitlines(), [
            f"run.sh: base: 1 build(s) reused from {name}, 1 to build",
            f"cfg={out2}/liballocs-base.cfg"])
        self.assertEqual(read(os.path.join(out2, "benchspec/CPU/505.mcf_r/exe/mcf_r_base.base")),
                         b"bin\n")

    def test_rebuilt_after_restore_warns(self):
        os.makedirs(self.out)
        self.fake_out(self.out, "base", failed=())
        rc, so, se = self.store("base", self.sh('bc_material "$@"', "base", self.tree,
                                                self.out, self.cfg)[1])
        name = so.split()[1]
        out2 = os.path.join(self.tmp.name, "out2")
        os.makedirs(out2)
        rebuild = 'touch "$3/benchspec/CPU/505.mcf_r/exe/mcf_r_base.base"'
        rc, so, se = self.hooks(out2, self.cache, "505.mcf_r", after=rebuild)
        entry = os.path.join(self.cache, name)
        self.assertEqual(se, f"run.sh: warning: base: runcpu rebuilt 505.mcf_r restored from "
                         f"{name} (remove {entry})\n")
        self.assertEqual(sorted(os.listdir(self.cache)), [name])

    def test_bad_entry_falls_back(self):
        os.makedirs(self.out)
        self.fake_out(self.out, "base", failed=())
        material = self.sh('bc_material "$@"', "base", self.tree, self.out, self.cfg)[1]
        name = self.store("base", material)[1].split()[1]
        entry = os.path.join(self.cache, name)
        os.remove(os.path.join(entry, "liballocs-base.cfg"))
        out2 = os.path.join(self.tmp.name, "out2")
        os.makedirs(out2)
        rc, so, se = self.hooks(out2, self.cache, "505.mcf_r")
        self.assertEqual(rc, 0)
        self.assertEqual(se, f"run.sh: warning: base: can't restore {name}, building instead "
                         f"(remove {entry})\n")
        self.assertEqual(so.splitlines()[0], "run.sh: base: 0 build(s) reused, 1 to build")
        # back to a clean start
        self.assertFalse(os.path.exists(os.path.join(out2, "benchspec")))
        self.assertEqual(read(os.path.join(out2, "liballocs-base.cfg")), read(self.cfg))

if __name__ == "__main__":
    unittest.main()
