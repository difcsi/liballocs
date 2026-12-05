## The weekly job

`.github/workflows/bench.yml` runs every Sunday at 02:17 UTC on the self-hosted
runner, in the CI container with the SPEC tree mounted read-only. It measures
the tip of Stephen's upstream master (`stephenrkell/liballocs`) at the `ci`
setting: it builds the tree as ci.yml does, runs `spec/run.sh`, and appends
one record to the history with `collect.py`. A tree that fails to build is
recorded as such rather than failing the job.

`workflow_dispatch` takes any `repo`, `ref` and `setting` (`ci`, `paper` or
`test`). Until the workflow is on master, a push to `bench-spec` also runs it,
on fork master at the `test` size. Dispatch and push runs are recorded but
marked as such, and never used as the baseline.

The history is `~/opt/liballocs-bench/results/liballocs.jsonl` (`/bench/results`
in the container). The run's output directory, `~/opt/liballocs-bench/scratch/run`,
holds SPEC binaries; it is removed after every run and never uploaded.

`check.py` decides whether the job is red and writes its table to the job
summary. Alerting (`--alert`) is off until the thresholds are calibrated, so
for now the check only goes red on an unreadable or empty history.

## Running a paper measurement

Run `run.sh` by hand at the `paper` setting (ref size, 5 iterations), on a
quiet machine, pinned with `BENCH_CORE` to a core nothing else uses:

    sg docker -c 'docker run --rm --user 1003 -e HOME=/tmp -e BENCH_CORE=5 \
        -v /usr/local/src/spec-cpu2017:/usr/local/src/spec-cpu2017:ro \
        -v $HOME/opt/liballocs-bench:$HOME/opt/liballocs-bench \
        -v $HOME/dev/liballocs:/w -w /w \
        localhost:5000/liballocs-ci:1 \
        bench/spec/run.sh paper $HOME/opt/liballocs-bench/trees/<tree> \
            $HOME/opt/liballocs-bench/scratch/paper'

The tree must already be built in the container (the job's build steps; git
there needs `git config --global --add safe.directory '*'`). Report the
numbers as "SPEC CPU2017 estimates": the runs are not reportable, and
`-march=native` ties them to this CPU. Remove the output directory afterwards.

## Dashboard publishing

The job writes the dashboard data to `~/opt/liballocs-bench/dash/liballocs.json`
with `export.py` and leaves a request file next to it. A host-side runner hook
pushes it to the private dashboard after the job ends; the job itself holds
no credentials.
