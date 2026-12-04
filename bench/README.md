# Benchmarks

`spec/` runs SPEC CPU2017 (rate, base tuning, one copy) against a liballocs
tree. SPEC itself is not here: it is read from an installed tree
(`/usr/local/src/spec-cpu2017`, or `$SPEC`), which is never written to.
All builds, runs and results go to the output directory.

## Running

    bench/spec/run.sh <ci|paper|test> <liballocs-tree> <out-dir> [benchmark...]

| setting | size  | iterations |
|---------|-------|------------|
| `ci`    | train | 3          |
| `paper` | ref   | 5          |
| `test`  | test  | 1 (for development only) |

With no benchmarks given it runs 500.perlbench_r, 502.gcc_r, 505.mcf_r,
525.x264_r, 557.xz_r, 519.lbm_r, 538.imagick_r and 544.nab_r. The output
directory is emptied first, so it must be new, empty, or one run.sh made
(marked by `.bench-out`); anything else is refused. runcpu's reports end up in `<out-dir>/result/`
(`CPU2017.*.csv`, `.txt`, and the log). Each run is pinned to core
`$BENCH_CORE` (default 5).

In the CI container, with the SPEC tree mounted read-only:

    sg docker -c 'docker run --rm --user 1003 \
        -v /usr/local/src/spec-cpu2017:/usr/local/src/spec-cpu2017:ro \
        -v $HOME/opt/liballocs-bench:$HOME/opt/liballocs-bench \
        -v $HOME/dev/liballocs/.claude/worktrees/bench-spec:/w -w /w \
        localhost:5000/liballocs-ci:1 \
        bench/spec/run.sh test $HOME/opt/liballocs-bench/trees/fork-master \
            $HOME/opt/liballocs-bench/scratch/t1 505.mcf_r'

505.mcf_r at `test` size takes about 15 s end to end this way.

## Labels

`spec/liballocs.cfg` is one config; runcpu's `--label` picks the compiler:

- `base`: plain gcc
- `cil`: gcc through CIL, no liballocs (not yet defined)
- `allocs`: allocscc, run with liballocs (not yet defined)

`run.sh` runs `base` only for now.

## How it stays out of the SPEC tree

runcpu wants a writable `$SPEC/config` and `$SPEC/tmp` before it has read
`output_root`, so `run.sh` builds a shadow top in `<out-dir>/spec`
(symlinks into the install plus its own `tmp`, `config`, `result`) and runs
from there. runcpu also writes binary hashes back into its config, so it
gets a copy in `<out-dir>`.
