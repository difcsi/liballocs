# Build cache for run.sh (sourced; functions only). With $BENCH_CACHE set,
# each label's builds are kept in $BENCH_CACHE/<label>-<key>/ and restored
# into a later run whose key is the same; only the labels in
# $BENCH_CACHE_LABELS (default all three, checked by run.sh). The key is a
# hash of what the label's binaries are built from (bc_material): sources,
# the built tools that compile them, the compiler and the cpu; runcpu still
# checks its own option and binary hashes, and rebuilds if they don't match.
# An entry: MANIFEST (the key material, dates, build status per benchmark),
# exe/<benchmark>/ (the label's binaries), liballocs-<label>.cfg (the config
# runcpu wrote its hashes into) and, for allocs, meta/ (META_BASE).
# Entries are only ever added, swapped or removed whole, holding
# $BENCH_CACHE/.lock (waiting up to $BC_LOCK_WAIT, default 60 s).
# Nothing here fails the run: any failure is one "run.sh: warning:" line
# and the label is built as without the cache.

# environment the compilers read (run.sh sets META_BASE and PATH from <out>)
bc_env_vars () {
    echo CC CPP CFLAGS CPPFLAGS LDFLAGS CPATH C_INCLUDE_PATH LIBRARY_PATH \
        GCC_EXEC_PREFIX COMPILER_PATH LD_LIBRARY_PATH LD_PRELOAD ALLOCSCC_CC \
        CIL_LIBDIR ELFTIN OCAMLPATH LIBALLOCSTOOL LIBALLOCS_USE_PRELOAD \
        LIBALLOCS_BUILD LIBMALLOCHOOKS LIBRUNT CC_WRAPPER WRAPPER CC_DRIVER \
        CC_IDENTIFY_ARGS
}

bc_git () { git -c safe.directory='*' -C "$@"; }

bc_warn () { echo "run.sh: warning: $*" 1>&2; }

# a tool's message, fit for a run.sh: line
bc_ascii () { printf '%s' "$1" | head -n 1 | tr -cd ' -~'; }

bc_warn_off () {    # label what fix
    bc_warn "not reusing $1 builds: $2 ($3 to enable the build cache)"
}

# a command's output, which must be there
bc_get () {         # label what command...
    local label="$1" what="$2" v
    shift 2
    v="$("$@" 2>/dev/null)" && [ -n "$v" ] ||
        { bc_warn_off "$label" "\`$what\` failed or printed nothing" "fix it"; return 1; }
    printf '%s\n' "$v"
}

# the target flags gcc derives from -march=native (cpu model, features,
# cache sizes), as cc1 gets them
bc_target () {
    local l
    l="$(cc -march=native -### -E -x c /dev/null 2>&1)" || return 1
    printf '%s\n' "$l" | grep -m 1 '/cc1"\? ' | tr ' ' '\n' | tr -d '"' | awk '
        p { printf "%s--param=%s", s, $0; s = " "; p = 0; next }
        $0 == "--param" { p = 1; next }
        /^(-m|--param=)/ { printf "%s%s", s, $0; s = " " }'
}

# a clean checkout of its own (an empty submodule dir answers for its parent)
bc_clean () {       # label dir
    local top rc
    top="$(bc_git "$2" rev-parse --show-toplevel 2>/dev/null)" &&
        [ "$(realpath "$top")" = "$(realpath "$2")" ] ||
        { bc_warn_off "$1" "$2 is not a git checkout" "use a git checkout"; return 1; }
    bc_git "$2" diff --quiet --ignore-submodules=all HEAD 2>/dev/null; rc=$?
    case $rc in
        0) ;;
        1) bc_warn_off "$1" "$2 has uncommitted changes" "commit them"; return 1 ;;
        *) bc_warn_off "$1" "\`git -C $2 diff HEAD\` failed" "fix it"; return 1 ;;
    esac
}

bc_find () {        # dir find-predicates...: files (or links to files) under dir
    find "$@" \( -type f -o -xtype f \) ! -path '*/__pycache__/*' -print0 2>/dev/null
}

# the built files a label's compiler runs, loads or reads from the tree
# (traced with strace -f -e openat,execve on a cilpp compile and an
# allocscc compile and link); run in the tree
bc_built_files () { # label
    case "$1" in
        cil)
            bc_find contrib/toolsub/cilpp/bin -maxdepth 1
            bc_find contrib/toolsub/wrapper/bin -maxdepth 1 ;;
        allocs)
            bc_find config.mk
            bc_find include
            bc_find lib -maxdepth 1
            bc_find tools -maxdepth 1 ! -name '*.o' ! -name '*.lo'
            bc_find tools/.libs -maxdepth 1 ! -name '*.o'
            bc_find tools/lang/c/bin
            bc_find tools/lang/c -mindepth 2 -maxdepth 2 -name '*.cmxs'
            bc_find contrib/cil/_build/install/default/bin
            bc_find contrib/cil/_build/install/default/lib/goblint-cil
            bc_find contrib/cil/_build/default/bin/cilly.native
            bc_find contrib/cil/_build/default/lib/perl5
            bc_find contrib/elftin/xwrap-ldplugin -name '*.so'
            bc_find contrib/liballocstool -name '*.so*' ;;
    esac
}

# "built <path> <sha256>" for each of them; those named must be there
bc_built () {       # label tree
    local label="$1" tree="$2" f req list
    case "$label" in
        cil) req="contrib/toolsub/cilpp/bin/cilpp contrib/toolsub/cilpp/bin/cilpp-wrapper
                  contrib/toolsub/wrapper/bin/wrapper" ;;
        allocs) req="config.mk tools/lang/c/bin/allocscc tools/Makefile.meta
                     lib/liballocs_preload.so lib/liballocs_dummyweaks.so
                     contrib/cil/_build/install/default/bin/cilly" ;;
    esac
    for f in $req; do
        [ -f "$tree/$f" ] ||
            { bc_warn_off "$label" "$tree/$f is missing" "build the tree"; return 1; }
    done
    list="$(cd "$tree" && bc_built_files "$label" | LC_ALL=C sort -z |
        xargs -0 -r sha256sum 2>/dev/null)" && [ -n "$list" ] ||
        { bc_warn_off "$label" "can't read the built files in $tree" "check them"; return 1; }
    printf '%s\n' "$list" | awk '{ h = $1; sub(/^[^ ]+  /, ""); print "built " $0 " " h }'
}

# what <label>'s binaries are built from, one item per line; fails (with
# the warning) rather than give partial material
bc_material () {    # label tree out cfg
    local label="$1" tree="$2" out="$3" cfg="$4" v d rc dirty
    echo "label $label"
    v="$(bc_get "$label" "sha256sum $cfg" sha256sum "$cfg")" || return 1
    echo "config ${v%% *}"
    v="$(bc_get "$label" "cat $SPEC/version.txt" cat "$SPEC/version.txt")" || return 1
    echo "spec-version $v"
    v="$(bc_get "$label" "cc -dumpfullversion" cc -dumpfullversion)" || return 1
    echo "cc-version $v"
    v="$(bc_get "$label" "cc -dumpmachine" cc -dumpmachine)" || return 1
    echo "cc-machine $v"
    v="$(bc_get "$label" "cc -march=native -###" bc_target)" || return 1
    echo "target $v"
    echo "image ${CI_IMAGE_BUILT:-}"
    for v in $(bc_env_vars); do
        [ -z "${!v+set}" ] || echo "env $v=${!v}"
    done
    case "$label" in
        cil)
            echo "tree $tree"
            for d in toolsub cil; do
                bc_clean cil "$tree/contrib/$d" || return 1
                v="$(bc_get cil "git -C $tree/contrib/$d rev-parse HEAD" \
                    bc_git "$tree/contrib/$d" rev-parse HEAD)" || return 1
                echo "$d $v"
            done
            # how the tree builds cilpp
            bc_git "$tree" diff --quiet HEAD -- contrib/Makefile 2>/dev/null; rc=$?
            case $rc in
                0) ;;
                1) bc_warn_off cil "$tree has uncommitted changes" "commit them"; return 1 ;;
                *) bc_warn_off cil "\`git -C $tree diff HEAD\` failed" "fix it"; return 1 ;;
            esac
            v="$(bc_get cil "git -C $tree rev-parse HEAD:contrib/Makefile" \
                bc_git "$tree" rev-parse HEAD:contrib/Makefile)" || return 1
            echo "contrib-makefile $v"
            bc_built cil "$tree" || return 1 ;;
        allocs)
            bc_clean allocs "$tree" || return 1
            dirty="$(bc_git "$tree" submodule foreach --quiet --recursive \
                'git diff --quiet --ignore-submodules=all HEAD || echo "$toplevel/$sm_path"' \
                2>/dev/null)" ||
                { bc_warn_off allocs "\`git -C $tree submodule foreach\` failed" "fix it"; return 1; }
            dirty="${dirty%%$'\n'*}"
            [ -z "$dirty" ] ||
                { bc_warn_off allocs "$dirty has uncommitted changes" "commit them"; return 1; }
            echo "tree $tree"
            v="$(bc_get allocs "git -C $tree rev-parse HEAD" bc_git "$tree" rev-parse HEAD)" ||
                return 1
            echo "head $v"
            # the checked-out commits, not the gitlinks; no describe names
            v="$(bc_git "$tree" submodule status --recursive 2>/dev/null)" ||
                { bc_warn_off allocs "\`git -C $tree submodule status\` failed" "fix it"; return 1; }
            [ -z "$v" ] || printf '%s\n' "$v" | sed -E 's/^.//; s/ \(.*\)$//; s/^/submodule /'
            bc_built allocs "$tree" || return 1
            echo "out $out" ;;
    esac
}

bc_hash () { printf '%s\n' "$(cat)" | sha256sum | cut -c1-16; }

bc_key () {         # label tree out cfg
    local m
    m="$(bc_material "$@")" || return 1
    printf '%s\n' "$m" | bc_hash
}

# run a command holding the cache's lock; 74: no lock file, 75: timed out
bc_locked () {      # command...
    mkdir -p "$BENCH_CACHE" 2>/dev/null && : 2>/dev/null >> "$BENCH_CACHE/.lock" || return 74
    ( flock -w "${BC_LOCK_WAIT:-60}" 9 || exit 75; "$@" ) 9>> "$BENCH_CACHE/.lock"
}

bc_lock_warn () {   # label rc what-happens-instead
    if [ "$2" = 74 ]; then
        bc_warn "$1: can't create $BENCH_CACHE/.lock, $3 (check the cache directory's permissions)"
    else
        bc_warn "$1: can't lock $BENCH_CACHE/.lock within ${BC_LOCK_WAIT:-60} s, $3 (check for a stuck run.sh)"
    fi
}

# cp -a, keeping its message in $bc_err
bc_cp () {
    local e
    e="$(cp -a --reflink=auto "$@" 2>&1)" || { bc_err="$(bc_ascii "$e")"; return 1; }
}

bc_store_fail () {  # label cache tmp
    bc_warn "$1: can't store builds in $2: ${bc_err:-no space or no permission} (check its space and permissions)"
    [ -z "$3" ] || rm -rf "$3" 2>/dev/null
    return 1
}

# copy the label's builds out of <out>; prints "<count> <entry name>"
bc_store () {       # cache label out material
    local cache="$1" label="$2" out="$3" material="$4" key entry tmp= d b f n=0 st
    bc_err=
    key="$(printf '%s\n' "$material" | bc_hash)"
    entry="$cache/$label-$key"
    [ ! -e "$entry" ] || return 1
    mkdir -p "$cache" 2>/dev/null && tmp="$(mktemp -d "$cache/.tmp-$label-$key.XXXXXX" 2>/dev/null)" &&
        { printf '%s\n' "$material"; echo "created $(date -u +%FT%TZ)"; } 2>/dev/null > "$tmp/MANIFEST" ||
        { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
    for d in "$out"/benchspec/CPU/*/; do
        [ -d "$d" ] || continue
        b="$(basename "$d")"; st=failed
        for f in "$d"exe/*_base."$label"; do
            [ -f "$f" ] || continue
            mkdir -p "$tmp/exe/$b" && bc_cp "$f" "$tmp/exe/$b/" ||
                { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
            st=ok
        done
        [ $st = failed ] || n=$((n + 1))
        echo "build $b $st" >> "$tmp/MANIFEST"
    done
    [ $n -gt 0 ] || { rm -rf "$tmp"; return 1; }
    bc_cp "$out/liballocs-$label.cfg" "$tmp/" || { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
    if [ "$label" = allocs ] && [ -d "$out/meta" ]; then
        bc_cp "$out/meta" "$tmp/meta" || { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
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
        mkdir -p "$out/benchspec/CPU/$b/exe" 2>/dev/null &&
            bc_cp "$d". "$out/benchspec/CPU/$b/exe/" || { ok=; break; }
    done
    if [ -n "$ok" ]; then
        bc_cp "$entry/liballocs-$label.cfg" "$out/" || ok=
    fi
    if [ -n "$ok" ] && [ "$label" = allocs ] && [ -d "$entry/meta" ]; then
        mkdir -p "$out/meta" 2>/dev/null && bc_cp "$entry/meta/." "$out/meta/" || ok=
    fi
    if [ -z "$ok" ]; then
        for b in "${done[@]}"; do
            for f in "$entry/exe/$b"/*; do rm -f "$out/benchspec/CPU/$b/exe/${f##*/}"; done
            rmdir "$out/benchspec/CPU/$b/exe" "$out/benchspec/CPU/$b" 2>/dev/null
        done
        rmdir "$out/benchspec/CPU" "$out/benchspec" 2>/dev/null
        rm -f "$out/liballocs-$label.cfg"
        [ "$label" != allocs ] || rm -rf "$out/meta"
        return 1
    fi
    touch "$entry/MANIFEST" 2>/dev/null
    [ ${#done[@]} -eq 0 ] || printf '%s\n' "${done[@]}"
}

# a new entry: <entry> plus the named benchmarks just built in <out>, with
# <out>'s config (runcpu's hashes for the restored and the new ones) and,
# for allocs, <out>'s meta (the restored entry's plus the new); swapped in
# for <entry>. Prints how many were added.
bc_complete () {    # entry out label benchmark...
    local entry="$1" out="$2" label="$3" cache tmp= old b e
    shift 3
    cache="${entry%/*}"
    bc_err=
    [ -d "$entry" ] || return 1    # removed meanwhile
    tmp="$(mktemp -d "$cache/.tmp-${entry##*/}.XXXXXX" 2>/dev/null)" && bc_cp "$entry/." "$tmp/" ||
        { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
    for b; do
        mkdir -p "$tmp/exe/$b" && bc_cp "$out/benchspec/CPU/$b/exe/"*_base."$label" "$tmp/exe/$b/" ||
            { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
        if grep -qx "build $b failed" "$tmp/MANIFEST"; then
            sed -i "s/^build $b failed\$/build $b ok/" "$tmp/MANIFEST"
        else
            echo "build $b ok" >> "$tmp/MANIFEST"
        fi
    done
    echo "completed $(date -u +%FT%TZ):$(printf ' %s' "$@")" >> "$tmp/MANIFEST"
    bc_cp "$out/liballocs-$label.cfg" "$tmp/" || { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
    if [ "$label" = allocs ] && [ -d "$out/meta" ]; then
        rm -rf "$tmp/meta" 2>/dev/null && bc_cp "$out/meta" "$tmp/meta" ||
            { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
    fi
    old="$cache/.old-${entry##*/}.$$"
    mv -T "$entry" "$old" 2>/dev/null || { bc_store_fail "$label" "$cache" "$tmp"; return 1; }
    mv -T "$tmp" "$entry" 2>/dev/null ||
        { mv -T "$old" "$entry" 2>/dev/null; bc_store_fail "$label" "$cache" "$tmp"; return 1; }
    e="$(rm -rf "$old" 2>&1)" ||
        bc_warn "$label: can't remove $old: $(bc_ascii "$e") (remove it by hand)"
    echo $#
}

# keep the <keep> most recently used entries of <label>
bc_evict () {       # cache label keep
    local cache="$1" label="$2" keep="$3" m e n=0 first= ferr=
    case "$keep" in
        ''|*[!0-9]*|0*|?????*)
            bc_warn "BENCH_CACHE_KEEP=$(bc_ascii "$keep") is not a whole number from 1 to 9999 (set it to one): keeping 3"
            keep=3 ;;
    esac
    while read -r m; do
        e="$(rm -rf "${m%/MANIFEST}" 2>&1)" && continue
        n=$((n + 1))
        [ -n "$first" ] || { first="${m%/MANIFEST}"; ferr="$(bc_ascii "$e")"; }
    done < <(ls -td "$cache/$label"-*/MANIFEST 2>/dev/null |
        grep -E "/$label-[0-9a-f]{16}/MANIFEST\$" | tail -n +$((keep + 1)))
    if [ $n -eq 1 ]; then
        bc_warn "$label: can't remove 1 old cache entry: $first ($ferr) (remove it by hand)"
    elif [ $n -gt 1 ]; then
        bc_warn "$label: can't remove $n old cache entries, e.g. $first ($ferr) (remove them by hand)"
    fi
    # left by a store or swap that was killed
    find "$cache" -maxdepth 1 \( -name ".tmp-$label-*" -o -name ".old-$label-*" \) -mmin +1440 \
        -exec rm -rf {} + 2>/dev/null
    return 0
}

# run.sh's hooks around a label's runcpu call: before restores (and points
# $cfg at the label's own config copy), after stores or completes; both
# no-ops without $BENCH_CACHE, and neither can fail the run (set -e is off
# inside them)
bc_before () { _bc_before "$@" || true; }
bc_after () { _bc_after "$@" || true; }

_bc_before () {     # label tree out cfg-source benchmark...
    local label="$1" tree="$2" out="$3" src="$4" key r n rc e
    bc_mat= bc_entry= bc_hit= bc_bad= bc_restored= bc_t0= bc_out="$out"
    [ -n "${BENCH_CACHE:-}" ] || return 0
    case " $(echo ${BENCH_CACHE_LABELS:-base cil allocs}) " in
        *" $label "*) ;;
        *) echo "run.sh: $label: not cached (not in BENCH_CACHE_LABELS)"; return 0 ;;
    esac
    shift 4
    e="$(cp "$src" "$out/liballocs-$label.cfg" 2>&1)" ||
        { bc_warn "$label: can't copy the config into $out: $(bc_ascii "$e"), building without the cache (check $out)"; return 0; }
    cfg="$out/liballocs-$label.cfg"
    bc_mat="$(bc_material "$label" "$tree" "$out" "$src")" || { bc_mat=; return 0; }
    key="$(printf '%s\n' "$bc_mat" | bc_hash)"
    bc_entry="$BENCH_CACHE/$label-$key"
    bc_t0="$(date +%s.%N)"
    if [ -d "$bc_entry" ]; then
        r="$(bc_locked bc_restore "$bc_entry" "$out" "$label" "$@")"; rc=$?
        case $rc in
            0)
                bc_hit=1 bc_restored="$r"
                n=$(printf '%s' "$r" | grep -c . || true)
                echo "run.sh: $label: $n build(s) reused from ${bc_entry##*/}, $(($# - n)) to build"
                return 0 ;;
            74|75)
                bc_lock_warn "$label" $rc "building without the cache"
                bc_mat=; return 0 ;;
        esac
        bc_bad=1
        bc_warn "$label: can't restore ${bc_entry##*/}, building instead (remove $bc_entry)"
        cp "$src" "$cfg" 2>/dev/null || cfg="$out/liballocs.cfg"
    fi
    echo "run.sh: $label: 0 build(s) reused, $# to build"
}

_bc_after () {      # label (and what bc_before left)
    local label="$1" out="$bc_out" b d rebuilt= new=() r rc
    [ -n "${BENCH_CACHE:-}" ] && [ -n "$bc_mat" ] && [ -z "$bc_bad" ] || return 0
    if [ -n "$bc_hit" ]; then
        # runcpu builds what it does not accept: a build dir, or newer binaries
        for b in $bc_restored; do
            if compgen -G "$out/benchspec/CPU/$b/build/build_base_$label.*" > /dev/null ||
                [ -n "$(find "$out/benchspec/CPU/$b/exe" -name "*_base.$label" -newermt "@$bc_t0" 2>/dev/null)" ]
            then rebuilt="$rebuilt $b"; fi
        done
        if [ -n "$rebuilt" ]; then
            bc_warn "$label: runcpu rebuilt${rebuilt} restored from ${bc_entry##*/} (remove $bc_entry)"
            return 0
        fi
        # what the entry lacked and runcpu built now
        for d in "$out"/benchspec/CPU/*/; do
            b="$(basename "$d")"
            [ ! -d "$bc_entry/exe/$b" ] &&
                [ -n "$(find "${d}exe" -maxdepth 1 -name "*_base.$label" -newermt "@$bc_t0" 2>/dev/null)" ] &&
                new+=("$b")
        done
        [ ${#new[@]} -gt 0 ] || return 0
        r="$(bc_locked bc_complete "$bc_entry" "$out" "$label" "${new[@]}")"; rc=$?
        case $rc in
            0) echo "run.sh: $label: completed ${bc_entry##*/} with $r build(s)" ;;
            74|75) bc_lock_warn "$label" $rc "not adding builds to ${bc_entry##*/}" ;;
        esac
        return 0
    fi
    r="$(bc_locked bc_store "$BENCH_CACHE" "$label" "$out" "$bc_mat")"; rc=$?
    case $rc in
        0)
            echo "run.sh: $label: stored ${r%% *} build(s) as ${r#* }"
            bc_locked bc_evict "$BENCH_CACHE" "$label" "${BENCH_CACHE_KEEP:-3}"; rc=$?
            [ $rc -ne 74 ] && [ $rc -ne 75 ] || bc_lock_warn "$label" $rc "not removing old entries" ;;
        74|75) bc_lock_warn "$label" $rc "not storing builds" ;;
    esac
    return 0
}
