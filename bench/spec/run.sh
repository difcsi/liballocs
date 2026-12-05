#!/bin/bash
# Run SPEC CPU2017 on a liballocs tree, writing only under <out-dir>.
# usage: run.sh <ci|paper|test> <liballocs-tree> <out-dir> [benchmark...]
# Builds and runs each benchmark three ways (labels base, cil, allocs; or
# just those in $BENCH_LABELS), each run pinned to core $BENCH_CORE by
# submit.c, which also appends its peak RSS to <out-dir>/rss/rss.txt.
# With $BENCH_CACHE set, reuses builds kept there (see buildcache.sh), of the
# labels in $BENCH_CACHE_LABELS (default all three).
# Exits 0 if runcpu produced results, even if some benchmarks failed.

set -e

SPEC=${SPEC:-/usr/local/src/spec-cpu2017}
here="$(dirname "$(realpath "$0")")"
. "$here/buildcache.sh"

usage () { echo "run.sh: usage: $0 <ci|paper|test> <liballocs-tree> <out-dir> [benchmark...]" 1>&2; exit 2; }
[ $# -ge 3 ] || usage
setting="$1"; tree="$(realpath "$2")"; out="$3"; shift 3

case "$setting" in
    ci)    size=train; iterations=3 ;;
    paper) size=ref;   iterations=5 ;;
    test)  size=test;  iterations=1 ;;
    *) usage ;;
esac
labels="${BENCH_LABELS:-base cil allocs}"
core="${BENCH_CORE:-5}"
for label in $labels; do
    case "$label" in
        base) ;;
        cil|allocs)
            for f in lib/liballocs_preload.so tools/lang/c/bin/allocscc \
                    contrib/toolsub/cilpp/bin/cilpp-cflags; do
                [ -e "$tree/$f" ] || \
                    { echo "run.sh: $tree is not a built liballocs tree (no $f)" 1>&2; exit 2; }
            done ;;
        *) echo "run.sh: unknown label $label (base, cil or allocs)" 1>&2; exit 2 ;;
    esac
done
for label in ${BENCH_CACHE_LABELS:-base cil allocs}; do
    case "$label" in
        base|cil|allocs) ;;
        *) echo "run.sh: unknown label $label in BENCH_CACHE_LABELS (base, cil or allocs)" 1>&2; exit 2 ;;
    esac
done
taskset -c "$core" true 2>/dev/null || \
    { echo "run.sh: can't pin to core '$core' (BENCH_CORE): not a usable cpu here" 1>&2; exit 2; }
[ $# -gt 0 ] || set -- 500.perlbench_r 502.gcc_r 505.mcf_r 525.x264_r 557.xz_r \
    519.lbm_r 538.imagick_r 544.nab_r

# only ever empty a new or empty dir, or one we made (it has the marker),
# and never one overlapping the tree or the SPEC install
[ -n "$out" ] || usage
out="$(realpath -m "$out")"
refuse () { echo "run.sh: refusing to empty $out: $1" 1>&2; exit 2; }
# and keep the build cache out of all three
[ -z "${BENCH_CACHE:-}" ] || BENCH_CACHE="$(realpath -m "$BENCH_CACHE")"
c="${BENCH_CACHE%/}"
refuse_cache () { echo "run.sh: refusing BENCH_CACHE $BENCH_CACHE: $1" 1>&2; exit 2; }
o="${out%/}"     # so that / contains everything
for p in "$tree" "$(realpath -m "$SPEC")"; do
    case "$out/" in "$p"/*) refuse "inside $p" ;; esac
    case "$p/" in "$o"/*) refuse "contains $p" ;; esac
    [ -n "${BENCH_CACHE:-}" ] || continue
    case "$BENCH_CACHE/" in "$p"/*) refuse_cache "inside $p" ;; esac
    case "$p/" in "$c"/*) refuse_cache "contains $p" ;; esac
done
if [ -n "${BENCH_CACHE:-}" ]; then
    case "$BENCH_CACHE/" in "$o"/*) refuse_cache "inside $out, which is emptied" ;; esac
fi
if [ -e "$out" ] && [ -n "$(ls -A "$out")" ] && [ ! -e "$out/.bench-out" ]; then
    refuse "not empty and not made by run.sh (no .bench-out)"
fi
rm -rf "$out" && mkdir -p "$out/result" "$out/rss" && touch "$out/.bench-out"
# runcpu writes hashes back into its config, so give it a copy
cp "$here/liballocs.cfg" "$out/liballocs.cfg"
# the submit wrapper, built per run: it must be small (see submit.c)
cc -O2 -o "$out/submit" "$here/submit.c" || \
    { echo "run.sh: can't compile $here/submit.c" 1>&2; exit 2; }

# runcpu writes temporaries under $SPEC/tmp or $SPEC/config before it reads
# output_root, so run it from a shadow top: links into the read-only
# install, with our own tmp, config and result
top="$out/spec"
mkdir -p "$top/tmp" "$top/config" "$top/result"
for f in "$SPEC"/*; do
    [ -e "$top/${f##*/}" ] || ln -s "$f" "$top/${f##*/}"
done
ln -s "$SPEC/config/flags" "$top/config/flags"

export BENCH_TREE="$tree" BENCH_OUT="$out" BENCH_CORE="$core" \
    BENCH_SUBMIT="$out/submit"
# what shrc sets up; shrc itself refuses a tree whose config/ we can't write
export SPEC="$top" PATH="$top/bin:$PATH" SPECPERLLIB="$top/bin/lib:$top/bin"
cd "$out"

# status.txt: <benchmark> <label> <status>, one line per benchmark run, from
# the CSV's full results table (S ok, CE build, RE run, VE validate failed;
# the first failing iteration's status, else S)
status () {
    awk -F, -v label="$1" '
        /^"Full Results Table"/ { t = 1; next }
        /^"/ { t = 0 }
        t && /^[0-9][0-9][0-9]\./ && $6 != "NR" {
            if (!($1 in st)) order[n++] = $1
            if (st[$1] == "" || st[$1] == "S") st[$1] = $6
        }
        END { for (i = 0; i < n; i++) print order[i], label, st[order[i]] }' "${@:2}"
}

for label in $labels; do
    before=$(ls "$out"/result/*.csv 2>/dev/null || true)
    # allocscc writes metadata under META_BASE as it builds; the runs read it
    if [ "$label" = allocs ]; then export META_BASE="$out/meta"; else unset META_BASE; fi
    cfg="$out/liballocs.cfg"
    bc_before $label "$tree" "$out" "$here/liballocs.cfg" "$@"
    runcpu --config="$cfg" --action=validate --noreportable \
        --output_format=csv,txt --tune=base --copies=1 \
        --size=$size --iterations=$iterations --label=$label "$@" \
        || echo "run.sh: runcpu exited $? for label $label" 1>&2
    bc_after $label
    mapfile -t new < <(ls "$out"/result/*.csv 2>/dev/null | grep -vxF "$before" || true)
    if [ ${#new[@]} -gt 0 ]; then status "$label" "${new[@]}" >> "$out/status.txt"
    else echo "run.sh: no results for label $label" 1>&2; failed=1; fi
done
exit ${failed:-0}
