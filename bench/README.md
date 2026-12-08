# Benchmarks

`spec/` runs SPEC CPU2017 (rate, base tuning, one copy) against a liballocs
tree. SPEC itself is not here: it is read from an installed tree
(`/usr/local/src/spec-cpu2017`, or `$SPEC`), which is never written to.
All builds, runs and results go to the output directory.

Every figure in this file, the job summary and the dashboard comes from
non-reportable runs (`test` or `train` size, `-march=native`, one copy): they
are SPEC CPU® 2017 estimates, not official SPEC results. SPEC® and
SPEC CPU® are registered trademarks of the Standard Performance Evaluation
Corporation; see www.spec.org/cpu2017/. Anything published from here says so
too (SPEC's fair use rule), and the public job log carries no run times:
`collect.py` prints its record only when not appending to the history.

## Running

    bench/spec/run.sh <ci|paper|test> <liballocs-tree> <out-dir> [benchmark...]

| setting | size  | iterations |
|---------|-------|------------|
| `ci`    | train | 3          |
| `paper` | ref   | 5          |
| `test`  | test  | 1 (for development only) |

With no benchmarks given it runs 500.perlbench_r, 502.gcc_r, 505.mcf_r,
525.x264_r, 557.xz_r, 519.lbm_r, 538.imagick_r and 544.nab_r, built three
ways (see Labels), one runcpu call per label. `$BENCH_LABELS` picks a subset,
e.g. `BENCH_LABELS=base`. Each benchmark command is pinned to core
`$BENCH_CORE` (default 5; any `taskset -c` list), checked before anything
runs.

The `allocs` label preloads `<tree>/lib/liballocs_preload.so`, a link
through `<tree>/lib/outdir`, which points at `../build/opt`, `../build/debug`
or `../build/test`. If `allocs` is to run and `lib/outdir` is a link to
anything but an `opt` directory, run.sh refuses at `ci` and `paper` (exit 2,
before it does anything): the timings and RSS would be of the debug
(-O0, assertions on) runtime. Fix the tree with
`ln -sfn ../build/opt <tree>/lib/outdir` or a plain `make` in it; or set
`BENCH_ALLOW_NONOPT=1` to measure it anyway, with a warning. At `test` it
only warns (statuses are valid, numbers are not). A tree with no such link
is not checked.

The output directory is emptied first, so it must be new, empty, or one
run.sh made (marked by `.bench-out`); anything else is refused. It ends up
holding:

- `result/CPU2017.NNN.{intrate,fprate}.<size>.{csv,txt}`: runcpu's reports,
  one pair per label (NNN counts up in label order) and its logs
- `status.txt`: `<benchmark> <label> <status>` per benchmark and label, from
  the CSVs (`S` ok, `CE` build failed, `RE` run failed, `VE` wrong output)
- `rss/rss.txt`: `<benchmark> <label> <maxrss_kb> <exit_status>`, one line
  per benchmark command, in the order they ran; `<benchmark>` is `unknown`
  if the command ran outside a `NNN.name` dir; `<exit_status>` is 128+signal
  if it was killed, 127 if it could not be run
- `submit`: the submit wrapper, built from `spec/submit.c`
- SPEC's binaries, sources and run directories (`benchspec/`, `spec/`,
  `meta/`)

So never archive or upload `<out-dir>` itself: only `result/*.csv`,
`status.txt` and `rss/rss.txt` may leave the machine.

In the CI container, with the SPEC tree mounted read-only:

    sg docker -c 'docker run --rm --user 1003 -e HOME=/tmp \
        -v /usr/local/src/spec-cpu2017:/usr/local/src/spec-cpu2017:ro \
        -v $HOME/opt/liballocs-bench:$HOME/opt/liballocs-bench \
        -v <checkout>:/w -w /w \
        localhost:5000/liballocs-ci:1 \
        bench/spec/run.sh test $HOME/opt/liballocs-bench/trees/fork-master \
            $HOME/opt/liballocs-bench/scratch/t1 505.mcf_r'

Running the tree's own tests (`make -C tests`, a debug build) repoints its
`lib/outdir` at `../build/debug` and leaves it there: check
`readlink <tree>/lib/outdir` before measuring a tree by hand, and
`ln -sfn ../build/opt <tree>/lib/outdir` after running its tests.

505.mcf_r at `test` size takes about 15 s per label this way; all eight
benchmarks, three labels, 27 to 37 minutes (most of it building `cil`
and `allocs`).

## Labels

`spec/liballocs.cfg` is one config; runcpu's `--label` picks the compiler:

- `base`: plain gcc
- `cil`: gcc with the tree's CIL (`contrib/toolsub/cilpp`) as its
  preprocessor, no passes
- `allocs`: the tree's `allocscc`, run with `lib/liballocs_preload.so`
  preloaded and `META_BASE=<out-dir>/meta` (where allocscc put the
  metadata while building)

All three get the same flags: `-std=gnu99 -fgnu89-inline -m64`, the
same OPTIMIZE (`-O2 -g -march=native -fno-unsafe-math-optimizations
-fno-tree-loop-vectorize`) and the same portability flags (intrate:
`-fno-strict-aliasing -Wl,-z,muldefs`; the latter spelt `-Wl,` because
allocscc takes a bare `-z muldefs` apart). Only the driver differs (and
whatever it adds itself), so `allocs/cil` is liballocs' cost and
`cil/base` CIL's.

`spec/submit.c` is runcpu's `submit` for every label; run.sh compiles it
into `<out-dir>/submit` with `cc` at the start of each run. It pins itself
to `$BENCH_CORE`, forks, and the child execs the command (with
`LD_PRELOAD` and `META_BASE` set for `allocs` only, so liballocs is loaded
into the benchmark and nothing else). It then appends the command's peak
RSS (`ru_maxrss` from `wait4`) and exit status to `rss/rss.txt`. It is C
because a child's maxrss starts at the RSS of the process it was forked
from: a python wrapper put ~10 MB under every reading (`/bin/true` read
10292 kB; now 1312 kB). runcpu times the whole submit line, so the timed
region holds the benchmark plus one small fork/exec/wait4 and the
rss.txt append, the same for every label.

Lines per benchmark per iteration in `rss.txt` = commands in the run dir's
`speccmds.cmd`; at `test` size: perlbench 2, xz 12, the others 1.
525.x264_r adds one more per label, from generating its input (ldecod),
written while runcpu sets up the run dirs, before any timed run of that
label. A failing command ends its benchmark's run, so a failed benchmark
has fewer lines.

## Reusing builds

With `BENCH_CACHE=<dir>` set, run.sh keeps each label's builds in
`<dir>/<label>-<key>/` and restores them into a later run with the same
key, so runcpu does not build them again. Unset or empty, nothing changes.
The directory may not be, contain or be inside the tree, the SPEC install
or the output directory. The key is a hash of what the label's binaries
are built from, including the built tools that compile them; the material
is in clear in the entry's `MANIFEST`, so diffing two of them shows why
they differ:

| label    | key covers |
|----------|------------|
| all      | `spec/liballocs.cfg`, SPEC's `version.txt`, `cc -dumpfullversion` and `-dumpmachine`, the host CPU as gcc sees it (the `-m...` and `--param` cache-size flags `-march=native` expands to), `$CI_IMAGE_BUILT`, and the compiler variables of the environment if set (`CC`, `CPATH`, `LD_LIBRARY_PATH`, `CIL_LIBDIR`, ... see `buildcache.sh`) |
| `base`   | nothing more: not the tree |
| `cil`    | the tree's path, the checked-out commits of `contrib/toolsub` and `contrib/cil`, `contrib/Makefile` (how it builds cilpp), and the contents of the built cilpp and its wrapper scripts |
| `allocs` | the tree's path and `HEAD`, every submodule's checked-out commit (`git submodule status --recursive`), the output directory, and the contents of the built files allocscc uses: `config.mk`, `include/`, `lib/`, the metadata tools and scripts in `tools/`, `tools/lang/c/` (allocscc, its CIL plugins), the built CIL (cilly) and the contrib libraries the tools load |

Which built files those are was found with `strace -f -e trace=openat,execve`
on a cilpp compile and on an allocscc compile and link in the CI container:
a cilpp compile reads nothing else from the tree. Hashing them takes about
0.1 s for `cil` and 2 s for `allocs` (570 files, 0.9 GB, mostly the tools'
debug info). A built file the key needs that is missing means the tree is
not built: the label is not cached, with a warning.

The output directory is in the `allocs` key because the binaries differ
with it (their build ids do) and liballocs finds their metadata under
`META_BASE=<out-dir>/meta`, which the entry carries in `meta/`. runcpu
still checks its own option and binary hashes (kept in the entry's copy of
the config, `<out-dir>/liballocs-<label>.cfg`) and builds anything they
don't match.

A label whose tree, or a submodule it depends on, has uncommitted changes
to tracked files, or is not a git checkout, or whose key can't be worked
out (a command for it fails), is built as without the cache, with one
warning naming the cause. An entry that can't be restored, or whose
binaries runcpu builds again anyway, gives a warning naming it: remove it.
No failure of the cache stops a run.

Failed builds are not kept. When a later run builds a benchmark its entry
lacks (one that failed then, or one added to the list), the entry is
completed: a new entry with the old builds and the new ones, runcpu's
hashes for all of them (from that run's config copy, which held the old
ones and got the new) and, for `allocs`, the metadata of all of them, is
swapped in for the old one (`run.sh: <label>: completed <entry> with N
build(s)`). Entries are only ever added, swapped or removed whole, holding
`<dir>/.lock` (`flock`); a run that can't get the lock within a minute
builds without the cache, with a warning.

`BENCH_CACHE_LABELS` (default `base cil allocs`; unset or empty means
all three) names the labels whose builds are cached; the others build as
without the cache (`run.sh: <label>: not cached (not in
BENCH_CACHE_LABELS)`). A word that is not a label stops run.sh before it
does anything. `BENCH_CACHE_KEEP` (default 3; a whole number from 1 to
9999, anything else warns and means 3) entries are kept per label, the
most recently used. `rm -rf` of the cache directory is safe when no run is
using it.

The cache holds SPEC binaries and their metadata, kept until evicted: like
`<out-dir>`, never archive, upload or share it.

At `test` size, 505.mcf_r, 519.lbm_r, 544.nab_r and 557.xz_r make entries of
2 MB (`base`, `cil`) and 18 MB (`allocs`, 13 MB of it metadata); for all
eight benchmarks expect about 70 MB, 80 MB and several hundred MB
(502.gcc_r's `allocs` binary alone is 147 MB).

Those four benchmarks, all-fixes tree, machine mostly idle (runcpu's
seconds per label, builds and runs; the runs are ~40 s of it):

| label    | built | reused |
|----------|-------|--------|
| `base`   | 48 s  | 39 s   |
| `cil`    | 349 s | 39 s   |
| `allocs` | 86 s  | 39 s   |

run.sh as a whole: 487 s, then 122 s.

## Known failures (fork master, GCC 13, `test` size)

`base` builds and validates all eight.

| benchmark       | cil | allocs |
|-----------------|-----|--------|
| 500.perlbench_r | ok  | run fails: fatal SIGILL in its first command (liballocs traps syscalls with SIGILL; cause not looked into) |
| 502.gcc_r       | build fails: CIL takes a struct field named `thread_local` for the keyword and prints `__thread` | build fails: as for xz |
| 505.mcf_r       | ok  | run fails: SIGSEGV in liballocs' realloc hook (`arena_for_userptr`) when a big chunk is realloc'd; looks like what fix-realloc-moved-arena fixes |
| 525.x264_r      | ok  | build fails: as for xz |
| 557.xz_r        | ok  | build fails: allocscc's CIL rejects glibc's `_Float32` declarations in `stdlib.h` ("float32 only supported on machines where it is an alias for float"); hits every file built with `_GNU_SOURCE` |
| 519.lbm_r       | ok  | ok |
| 538.imagick_r   | ok  | build fails: as for xz |
| 544.nab_r       | ok  | build fails: the metadata tools (`allocsites`, `alloctypes`) abort on a libdwarfpp assertion (`iterator_base::offset_here`: `is_root_position()`) |

Under `allocs`, metadata generation (`tools/frametypes`) for 502.gcc_r's
147 MB binary (once it builds) ran for more than half an hour in one
observation and was not waited for; it is not profiled. The build cache
hides it on repeat runs.

## The weekly job

`.github/workflows/bench.yml` runs every Sunday at 02:17 UTC on the self-hosted
runner, in the CI container with the SPEC tree mounted read-only. It measures
the tip of Stephen's upstream master (`stephenrkell/liballocs`) at the `ci`
setting: it builds the tree as ci.yml does, runs `spec/run.sh`, and appends
one record to the history with `collect.py`. A tree that fails to build is
built once more (the same commands, incrementally: the job log says
`build failed once, retrying`), since the tree has a known `make -j` race
in a submodule; if that fails too, the run is recorded as a failed build
rather than failing the job.

The job sets `BENCH_CACHE=/bench/cache` (`~/opt/liballocs-bench/cache` on the
host; see "Reusing builds") and `BENCH_CACHE_LABELS="base cil"`, and the job
log shows each label's `run.sh: <label>: ... reused ...` and `stored ...`
lines. A typical week: the upstream commit is unchanged, so the run is
skipped; or it changed, so the tree is rebuilt, `base` is reused, `cil` is
reused unless toolsub or CIL changed, and `allocs` is built again. `allocs`
is not cached in the job: its key has the tree's `HEAD` and the contents of
the built tools, and a fresh build of the same commit does not give the same
tools, so an entry stored by the job could never be reused, only evicted.
So a rerun of the same commit (forced, or after a harness change) also builds
`allocs` again. The build retry has not yet fired in a real run: the fork's
tree has the fix for that race, and no weekly run of the upstream tree, which
lacks it, has happened yet.

`workflow_dispatch` takes any `repo`, `ref` and `setting` (`ci` or `test`; a
`paper` run would not finish within the job's 10 h limit, so it is done by
hand, see "Running a paper measurement"). The job runs only weekly or when
dispatched by hand from the Actions tab. Dispatched runs are recorded but
marked as such, and never used as the baseline.

Dispatch only trees you trust. The measured tree's build and its `allocscc`
run inside the job with `/bench` writable, so a hostile tree could append or
alter records in the history, change the dashboard data that the host hook
publishes, or plant binaries in the cached `base` and `cil` entries that later
runs of other trees reuse. It cannot reach the host beyond `/bench`. After
measuring a tree you do not trust, `rm -rf ~/opt/liballocs-bench/cache` (no
run must be using it) and check the history's last records by hand.

The history is `~/opt/liballocs-bench/results/liballocs.jsonl` (`/bench/results`
in the container), one JSON record per run: `schema` (1), `project`, `date`,
`repo`, `ref`, `commit` (full SHA of the measured tree), `scheduled` (false for
dispatched runs), `setting`, `core`, `harness` (below; records from before
it existed have none, read as `""`), `loadavg`, `liballocs_build` (`ok` or
`failed`), `harness_run` (`ok`; `failed` if `run.sh` exited non-zero or a label
left no results; `not-run` after a failed build; records from before it have
none, read as `ok`) and `benchmarks` (`{benchmark: {label: {status, time_s,
rss_kb}}}`). A record whose harness run failed keeps what results there are,
but is not a measurement: it is not skipped on, not in the baseline and not on
the dashboard. The run's output directory, `~/opt/liballocs-bench/scratch/run`,
holds SPEC binaries; it is removed after every run and never uploaded.

A run is skipped when nothing it would measure has changed. Before cloning or
building anything, the job resolves `ref` to a commit (`git ls-remote`; a branch
before a tag of that name, a full SHA as itself) and asks `unchanged.py` whether
the history already holds a record that counts: same `repo`, `ref`, `commit`,
`setting` and `harness`, a tree that built and a harness run that finished (a
failed build or run is always retried: a genuine failure comes back within
minutes, and one caused by the machine must not stick). For a scheduled run
only scheduled records count, so the weekly series (and the baseline, which is
made of scheduled runs) has every commit the weekly job sees, even one
dispatched by hand first; for a dispatched run any record counts. If one
does, every later step except the clean-up is skipped, the
job summary says `Skipped: unchanged since <date> (<commit>)` (the newest record
that counts) and the job is green. Otherwise the summary says why it ran
(`changed: ...`: no history, no earlier run of that repo/ref/setting, a new
commit, a changed harness, only an unscheduled run of this commit, or the last
run of this commit did not build or did not finish) and the tree is checked
out at exactly the resolved commit. To run anyway, dispatch with `force` set; the summary then
says `Forced: unchanged since ...`. A cancelled or timed-out run records nothing,
so it does not count either; the clean-up (removing the output directory)
runs after every run, skipped, cancelled or failed.

`harness` is `<git tree id of bench/spec>+<CI image build stamp>`: a change
under `spec/` (config, `run.sh`, `submit.c`, the log filter) or a rebuilt image
makes the next run happen on the same commit; changes to this README,
`collect.py`, `check.py`, `export.py` or the workflow do not. It does not cover
the workflow's own build commands, `BENCH_CORE` or the SPEC install either:
dispatch with `force` after changing those. Every dispatched run is subject to
skipping; only runs of `run.sh` by hand (calibration, the paper measurement
below) are not.

`check.py` decides whether the job is red and writes its table to the job
summary. The job runs it with `--alert` and `--threshold $BENCH_THRESHOLD`
(0.08, see "Calibration"); an unreadable or empty history is
red too. The steps after it (export, publishing request, clean-up) run either
way.

The rule. The newest record is checked against the earlier scheduled `ci`
records whose tree built and whose harness run finished:

- red regardless of history: the tree did not build (`liballocs build
  failed`); `run.sh` did not finish (`harness run failed`); a benchmark is
  `newly broken`: ok under all three labels in the last of those records,
  and not now (or missing from the run). An unfinished run is not checked for
  newly broken benchmarks.
- red once there is a baseline: `allocs/base` time or RSS above the
  baseline's median times 1 + T; RSS only where the new run's `base` peak RSS
  is at least 64 MB (`--rss-floor-kb`, default 65536; the table says
  `not checked (small)` where it is left out). T (`--threshold`) is set by calibration, see
  below. The baseline is the last 5 (`--window`) of those records with the
  same `harness` as the new one (records without `harness` form their own
  group); per benchmark a record counts only where all three labels are ok.
  With fewer than 5 the summary says `warming up (k/5): no time or rss check
  yet`, or `warming up after a harness change (k/5): ...` when the records
  are there but from another harness: a new harness or CI image starts its
  baseline afresh rather than being compared with the old one.
- a dispatched run, or any setting but `ci`, is never red: its summary
  says `not a scheduled ci run: informational`. So a dispatched run whose
  harness run failed ends green; the summary lists `harness run failed` and
  the record has it (`harness_run` `failed`: not measured).

Without `--alert` a red result reads `would fail (n)` and the job stays green.

runcpu's console output goes to `~/opt/liballocs-bench/scratch/run.log`, not
the job log: on a failed run it prints the failing commands' output and
environment. The job log shows only the exact progress and status lines that
`spec/logfilter.sh` lets through (runcpu's, and run.sh's own `run.sh: `
messages), with runcpu's timestamps and elapsed seconds cut off. The log is mode 600 and overwritten by the next run; it may contain
benchmark output and the job's environment (`run.sh` is started without the
runner's token variables), so never share, upload or paste it.

The first run (fork master ba70a34, `test`, machine otherwise idle at the
end) took 36 minutes: checkout 44 s (the measured tree and its submodules are
cloned afresh every run, since the bench scripts' checkout cleans the
workspace), build 7 min, `run.sh` 28 min, the rest seconds. Statuses:

| benchmark       | base | cil          | allocs       |
|-----------------|------|--------------|--------------|
| 500.perlbench_r | ok   | ok           | run-failed   |
| 502.gcc_r       | ok   | build-failed | build-failed |
| 505.mcf_r       | ok   | ok           | run-failed   |
| 519.lbm_r       | ok   | ok           | ok           |
| 525.x264_r      | ok   | ok           | build-failed |
| 538.imagick_r   | ok   | ok           | build-failed |
| 544.nab_r       | ok   | ok           | build-failed |
| 557.xz_r        | ok   | ok           | build-failed |

(the causes are under Known failures).

The upstream tip, 8a6c4ee, built and run by hand in the CI container at `test`
size, gave the same statuses cell for cell (base 8/8, cil 7/8, allocs 1/8 ok). It lacks the
fix for toolsub's `make -j` race, hence the job's build retry.

## Calibration

T = max(0.05, 2 × the largest spread), rounded up to a whole percent, where
a spread is max/min − 1 of one benchmark's `allocs/base` time or RSS overhead
over repeated runs of one commit on a quiet machine. T is set in one place:
the workflow's `BENCH_THRESHOLD`. The procedure is ten runs; `spread.py` prints
a T from 5 usable runs on, and below 5 marks it `provisional` and exits 1.

To calibrate (keep the workflow from running meanwhile, see "Running a paper
measurement"):

1. ten times, on one built tree, in the CI container as under "Running",
   from the checkout of this repository (the same commit, harness and core
   every time; `$B` is `~/opt/liballocs-bench`; a separate file, not the
   history):

       f=; bench/spec/run.sh ci <tree> $B/scratch/cal || f=--run-failed
       python3 bench/collect.py --out-dir $B/scratch/cal --repo <repo> --ref <ref> \
           --commit <sha> --setting ci --core 5 --harness <harness> --dispatch $f \
           --append $B/results/calibration.jsonl

   `--run-failed` records a run whose `run.sh` failed as not measured, as the
   job does, so `spread.py` leaves it out. `<harness>` is what the job
   computes (bench.yml, "Decide whether to run"), run in the container:
   `"$(git rev-parse HEAD:bench/spec)+${CI_IMAGE_BUILT:-unknown}"`; any
   constant works for `spread.py`, which only needs it the same in every
   record. After the last run, `rm -rf $B/scratch/cal`: it holds SPEC's
   binaries and output, like the job's run directory.

2. `python3 bench/spread.py $B/results/calibration.jsonl --markdown`:
   per benchmark, the runs with an overhead (all three labels ok) and the
   time and RSS spread, then `threshold: 0.NN` as the last line. It uses only
   `ci` records whose tree built and whose harness run finished, refuses
   (exit 2) records of more than one commit or harness, and with fewer than 5
   runs marks T `provisional` and exits 1. A benchmark whose median `base`
   RSS is under the floor (`--rss-floor-kb`, as in `check.py`) keeps its RSS
   spread, marked `not checked (small)`, but it takes no part in T. A
   benchmark far noisier than the rest is named: consider leaving it out of
   the red check rather than raising T for all;
3. put the printed threshold into `BENCH_THRESHOLD` in
   `.github/workflows/bench.yml`, and paste the table at the end of this
   section with the date and the commit.

Only benchmarks with all three labels ok get an overhead, a spread and a
time or RSS check. The weekly job measures the upstream tree, where today
only 519.lbm_r is ok under `allocs` (see the first run above), so only it is
checked for regressions until more of them build and run under `allocs`.

Caveat, found afterwards: the ten runs below were taken on a tree whose
`lib/outdir` pointed at the debug build (see "Running"), so the `allocs`
label ran the -O0, assertions-on runtime. The spreads, and the 8 % derived
from them, are of the debug runtime; the calibration is to be repeated on an
optimised build. Until then 8 % stays in force as a working value. The table
is what was measured.

Calibrated 2026-12-07: ten `ci` runs of one commit on a quiet machine (load
about 1 throughout), 2026-12-06 19:00 to 2026-12-07 01:39 UTC. The tree
measured was this fork's master with all its open fix branches applied (local
commit 8b2646e), because on master alone only one benchmark runs under
`allocs`; harness `6abae3b85749df691ed8ed7768de7ecccd34d049+2026-12-04T18:54:40Z`.
With the rule above the largest counted spread is 519.lbm_r's time, 4.0 %, so
T = 8 %. The spreads are estimates from our own runs:

| benchmark | runs | time spread | RSS spread |
|---|---|---|---|
| 500.perlbench_r | 5 | 1.4% | 3.6% |
| 502.gcc_r | 0 | not measured | not measured |
| 505.mcf_r | 10 | 1.6% | 0.9% |
| 519.lbm_r | 10 | 4.0% | 1.4% |
| 525.x264_r | 10 | 0.5% | 3.7% |
| 538.imagick_r | 10 | 3.2% | 17.8%, not checked (small) |
| 544.nab_r | 10 | 0.4% | 22.3%, not checked (small) |
| 557.xz_r | 10 | 1.2% | 0.7% |

538.imagick_r and 544.nab_r have a base peak RSS of only 17-18 MB; under
`allocs` theirs is 29-38 MB and moves by a few MB from run to run (liballocs'
own start-up memory), a large fraction of a small number, so their RSS
spreads would have set T at 45 %. Rather than raise T for all, RSS is checked
only where the base peak RSS is at least 64 MB; their time is still checked,
and their time spreads are among the smallest. 502.gcc_r in every run and
500.perlbench_r in half of them did not complete under `allocs` at the train
size, so they have no or fewer measurements: mostly assertion failures of the
debug runtime (two fixes are open as pull requests on this fork), plus one
failure of 502.gcc_r that is not debug-only: it installs its own SIGBUS
handler, which displaces the runtime's. Calibrate again on an optimised build,
and when those are fixed or the fix branches are merged.

## Running a paper measurement

Run `run.sh` by hand at the `paper` setting (ref size, 5 iterations), on a
quiet machine, pinned with `BENCH_CORE` to a core nothing else uses, not the
weekly job's core 5:

    sg docker -c 'docker run --rm --user 1003 -e HOME=/tmp -e BENCH_CORE=3 \
        -v /usr/local/src/spec-cpu2017:/usr/local/src/spec-cpu2017:ro \
        -v $HOME/opt/liballocs-bench:$HOME/opt/liballocs-bench \
        -v <checkout>:/w -w /w \
        localhost:5000/liballocs-ci:1 \
        bench/spec/run.sh paper $HOME/opt/liballocs-bench/trees/<tree> \
            $HOME/opt/liballocs-bench/scratch/paper'

`<checkout>` is any checkout of this repository that has `bench/`. The tree
must already be built in the container (the job's build steps; git
there needs `git config --global --add safe.directory '*'`). Report the
numbers as "SPEC CPU2017 estimates": the runs are not reportable, and
`-march=native` ties them to this CPU. Before removing the output directory,
copy out what is kept: `result/` (the CSV and text reports) and `rss/rss.txt`.
Nothing else in it may leave the machine.

A paper run takes the best part of a day. Keep the workflow from running
meanwhile, and during calibration runs: disable it (the Actions page,
"Disable workflow"; enable it again after) or at least avoid Sunday 02:17
UTC and do not dispatch it, since a job building and running SPEC
next to the measurement disturbs both.

## Dashboard publishing

The job writes the dashboard data to `~/opt/liballocs-bench/dash/liballocs.json`
with `export.py` and leaves a request file next to it. A host-side runner hook
pushes it to the private dashboard after the job ends; the job itself holds
no credentials.

## Relation to the 2015 numbers

Kell, "Towards a dynamic object model within Unix processes" (Onward!
2015), §4.4, measured the SPEC CPU2006 benchmarks written only in C and not
using complex numbers (eleven: bzip2, gcc, gobmk, h264ref, hmmer, lbm, mcf,
milc, perlbench, sjeng, sphinx3) at `test` size, median of three runs on a
laptop (i7-2640M, Ubuntu 12.10). Columns: "normal" time, the time of an
allocscc-built binary with liballocs loaded, and of the same binary without
liballocs ("no-load"). All eleven built and validated; overheads were
mostly under 10%, with gcc +88% and perlbench +23%. The optimisation level
is not stated, nor whether "normal" went through CIL.

Here: CPU2017 instead (perlbench, gcc, mcf, x264, xz,
lbm, imagick, nab), the `allocs` label is the paper's liballocs column, and
`base` is its "normal". `cil` is new: it separates CIL's own effect, which
the paper folds into "normal" vs liballocs. There is no no-load label (an
allocscc build without the preload still runs under allocsld; add one if
that split is wanted). Times are runcpu's per-iteration times, and the
iteration counts are 3 (`ci`) and 5 (`paper`), not 3 runs at `test` size.

## How it stays out of the SPEC tree

runcpu wants a writable `$SPEC/config` and `$SPEC/tmp` before it has read
`output_root`, so `run.sh` builds a shadow top in `<out-dir>/spec`
(symlinks into the install plus its own `tmp`, `config`, `result`) and runs
from there. runcpu also writes binary hashes back into its config, so it
gets a copy in `<out-dir>`.
