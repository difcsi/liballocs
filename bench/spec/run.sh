#!/bin/bash
# Run SPEC CPU2017 on a liballocs tree, writing only under <out-dir>.
# usage: run.sh <ci|paper|test> <liballocs-tree> <out-dir> [benchmark...]
# Exits 0 if runcpu produced results, even if some benchmarks failed.

set -e

SPEC=${SPEC:-/usr/local/src/spec-cpu2017}
here="$(dirname "$(realpath "$0")")"

usage () { echo "usage: $0 <ci|paper|test> <liballocs-tree> <out-dir> [benchmark...]" 1>&2; exit 2; }
[ $# -ge 3 ] || usage
setting="$1"; tree="$(realpath "$2")"; out="$3"; shift 3

case "$setting" in
    ci)    size=train; iterations=3 ;;
    paper) size=ref;   iterations=5 ;;
    test)  size=test;  iterations=1 ;;
    *) usage ;;
esac
[ $# -gt 0 ] || set -- 500.perlbench_r 502.gcc_r 505.mcf_r 525.x264_r 557.xz_r \
    519.lbm_r 538.imagick_r 544.nab_r

# only ever empty a new or empty dir, or one we made (it has the marker),
# and never one overlapping the tree or the SPEC install
[ -n "$out" ] || usage
out="$(realpath -m "$out")"
refuse () { echo "$0: refusing to empty $out: $1" 1>&2; exit 2; }
o="${out%/}"     # so that / contains everything
for p in "$tree" "$(realpath -m "$SPEC")"; do
    case "$out/" in "$p"/*) refuse "inside $p" ;; esac
    case "$p/" in "$o"/*) refuse "contains $p" ;; esac
done
if [ -e "$out" ] && [ -n "$(ls -A "$out")" ] && [ ! -e "$out/.bench-out" ]; then
    refuse "not empty and not made by run.sh (no .bench-out)"
fi
rm -rf "$out" && mkdir -p "$out/result" "$out/rss" && touch "$out/.bench-out"
# runcpu writes hashes back into its config, so give it a copy
cp "$here/liballocs.cfg" "$out/liballocs.cfg"

# runcpu writes temporaries under $SPEC/tmp or $SPEC/config before it reads
# output_root, so run it from a shadow top: links into the read-only
# install, with our own tmp, config and result
top="$out/spec"
mkdir -p "$top/tmp" "$top/config" "$top/result"
for f in "$SPEC"/*; do
    [ -e "$top/${f##*/}" ] || ln -s "$f" "$top/${f##*/}"
done
ln -s "$SPEC/config/flags" "$top/config/flags"

export BENCH_TREE="$tree" BENCH_OUT="$out" BENCH_CORE="${BENCH_CORE:-5}"
# what shrc sets up; shrc itself refuses a tree whose config/ we can't write
export SPEC="$top" PATH="$top/bin:$PATH" SPECPERLLIB="$top/bin/lib:$top/bin"
cd "$out"

for label in base; do
    before=$(ls "$out"/result/*.csv 2>/dev/null | wc -l)
    runcpu --config="$out/liballocs.cfg" --action=validate --noreportable \
        --output_format=csv,txt --tune=base --copies=1 \
        --size=$size --iterations=$iterations --label=$label "$@" \
        || echo "runcpu exited $? for label $label" 1>&2
    [ "$(ls "$out"/result/*.csv 2>/dev/null | wc -l)" -gt "$before" ] || \
        { echo "no results for label $label" 1>&2; exit 1; }
done
