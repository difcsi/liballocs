# Tests for spec/buildcache.sh. Run: cd bench && python3 -m unittest test_buildcache -v

import fcntl, os, shutil, stat, subprocess, tempfile, time, unittest

LIB = os.path.join(os.path.dirname(os.path.realpath(__file__)), "spec", "buildcache.sh")
RUN = os.path.join(os.path.dirname(os.path.realpath(__file__)), "spec", "run.sh")

# what a built tree has that git does not (see bc_built in buildcache.sh)
BUILT = {
    "contrib/toolsub/cilpp/src/cilpp": "cilpp\n",
    "contrib/toolsub/cilpp/bin/cilpp-wrapper": "#!/bin/sh\n",
    "contrib/toolsub/wrapper/bin/wrapper": "#!/bin/sh\n",
    "config.mk": "CFLAGS := -O2\n",
    "include/liballocs_config.h": "#define X 1\n",
    "lib/liballocs_preload.so": "preload\n",
    "lib/liballocs_dummyweaks.so": "dummyweaks\n",
    "tools/Makefile.meta": "all:\n",
    "tools/.libs/alloctypes": "alloctypes\n",
    "tools/lang/c/bin/allocscc": "#!/usr/bin/env python3\n",
    "contrib/cil/_build/install/default/bin/cilly": "cilly\n",
}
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
        for k in ("BENCH_CACHE", "BENCH_CACHE_KEEP", "BENCH_CACHE_LABELS", "CI_IMAGE_BUILT"):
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
        for path, text in BUILT.items():
            write(os.path.join(t, path), text)
        os.symlink("../src/cilpp", os.path.join(t, "contrib/toolsub/cilpp/bin/cilpp"))
        return t

    def fake_cc(self, version="13.3.0", target="-march=znver3 -mtune=znver3"):
        # a cc on PATH whose answers the test picks; an empty one fails
        d = os.path.join(self.tmp.name, "fakecc")
        os.makedirs(d, exist_ok=True)
        write(os.path.join(d, "cc"), f"""#!/bin/sh
case "$1" in
    -dumpfullversion) [ -n "{version}" ] && echo "{version}" || exit 1 ;;
    -dumpmachine) echo x86_64-linux-gnu ;;
    -march=native) echo ' "/usr/libexec/gcc/x86_64-linux-gnu/13/cc1" "-E" {target} "-"' 1>&2 ;;
esac
""")
        os.chmod(os.path.join(d, "cc"), 0o755)
        self.env["PATH"] = d + ":" + os.environ["PATH"]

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

    def listing(self):
        # entries, not the lock
        return sorted(n for n in os.listdir(self.cache) if n != ".lock")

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
        self.assertEqual(self.listing(), [os.path.basename(entry)])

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
        self.assertEqual(self.listing(),
                         sorted([names[0], names[3], names[4], cil]))

    # run.sh's hooks

    def hooks(self, out, cache, *benchmarks, after="true", label="base", extra=None):
        env = dict(self.env, **(extra or {}))
        if cache is not None:
            env["BENCH_CACHE"] = cache
        script = ('cfg="$3/liballocs.cfg"; bc_before "$@"; echo "cfg=$cfg"; '
                  + after + '; bc_after "$1"')
        return self.sh(script, label, self.tree, out, self.cfg, *benchmarks, env=env)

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

    def test_cache_labels_pick_the_cached_labels(self):
        build = ('mkdir -p "$3/benchspec/CPU/505.mcf_r/exe" && '
                 'echo bin > "$3/benchspec/CPU/505.mcf_r/exe/mcf_r_base.base"')
        os.makedirs(self.out)
        rc, so, se = self.hooks(self.out, self.cache, "505.mcf_r", after=build,
                                extra={"BENCH_CACHE_LABELS": "cil  allocs"})
        self.assertEqual((rc, se), (0, ""))
        self.assertEqual(so, "run.sh: base: not cached (not in BENCH_CACHE_LABELS)\n"
                         f"cfg={self.out}/liballocs.cfg\n")
        self.assertFalse(os.path.exists(self.cache))
        self.assertFalse(os.path.exists(os.path.join(self.out, "liballocs-base.cfg")))
        for labels in ("base cil", "", None):
            shutil.rmtree(self.out); shutil.rmtree(self.cache, ignore_errors=True)
            os.makedirs(self.out)
            extra = {} if labels is None else {"BENCH_CACHE_LABELS": labels}
            rc, so, se = self.hooks(self.out, self.cache, "505.mcf_r", after=build, extra=extra)
            self.assertEqual((rc, se), (0, ""), labels)
            self.assertRegex(so.splitlines()[-1],
                             r"^run\.sh: base: stored 1 build\(s\) as base-[0-9a-f]{16}$")

    def test_cache_labels_validated_first(self):
        env = dict(self.env, BENCH_LABELS="base", BENCH_CORE="0")
        for cache in (None, self.cache):
            for v, bad in (("base frob", "frob"), ("cil,allocs", "cil,allocs"),
                           ("$(touch x)", "$(touch")):
                env.pop("BENCH_CACHE", None)
                if cache:
                    env["BENCH_CACHE"] = cache
                env["BENCH_CACHE_LABELS"] = v
                p = subprocess.run([RUN, "test", self.tree, self.out], env=env,
                                   capture_output=True, text=True, cwd=self.tmp.name)
                self.assertEqual((p.returncode, p.stdout), (2, ""), v)
                self.assertEqual(p.stderr, f"run.sh: unknown label {bad} in BENCH_CACHE_LABELS "
                                 "(base, cil or allocs)\n")
                self.assertFalse(os.path.exists(self.out))
                self.assertFalse(os.path.exists(self.cache))
                self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "x")))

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
        self.assertEqual(self.listing(), [name])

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

    # fix round 1

    def entries(self, label, n, first=0):
        self.fake_out(self.out, label)
        names = []
        for i in range(first, first + n):
            rc, so, se = self.store(label, f"m{i}\n")
            names.append(so.split()[1])
            os.utime(os.path.join(self.cache, names[-1], "MANIFEST"), (2000 + i, 2000 + i))
        return names

    def test_evict_failure_does_not_abort(self):
        names = self.entries("base", 5)
        ro = os.path.join(self.cache, names[0], "exe", "505.mcf_r")
        os.chmod(ro, stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(lambda: os.path.exists(ro) and os.chmod(ro, stat.S_IRWXU))
        rc, so, se = self.sh('set -e; bc_evict "$1" base 3; echo REACHED', self.cache)
        self.assertEqual((rc, so), (0, "REACHED\n"))
        self.assertEqual(len(se.splitlines()), 1, se)
        self.assertRegex(se, r"^run\.sh: warning: base: can't remove 1 old cache entry: "
                         + os.path.join(self.cache, names[0]) + r" \(.*\) \(remove it by hand\)\n$")
        self.assertEqual(self.listing(), sorted(names[0:1] + names[2:]))

    def test_keep_must_be_a_positive_number(self):
        names = self.entries("base", 3)
        pwned = os.path.join(self.tmp.name, "pwned")
        for v in ("0", "-1", "abc", "3x", "08", "a[$(touch " + pwned + ")]", ""):
            rc, so, se = self.sh('set -e; bc_evict "$1" base "$2"; echo REACHED', self.cache, v)
            self.assertEqual((rc, so), (0, "REACHED\n"), v)
            self.assertEqual(se, f"run.sh: warning: BENCH_CACHE_KEEP={v} is not a whole number "
                             "from 1 to 9999 (set it to one): keeping 3\n")
            self.assertEqual(self.listing(), sorted(names), v)
            self.assertFalse(os.path.exists(pwned))
        names += self.entries("base", 2, first=3)   # 5 now
        self.sh('bc_evict "$1" base abc', self.cache)
        self.assertEqual(len(self.listing()), 3)

    def test_cil_key_follows_built_cilpp(self):
        base, cil, allocs = self.key("base"), self.key("cil"), self.key("allocs")
        write(os.path.join(self.tree, "contrib/toolsub/cilpp/src/cilpp"), "rebuilt cilpp\n")
        self.assertNotEqual(cil, self.key("cil"))
        self.assertEqual((base, allocs), (self.key("base"), self.key("allocs")))
        cil = self.key("cil")
        write(os.path.join(self.tree, "contrib/toolsub/wrapper/bin/wrapper"), "#!/bin/bash\n")
        self.assertNotEqual(cil, self.key("cil"))

    def test_allocs_key_follows_built_tools(self):
        cil = self.key("cil")
        for path in ("lib/liballocs_preload.so", "tools/.libs/alloctypes", "tools/Makefile.meta",
                     "tools/lang/c/bin/allocscc", "include/liballocs_config.h",
                     "contrib/cil/_build/install/default/bin/cilly"):
            k = self.key("allocs")
            write(os.path.join(self.tree, path), "rebuilt\n")
            self.assertNotEqual(k, self.key("allocs"), path)
        self.assertEqual(cil, self.key("cil"))
        rc, so, se = self.sh('bc_material "$@"', "allocs", self.tree, self.out, self.cfg)
        self.assertIn("built lib/liballocs_preload.so ", so)

    def test_missing_built_artefact_disables_cache(self):
        for label, path in (("allocs", "tools/lang/c/bin/allocscc"),
                            ("cil", "contrib/toolsub/cilpp/src/cilpp")):
            os.remove(os.path.join(self.tree, path))
            rc, so, se = self.sh('bc_key "$@"', label, self.tree, self.out, self.cfg)
            self.assertEqual((rc, so), (1, ""))
            # a dangling bin/cilpp names the link
            p = path if label == "allocs" else "contrib/toolsub/cilpp/bin/cilpp"
            self.assertEqual(se, f"run.sh: warning: not reusing {label} builds: {self.tree}/{p} "
                             "is missing (build the tree to enable the build cache)\n")
        self.key("base")

    def test_key_follows_target_flags(self):
        self.fake_cc(target="-march=znver3 --param l2-cache-size=512 -mtune=znver3")
        k = self.key("base")
        rc, so, se = self.sh('bc_material "$@"', "base", self.tree, self.out, self.cfg)
        self.assertIn("target -march=znver3 --param=l2-cache-size=512 -mtune=znver3\n", so)
        self.fake_cc(target="-march=znver3 --param l2-cache-size=1024 -mtune=znver3")
        self.assertNotEqual(k, self.key("base"))

    def test_failing_key_command_disables_cache(self):
        self.fake_cc(version="")
        rc, so, se = self.sh('bc_key "$@"', "base", self.tree, self.out, self.cfg)
        self.assertEqual((rc, so), (1, ""))
        self.assertEqual(se, "run.sh: warning: not reusing base builds: `cc -dumpfullversion` "
                         "failed or printed nothing (fix it to enable the build cache)\n")
        self.fake_cc()
        self.key("base")
        os.remove(os.path.join(self.tmp.name, "spec", "version.txt"))
        rc, so, se = self.sh('bc_key "$@"', "base", self.tree, self.out, self.cfg)
        self.assertEqual((rc, so), (1, ""))
        self.assertEqual(len(se.splitlines()), 1)
        self.assertIn("version.txt", se)
        self.assertTrue(se.startswith("run.sh: warning: not reusing base builds: "))

    def test_failing_git_disables_cache(self):
        d = os.path.join(self.tmp.name, "fakegit")
        real = subprocess.run(["sh", "-c", "command -v git"], capture_output=True,
                              text=True).stdout.strip()
        write(os.path.join(d, "git"), f"""#!/bin/sh
for a; do [ "$a" = status ] && {{ echo "fatal: broken" 1>&2; exit 128; }}; done
exec {real} "$@"
""")
        os.chmod(os.path.join(d, "git"), 0o755)
        self.env["PATH"] = d + ":" + os.environ["PATH"]
        rc, so, se = self.sh('bc_key "$@"', "allocs", self.tree, self.out, self.cfg)
        self.assertEqual((rc, so), (1, ""))
        self.assertEqual(len(se.splitlines()), 1, se)
        self.assertTrue(se.startswith("run.sh: warning: not reusing allocs builds: "), se)
        self.assertNotIn("fatal", se)

    def build(self, label, *benchmarks):
        # what runcpu leaves for each benchmark it builds
        s = []
        for b in benchmarks:
            name = b.split(".")[1][:-2]
            s.append(f'mkdir -p "$3/benchspec/CPU/{b}/exe" "$3/meta/{b}" && '
                     f'echo {b} > "$3/benchspec/CPU/{b}/exe/{name}_r_base.{label}" && '
                     f'echo "{b}=base={label}:" >> "$3/liballocs-{label}.cfg" && '
                     f'echo m > "$3/meta/{b}/m-meta.so"')
        return " && ".join(s) or "true"

    def fresh_out(self):
        subprocess.run(["rm", "-rf", self.out], check=True)
        os.makedirs(self.out)

    def test_entry_completed_when_more_built(self):
        self.fresh_out()
        two, three = ("505.mcf_r", "519.lbm_r"), ("505.mcf_r", "519.lbm_r", "544.nab_r")
        rc, so, se = self.hooks(self.out, self.cache, *two, label="allocs",
                                after=self.build("allocs", *two))
        self.assertEqual(se, "")
        name = so.splitlines()[-1].split()[-1]
        entry = os.path.join(self.cache, name)
        self.fresh_out()
        rc, so, se = self.hooks(self.out, self.cache, *three, label="allocs",
                                after=self.build("allocs", "544.nab_r"))
        self.assertEqual((rc, se), (0, ""))
        self.assertEqual(so.splitlines(), [
            f"run.sh: allocs: 2 build(s) reused from {name}, 1 to build",
            f"cfg={self.out}/liballocs-allocs.cfg",
            f"run.sh: allocs: completed {name} with 1 build(s)"])
        self.assertEqual(sorted(os.listdir(os.path.join(entry, "exe"))), list(three))
        self.assertIn("build 544.nab_r ok\n", read(os.path.join(entry, "MANIFEST")).decode())
        self.assertEqual(self.listing(), [name])
        self.fresh_out()
        rc, so, se = self.hooks(self.out, self.cache, *three, label="allocs")
        self.assertEqual((rc, se), (0, ""))
        self.assertEqual(so.splitlines(), [
            f"run.sh: allocs: 3 build(s) reused from {name}, 0 to build",
            f"cfg={self.out}/liballocs-allocs.cfg"])
        cfg = read(os.path.join(self.out, "liballocs-allocs.cfg")).decode()
        for b in three:
            self.assertIn(f"{b}=base=allocs:\n", cfg)
            self.assertEqual(read(os.path.join(self.out, "meta", b, "m-meta.so")), b"m\n")
            self.assertTrue(os.path.exists(os.path.join(self.out, "benchspec/CPU", b, "exe")))

    def hold_lock(self):
        os.makedirs(self.cache, exist_ok=True)
        f = open(os.path.join(self.cache, ".lock"), "a")
        fcntl.flock(f, fcntl.LOCK_EX)
        return f

    def test_completion_waits_for_the_lock(self):
        self.fresh_out()
        two = ("505.mcf_r", "519.lbm_r")
        rc, so, se = self.hooks(self.out, self.cache, *two, after=self.build("base", *two))
        name = so.splitlines()[-1].split()[-1]
        entry = os.path.join(self.cache, name)
        out2 = os.path.join(self.tmp.name, "out2")
        os.makedirs(out2)
        lock = self.hold_lock()
        env = dict(self.env, BENCH_CACHE=self.cache)
        script = ('cfg="$3/liballocs.cfg"; bc_before "$@"; ' + self.build("base", "544.nab_r")
                  + '; bc_after "$1"')
        p = subprocess.Popen(["bash", "-c", ". \"$0\"; " + script, LIB, "base", self.tree, out2,
                              self.cfg, *two, "544.nab_r"], env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        time.sleep(2)
        self.assertIsNone(p.poll())
        self.assertEqual(sorted(os.listdir(os.path.join(entry, "exe"))), list(two))
        lock.close()
        so, se = p.communicate(timeout=30)
        self.assertEqual(se, "")
        self.assertIn(f"run.sh: base: completed {name} with 1 build(s)\n", so)
        self.assertEqual(len(os.listdir(os.path.join(entry, "exe"))), 3)

    def test_lock_timeout_proceeds_uncached(self):
        self.fresh_out()
        rc, so, se = self.hooks(self.out, self.cache, "505.mcf_r",
                                after=self.build("base", "505.mcf_r"))
        out2 = os.path.join(self.tmp.name, "out2")
        os.makedirs(out2)
        lock = self.hold_lock()
        self.addCleanup(lock.close)
        rc, so, se = self.hooks(out2, self.cache, "505.mcf_r", extra={"BC_LOCK_WAIT": "1"})
        self.assertEqual(rc, 0)
        self.assertEqual(se, f"run.sh: warning: base: can't lock {self.cache}/.lock within 1 s, "
                         "building without the cache (check for a stuck run.sh)\n")
        self.assertEqual(so, f"cfg={out2}/liballocs-base.cfg\n")
        self.assertEqual(read(os.path.join(out2, "liballocs-base.cfg")), read(self.cfg))
        self.assertFalse(os.path.exists(os.path.join(out2, "benchspec")))

    def test_cache_in_tree_or_spec_refused(self):
        spec = os.path.join(self.tmp.name, "spec")
        env = dict(self.env, BENCH_LABELS="base", BENCH_CORE="0")
        for cache, why in ((os.path.join(self.tree, "cache"), "inside " + self.tree),
                           (self.tree, "inside " + self.tree),
                           (os.path.join(spec, "c"), "inside " + spec),
                           (self.tmp.name, "contains " + self.tree)):
            env["BENCH_CACHE"] = cache
            p = subprocess.run([RUN, "test", self.tree, self.out], env=env,
                               capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stdout), (2, ""), cache)
            self.assertEqual(p.stderr, f"run.sh: refusing BENCH_CACHE {cache}: {why}\n")
            self.assertFalse(os.path.exists(self.out))

if __name__ == "__main__":
    unittest.main()
