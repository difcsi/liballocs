# Build cache for run.sh (sourced; functions only). With $BENCH_CACHE set,
# each label's builds are kept in $BENCH_CACHE/<label>-<key>/ and restored
# into a later run whose key is the same. The key is a hash of what the
# label's binaries are built from (bc_material); runcpu still checks its
# own option and binary hashes, and rebuilds if they don't match.
# An entry: MANIFEST (the key material, date, build status per benchmark),
# exe/<benchmark>/ (the label's binaries), liballocs-<label>.cfg (the config
# runcpu wrote its hashes into) and, for allocs, meta/ (META_BASE).

# environment the compilers read (run.sh sets META_BASE and PATH from <out>)
bc_env_vars="CC CPP CFLAGS CPPFLAGS LDFLAGS CPATH C_INCLUDE_PATH LIBRARY_PATH
 GCC_EXEC_PREFIX COMPILER_PATH LD_LIBRARY_PATH LD_PRELOAD ALLOCSCC_CC CIL_LIBDIR
 ELFTIN OCAMLPATH LIBALLOCSTOOL LIBALLOCS_USE_PRELOAD LIBALLOCS_BUILD
 LIBMALLOCHOOKS LIBRUNT CC_WRAPPER WRAPPER CC_DRIVER CC_IDENTIFY_ARGS"

bc_git () { git -c safe.directory='*' -C "$@"; }

bc_warn_off () {    # label dir cause fix
    echo "run.sh: warning: not reusing $1 builds: $2 $3 ($4 to enable the build cache)" 1>&2
}

# a clean checkout of its own (an empty submodule dir answers for its parent)
bc_clean () {       # label dir
    local top
    top="$(bc_git "$2" rev-parse --show-toplevel 2>/dev/null)" &&
        [ "$(realpath "$top")" = "$(realpath "$2")" ] ||
        { bc_warn_off "$1" "$2" "is not a git checkout" "use a git checkout"; return 1; }
    bc_git "$2" diff --quiet --ignore-submodules=all HEAD 2>/dev/null ||
        { bc_warn_off "$1" "$2" "has uncommitted changes" "commit them"; return 1; }
}

# what <label>'s binaries are built from, one item per line
bc_material () {    # label tree out cfg
    local label="$1" tree="$2" out="$3" cfg="$4" v d dirty
    echo "label $label"
    echo "config $(sha256sum < "$cfg" | cut -d' ' -f1)"
    echo "spec-version $(cat "$SPEC/version.txt")"
    echo "cc-version $(cc -dumpfullversion)"
    echo "cc-machine $(cc -dumpmachine)"
    echo "image ${CI_IMAGE_BUILT:-}"
    for v in $bc_env_vars; do
        [ -z "${!v+set}" ] || echo "env $v=${!v}"
    done
    case "$label" in
        cil)
            echo "tree $tree"
            for d in toolsub cil; do
                bc_clean cil "$tree/contrib/$d" || return 1
                echo "$d $(bc_git "$tree/contrib/$d" rev-parse HEAD)"
            done
            # how the tree builds cilpp
            bc_git "$tree" diff --quiet HEAD -- contrib/Makefile 2>/dev/null ||
                { bc_warn_off cil "$tree" "has uncommitted changes" "commit them"; return 1; }
            echo "contrib-makefile $(bc_git "$tree" rev-parse HEAD:contrib/Makefile)" ;;
        allocs)
            bc_clean allocs "$tree" || return 1
            dirty="$(bc_git "$tree" submodule foreach --quiet --recursive \
                'git diff --quiet --ignore-submodules=all HEAD || echo "$toplevel/$sm_path"')" ||
                { bc_warn_off allocs "$tree" "has submodules git can't check" "repair them"; return 1; }
            dirty="${dirty%%$'\n'*}"
            [ -z "$dirty" ] ||
                { bc_warn_off allocs "$dirty" "has uncommitted changes" "commit them"; return 1; }
            echo "tree $tree"
            echo "head $(bc_git "$tree" rev-parse HEAD)"
            # configure's output (untracked), read when allocscc links
            echo "build-config $(cat "$tree/config.mk" 2>/dev/null | sha256sum | cut -d' ' -f1)"
            # the checked-out commits, not the gitlinks; no describe names
            bc_git "$tree" submodule status --recursive | sed -E 's/^.//; s/ \(.*\)$//; s/^/submodule /'
            echo "out $out" ;;
    esac
}

bc_hash () { printf '%s\n' "$(cat)" | sha256sum | cut -c1-16; }

bc_key () {         # label tree out cfg
    local m
    m="$(bc_material "$@")" || return 1
    printf '%s\n' "$m" | bc_hash
}

bc_store_fail () {  # label cache tmp
    echo "run.sh: warning: $1: can't store builds in $2 (check its space and permissions)" 1>&2
    [ -z "$3" ] || rm -rf "$3"
}

# copy the label's builds out of <out>; prints "<count> <entry name>"
bc_store () {       # cache label out material
    local cache="$1" label="$2" out="$3" material="$4" key entry tmp d b f n=0 st
    key="$(printf '%s\n' "$material" | bc_hash)"
    entry="$cache/$label-$key"
    [ ! -e "$entry" ] || return 1
    tmp=
    mkdir -p "$cache" && tmp="$(mktemp -d "$cache/.tmp-$label-$key.XXXXXX")" || { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
    { printf '%s\n' "$material"; echo "created $(date -u +%FT%TZ)"; } > "$tmp/MANIFEST" ||
        { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
    for d in "$out"/benchspec/CPU/*/; do
        [ -d "$d" ] || continue
        b="$(basename "$d")"; st=failed
        for f in "$d"exe/*_base."$label"; do
            [ -f "$f" ] || continue
            mkdir -p "$tmp/exe/$b" && cp -a --reflink=auto "$f" "$tmp/exe/$b/" ||
                { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
            st=ok
        done
        [ $st = failed ] || n=$((n + 1))
        echo "build $b $st" >> "$tmp/MANIFEST"
    done
    [ $n -gt 0 ] || { rm -rf "$tmp"; return 1; }
    cp -a "$out/liballocs-$label.cfg" "$tmp/" || { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
    if [ "$label" = allocs ] && [ -d "$out/meta" ]; then
        cp -a --reflink=auto "$out/meta" "$tmp/meta" || { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
    fi
    # never over an entry that appeared meanwhile
    [ ! -e "$entry" ] && mv -T "$tmp" "$entry" 2>/dev/null || { rm -rf "$tmp"; return 1; }
    echo "$n $label-$key"
}

# copy an entry's builds into <out> (all, or those named); prints the
# benchmarks restored; on failure undoes what it copied
bc_restore () {     # entry out label [benchmark...]
    local entry="$1" out="$2" label="$3" d b f ok=1 done=()
    shift 3
    [ -f "$entry/MANIFEST" ] && [ -f "$entry/liballocs-$label.cfg" ] || return 1
    for d in "$entry"/exe/*/; do
        [ -d "$d" ] || continue
        b="$(basename "$d")"
        [ $# -eq 0 ] || [[ " $* " == *" $b "* ]] || continue
        done+=("$b")
        mkdir -p "$out/benchspec/CPU/$b/exe" &&
            cp -a --reflink=auto "$d". "$out/benchspec/CPU/$b/exe/" || { ok=; break; }
    done
    if [ -n "$ok" ]; then
        cp -a "$entry/liballocs-$label.cfg" "$out/" || ok=
    fi
    if [ -n "$ok" ] && [ "$label" = allocs ] && [ -d "$entry/meta" ]; then
        mkdir -p "$out/meta" && cp -a --reflink=auto "$entry/meta/." "$out/meta/" || ok=
    fi
    if [ -z "$ok" ]; then
        for b in "${done[@]}"; do
            for f in "$entry/exe/$b"/*; do rm -f "$out/benchspec/CPU/$b/exe/${f##*/}"; done
            rmdir "$out/benchspec/CPU/$b/exe" "$out/benchspec/CPU/$b" 2>/dev/null || true
        done
        rmdir "$out/benchspec/CPU" "$out/benchspec" 2>/dev/null || true
        rm -f "$out/liballocs-$label.cfg"
        [ "$label" != allocs ] || rm -rf "$out/meta"
        return 1
    fi
    touch "$entry/MANIFEST"
    [ ${#done[@]} -eq 0 ] || printf '%s\n' "${done[@]}"
}

# keep the <keep> most recently used entries of <label>
bc_evict () {       # cache label keep
    local m
    ls -td "$1/$2"-*/MANIFEST 2>/dev/null | grep -E "/$2-[0-9a-f]{16}/MANIFEST\$" |
        tail -n +$(($3 + 1)) | while read -r m; do rm -rf "${m%/MANIFEST}"; done
    # left by a store that was killed
    find "$1" -maxdepth 1 -name ".tmp-$2-*" -mmin +1440 -exec rm -rf {} + 2>/dev/null || true
}

# run.sh's hooks around a label's runcpu call: before restores (and points
# $cfg at the label's own config copy), after stores; both no-ops without
# $BENCH_CACHE, and neither fails the run
bc_before () {      # label tree out cfg-source benchmark...
    local label="$1" tree="$2" out="$3" src="$4" key r n
    bc_mat= bc_entry= bc_hit= bc_restored= bc_t0= bc_out="$out"
    [ -n "${BENCH_CACHE:-}" ] || return 0
    shift 4
    cfg="$out/liballocs-$label.cfg"
    cp "$src" "$cfg"
    bc_mat="$(bc_material "$label" "$tree" "$out" "$src")" || { bc_mat=; return 0; }
    key="$(printf '%s\n' "$bc_mat" | bc_hash)"
    bc_entry="$BENCH_CACHE/$label-$key"
    bc_t0="$(date +%s.%N)"
    if [ -d "$bc_entry" ]; then
        bc_hit=1
        if r="$(bc_restore "$bc_entry" "$out" "$label" "$@")"; then
            bc_restored="$r"
            n=$(printf "%s" "$r" | grep -c . || true)
            echo "run.sh: $label: $n build(s) reused from ${bc_entry##*/}, $(($# - n)) to build"
            return 0
        fi
        echo "run.sh: warning: $label: can't restore ${bc_entry##*/}, building instead (remove $bc_entry)" 1>&2
        cp "$src" "$cfg"
    fi
    echo "run.sh: $label: 0 build(s) reused, $# to build"
}

bc_after () {       # label (and what bc_before left)
    local label="$1" out="$bc_out" b rebuilt= r
    [ -n "${BENCH_CACHE:-}" ] && [ -n "$bc_mat" ] || return 0
    if [ -n "$bc_hit" ]; then
        # runcpu builds what it does not accept: a build dir, or newer binaries
        for b in $bc_restored; do
            if compgen -G "$out/benchspec/CPU/$b/build/build_base_$label.*" > /dev/null ||
                [ -n "$(find "$out/benchspec/CPU/$b/exe" -name "*_base.$label" -newermt "@$bc_t0" 2>/dev/null)" ]
            then rebuilt="$rebuilt $b"; fi
        done
        [ -z "$rebuilt" ] || echo "run.sh: warning: $label: runcpu rebuilt${rebuilt} restored from ${bc_entry##*/} (remove $bc_entry)" 1>&2
        return 0
    fi
    if r="$(bc_store "$BENCH_CACHE" "$label" "$out" "$bc_mat")"; then
        echo "run.sh: $label: stored ${r%% *} build(s) as ${r#* }"
        bc_evict "$BENCH_CACHE" "$label" "${BENCH_CACHE_KEEP:-3}"
    fi
    return 0
}
