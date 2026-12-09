# Development shell for building liballocs from source, as an alternative to
# the Docker image. Usage, from the top of a checkout with submodules:
#
#   nix-shell
#   make -C contrib -j$(nproc)
#   ./autogen.sh && . contrib/env.sh && ./configure && make -j$(nproc)
#   make -C tests -k
#
# Metadata goes to $META_BASE (default: build/meta in this checkout), not /usr/lib/meta.
{ pkgs ? import (builtins.fetchTarball {
    # nixos-26.05, 2026-12-05
    url = "https://github.com/NixOS/nixpkgs/archive/3c1b4aef12b6d7161428c0a4caf721a9ebc69277.tar.gz";
    sha256 = "10m1slxmbjmgip0gm03m6h9pjdj7zyq457519x1qxpnpdric1d9q";
  }) {}
}:

let
  # Ubuntu 24.04 (what CI uses) has 4.14
  ocamlPackages = pkgs.ocaml-ng.ocamlPackages_4_14;
in
# multiStdenv: libsystrap also builds an i386 librunt and musl with -m32
(pkgs.mkShell.override { stdenv = pkgs.multiStdenv; }) {
  # fortify, stack protector, PIE etc. break allocsld, libsystrap and the -nostdlib musl builds
  hardeningDisable = [ "all" ];

  nativeBuildInputs = with pkgs; [
    autoconf automake libtool autoconf-archive pkg-config
    gnumake gawk git wget which file patch python3 gettext
    jdk_headless # antlr 3.4, for dwarfidl
    gdb
    clang # tests/alloca-clang
    (lib.getBin binutils-unwrapped) # ld.gold, for the gold plugin and its tests
  ] ++ (with ocamlPackages; [
    ocaml findlib dune_3 dune-configurator cppo
  ]);

  buildInputs = with pkgs; [
    libbsd elfutils libbfd libiberty zlib gmp libffi
    libunwind pkgsi686Linux.libunwind
    boost183 # boost >= 1.89 has no boost_system library, which our configure and libdwarfpp's check for
    glib # tests
  ] ++ (with ocamlPackages; [
    zarith yojson ppx_deriving_yojson stdlib-shims
  ]);

  shellHook = ''
    # clang's wrapper also provides cc, but our builds expect cc to be gcc
    export PATH="$(dirname "$(type -p gcc)"):$PATH"
    export META_BASE="''${META_BASE:-${toString ./.}/build/meta}"
    # Debian's gcc links with build IDs by default, and the meta-DSO lookup wants them
    export NIX_LDFLAGS="''${NIX_LDFLAGS:+$NIX_LDFLAGS }--build-id"
    mkdir -p "$META_BASE"
  '';
}
