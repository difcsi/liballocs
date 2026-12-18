#!/bin/sh
# Pass through only the exact progress and status lines of run.sh's console
# (stdin): runcpu also dumps failed commands' output and environment, which
# must not reach a public log. Each pattern is anchored at both ends; -a, so
# a NUL byte drops only its own line, not the whole output. Timestamps and
# elapsed seconds are cut from what passes: the log is public, and they would
# give unlabelled per-benchmark run times (SPEC's fair use rule).
B='[0-9]{3}\.[a-z0-9_]+'          # benchmark
L='(base|cil|allocs)'             # label
S='(test|train|refrate)'          # workload size as runcpu names it
T='\[[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\]'
N='[0-9]+'
LC_ALL=C grep -a -E \
    -e "^  Building $B base $L: \(build_base_$L\.[0-9]{4}\) $T\$" \
    -e "^  Setting up $B $S base $L \($N cop(y|ies)\): run_base_${S}_$L\.[0-9]{4}\$" \
    -e "^  Running $B $S base $L \($N cop(y|ies)\) $T\$" \
    -e "^Build (successes|errors) for (intrate|fprate): (None|$B\(base(; [A-Z]{2})?\)(, $B\(base(; [A-Z]{2})?\))*)\$" \
    -e "^\*\*\* Error building $B base\$" \
    -e "^(Success|Error): ${N}x$B( ${N}x$B)*\$" \
    -e "^runcpu finished at [0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}; $N total seconds elapsed\$" \
    -e "^$B: copy $N non-zero return code \(exit code=$N, signal=$N\)\$" \
    -e '^run\.sh: [ -~]*$' |
    LC_ALL=C sed -E "s/ $T\$//; s/; $N total seconds elapsed\$//"
