liballocs is a run-time library and toolchain extension which extends
Unix-like operating systems (currently GNU/Linux) with a rich run-time
reflective model.

If you want to try it, here's how to run a simple demo in a container:

    $ git clone https://github.com/stephenrkell/liballocs.git
    $ cd liballocs
    $ make -C buildtest  # generate Dockerfiles, including one based on current CI config
    $ docker build -t liballocs_built buildtest/circleci-default
    $ DOCKER_RUN_ARGS="--security-opt apparmor=unconfined --security-opt seccomp=unconfined"
    $ docker run ${DOCKER_RUN_ARGS} --rm -i -t --name liballocs_test liballocs_built bash
    $ export PATH=/usr/local/src/liballocs/tools/lang/c/bin:$PATH
    $ cat >test.c <<EOF
      #include <allocs.h>
      #include <stdio.h>
      int main(int argc, char **argv)
      {
        void *p = malloc(42 * sizeof(int));
        void *ptrs[] = { main, p, &p, argv, NULL };
        for (void **x = &ptrs[0]; *x; ++x)
        {
          printf("At %p is a %s-allocated object of size %u, type %s\n",
            *x,
            alloc_get_allocator(*x)->name,
            (unsigned) alloc_get_size(*x),
            UNIQTYPE_NAME(alloc_get_type(*x))
          );
        }
        return 0;
      }
    EOF
    $ allocscc -I/usr/local/src/liballocs/include -o test test.c
    $ LD_PRELOAD=/usr/local/src/liballocs/lib/liballocs_preload.so ./test

You should see something like the following. This is just a simple demo
of how liballocs knows what is in memory, having precise dynamic type
information and an awareness of allocators. There are four different
allocators visible in this example. (If you're wondering why functions
have size zero, this is correct; see [GitHub issue #82](https://github.com/stephenrkell/liballocs/issues/82).)

    At 0x55d223c01436 is a static-allocated object of size 0, type __FUN_FROM___ARG0_int$32__ARG1___PTR___PTR_signed_char$8__FUN_TO_int$32
    At 0x55d2259235c0 is a __default_lib_malloc-allocated object of size 176, type __ARR0_int$32
    At 0x7ffe4e3692c8 is a stackframe-allocated object of size 128, type $2e$2ftest$2ecil$2ecmain_vaddrs_0x1436_0x154d
    At 0x7ffe4e369418 is a auxv-allocated object of size 16, type __ARR2___PTR_signed_char$8

More generally, liballocs provides the following.

* run-time type information
    - in a flexible language-agnostic in-memory format
    - derived from DWARF debugging information

* a run-time model of memory as an allocation hierarchy
    - from memory mappings right down to individual variables, objects and fields

* a run-time notion of *allocator*
    - capturing how each piece of memory is allocated and managed
    - at each level in the hierarchy!

* a reflective meta-level API answering queries about arbitrary memory
    - type, bounds, who allocated it, etc.
    - each allocator can have its own implementation of this

* a uniform base-level API for manipulating memory allocations
    - at any level in the hierarchy

It does this extension mostly transparently. In particular,

* most of the time, you don't have to change your code
    - ... or even recompile it!
    - so long as you have debugging information
    - exception: custom allocators (`alloca()` is supported via compile-time instrumentation; obstacks are WIP)
        + for your own allocators: annotate and relink, but usually no code changes (see Documentation/custom-allocators.md)

* most of the time, the slowdown is not noticeable
    - slowdowns I've seen are mostly under 5%...
    - ... and these could be reduced further, to near zero (see Documentation/projects.md)
    - some code patterns do suffer worse slowdowns
        + main one: non-malloc-like custom allocators

* most of the time, the memory overheads are low
    - I don't currently have precise measurements (soon!)

What's the purpose of all this? Unix abstractions are fairly simple and
fairly general, but they are not *humane*, and they invite
*fragmentation*. By 'not humane', I mean that they are error-prone and
difficult to experiment with interactively. By 'fragmentation', I mean
they invite building higher-level abstractions in mutually opaque and
incompatible ways (think language VMs, file formats, middlewares...). To
avoid these, liballocs is a minimal extension of Unix-like abstractions
broadly in the spirit of Smalltalk-style dynamism, designed to counter
both of these problems. It provides a foundation for features such as:

* run-time type checking in C, C++ and other unsafe languages
* type-checked linking, including dynamic linking
* rich debugging/tracing tools with data visibility (think: better ltrace/strace)
* high-level I/O abstractions over memory-mapped data (think: realloc() part of a file)
* multi-language programming without foreign function interfacing APIs
* flexible "live" programming
* robust and efficient dynamic software update
* precise garbage collection across a whole address space
* efficient and flexible checkpoint/restore
* seamless debugging across native, interpreted and instrumented code
* snapshotting and fast startup via allocation-graph dump/reload
* easy serialization of arbitrary objects
* fine-grained versioning and adaptation of binary interfaces
* high-level abstractions for memory-mapped I/O
* hosting multiple ABIs in one process, interoperably
* reliable inter-process shared-memory data structures
* simplifying linking and loading mechanisms
* recompilation-based dynamic optimisation of whole processes
* robust object-level copy-on-write (+ tools based on it)
* robust shadow memory (+ tools based on it)
* orthogonal persistence
* image-based development (Smalltalk-style or otherwise)
* your idea here!

What's novel? Although the run-time facilities of liballocs are (I
contend) richer than what has existed before in any Unix-like system,
you might counter that many of the above goals have apparently been
achieved, at least as far as proof-of-concept, by earlier research or
development prototypes. This has been through heroic efforts of many
people... but evidently these efforts have not "stuck" in the sense of
becoming part of the fabric of a commodity distribution. When this
phenomenon repeats itself, it becomes a research problem to itself --
not simply a matter of tech transfer or follow-through. Many of the
resulting prototypes lack features required for real-world use --
awareness of custom memory allocators is a common lack -- and generally
they are realised in mutually incompatible ways, for want of the right
abstractions.

To borrow Greenspun's tenth rule, this is because each of these earlier
prototypes contains an ad-hoc, bug-ridden and slow implementation of a
small fraction of liballocs. The goal of liballocs is to offer a
flexible, pluralist structure for growing these features on -- in a way
that transparently adds thse capabilities to existing codebases, rather
than requiring up-front "buy-in". It's not a framework; you don't
usually write code against its API, or port your code to it. Instead, it
extends the fabric which already builds and runs your code. The research
programme around liballocs is working towards demonstrating the
practicality of this approach, by building instances of several of the
above systems/services, at modest effort and capable of co-existence.

One idea behind liballocs is to adopt some of the same design heuristics
to which Unix owes its success: minimalism, flexibility and pluralism.
Instead of a defining a single "virtual machine" from the top down, it
permits many possible realisations of the same or similar abstractions.
Unix's free-form byte-oriented facilities allow many higher-level
semantic constructs to coexist (programming languages, structured data,
network protocols and so on). Unlike Unix, liballocs also tries fairly
hard to recognise and reconcile these duplicates after the fact. That
requires a metasystem that is *descriptive* rather than prescriptive. A
few abstractions (allocators, 'types' as data layout descriptions, and
interpreters) allow reconciling commonalities across many distinct
pre-existing concretions: ways in which can be managed, data be
organised, and meanings interpreted. These core abstractions form a
platform for higher-level services that can be made to operate across
multiple ABIs, language runtimes, libraries, coding styles and so on.

There is both a toolchain component and a run-time component. The
run-time is what actually offers the services, and is in this repository.
For this to work reliably, compilation toolchains must be lightly
subverted, but this mostly occurs below the level of user code -- at link
time, by influencing compiler options, and sometimes by light
instrumentation; the basics of this are found in the [toolsub
repository](https://github.com/stephenrkell/toolsub/ "toolsub
repository"), which is usable independently of liballocs. Similarly, a
minimal core runtime, which reflects roughly at the ELF level, but does
not know about allocators or types, is in the [librunt
repository](https://github.com/stephenrkell/librunt/ "librunt
repository"), and liballocs directly extends it.

You can read more about the system in a research paper
<http://www.cl.cam.ac.uk/~srk31/#onward15> from Onward! 2015 which
explains how liballocs generalises existing debugging infrastructure, the
contrast with VM-style debug servers, and the Unix-style descriptive
debugging which liballocs adopts and extends. The polyglot aspects of
liballocs were discussed in my talk at Strange Loop 2014
<http://www.youtube.com/watch?v=LwicN2u6Dro>. Another paper is rather
overdue, to describe the more mature architecture that now exists.

For full disclosure, here are some additional current limitations that
will eventually go away.

* works on GNU/Linux only (some FreeBSD code exists...)
* when code does need to be recompiled, the toolchain is a bit slow
* it is a little fragile to churn (e.g. glibc or
   Linux kernel changes can break it)
* reflection is only as good as the available debugging information (or other ground-truth metadata).
   So, for example, if you want to find out where all the pointers
   are on your stack, you need the compiler's help --
   and today's compilers only keep a very partial record of this.
  Similarly, if you want to reflect on C preprocessor macros,
   you'll need some source of that metadata, which standard debuginfo
   builds usually omit.

To build this software on a Debian-based GNU/Linux distribution,
please see the .circleci/ and buildtest/ directories. The former
shows the actively tested build recipe, and the latter has a number
of Dockerfiles for doing testable, (mostly) reproducible builds from
a bare-bones start on the given distributions. You should be able to
adapt the RUN commands fairly easily to do your build. If you find
any problems doing these builds ("docker build buildtest/xxx") please
report them. If there is no buildtest Dockerfile for your
distribution, pick the "closest" one but then you'll need to figure
out any necessary changes for yourself. Ideally, please contribute a
Dockerfile once you've done this. Thanks to Manuel Rigger for
contributing the initial Ubuntu 18.04 one.

Note also there are submodules at many levels in this git repo,
including nested  submodules. You pull naturally end up pulling them
all if you follow one of the buildtest recipes or the instructions
below. The following diagram shows the structure ([generated by this
script](https://www.humprog.org/~stephen/software/git2dot "git2dot
script"); view the SVG proper for useful mouseover labels explaining
what each subrepo contains).

![Diagram of liballocs's depended-on subrepositories](https://raw.githubusercontent.com/stephenrkell/liballocs/b41fdc0c99411d959876594d66f6e6fc6a9b7efa/Documentation/subrepo-structure.svg)

Generic download-and-build instructions for Debian platforms
look something like the following.

    $ sudo apt-get install libelf-dev libdw-dev binutils-dev \
        autoconf automake libtool pkg-config autoconf-archive \
        g++ opam libgmp-dev \
        default-jre-headless python3 python \
        make git gawk gdb wget \
        libunwind-dev libc6-dev-i386 zlib1g-dev libc6-dbg \
        libboost-{iostreams,regex,serialization,filesystem}-dev \
        linux-libc-dev-i386-cross && \
    git clone https://github.com/stephenrkell/liballocs.git && \
    cd liballocs && \
    git submodule update --init --recursive && \
    make -C contrib -j4 && \
    ./autogen.sh && \
    . contrib/env.sh && \
    ./configure && \
    make -j4

... where you should tune "-j4" according to your needs. After building,
you will also want to set up space to hold metadata files, and build the
metadata for your C library binary. (This is slow because libdwarf calls
`malloc()` far, far too often.)

    $ cd ..
    $ export LIBALLOCS=`pwd`/liballocs
    $ sudo mkdir /usr/lib/meta # metadata will live here
    $ sudo chown root:staff /usr/lib/meta
    $ sudo chmod g+w /usr/lib/meta
    $ make -f "$LIBALLOCS"/tools/Makefile.meta \
      /usr/lib/meta$( readlink -f /lib/x86_64-linux-gnu/libc.so.6 )-meta.so

To get metadata for a program you didn't build yourself, and for all the
libraries it loads, there is a command that does it in one go.

    $ "$LIBALLOCS"/tools/allocs-fetch-meta /usr/bin/xz

It takes the debugging information from the binary itself, from debug
files on your machine, or failing that from the debuginfod servers listed
in `DEBUGINFOD_URLS` (for this you need `debuginfod-find`). It needs
`python3`, `make` and a C compiler, and the C library can take it a minute
or two. If `dwz` moved part of the debugging information to a file that
several binaries share, as in many distributions' packages, it finds or
downloads that file too. The metadata goes in `~/.cache/liballocs`, or in
`$XDG_CACHE_HOME/liballocs` if that is set, and the run-time finds it
there. To undo everything, delete that directory; it also has what older
versions made. The downloads are in `debuginfod-find`'s own cache (by
default `~/.cache/debuginfod_client`), so delete that too if nothing else
uses it. With `--install` the metadata goes in `$META_BASE` (by default
`/usr/lib/meta`) instead, and with `--retry` the command also tries
binaries it would skip because they failed in the last week.
Debugging information usually doesn't say what type a heap allocation
has, so for that you still need to build with `allocscc`, or to have the
source code of a binary that is already built. This example is for a
library that was built from `~/xz-5.2.5` with `gcc -g -O2`. It allocates
through two functions of its own, so these are named.

    $ LIBALLOCS_ALLOC_FNS="lzma_alloc(Zp)p lzma_alloc_zero(Zp)p" \
      "$LIBALLOCS"/tools/allocs-fetch-meta --sources ~/xz-5.2.5 \
      /usr/local/lib/liblzma.so.5

With `--sources` the command works out the types from the C source in that
directory, for just the binaries you name, and makes their metadata again
if there is some already. For this it needs `gcc` itself. It says for how
many source lines it found types. A library as large as the C library
takes minutes. These types are worked out, not recorded by the compiler,
so **they can be wrong**. Use exactly the source that the binary was built
from, with any patches of your distribution. An allocation gets no type if
the source leaves it open, for example because a package's `config.h` or
its `-D` options are missing: with the files of the configured build
directory in the source directory, more get one. If no line at all can be
read, no metadata is made and what exists stays. What exists also stays if
it has types of heap allocations and no type is found now, for example
because `LIBALLOCS_ALLOC_FNS` was forgotten. The `-meta.log` file in the
cache says why a line could not be read. The other limits are:

* **An array of pointers can get a wrong type**: if two source files have
  different structs of the same name, the array can point to the other
  file's struct. This also happens with `allocscc`.
* If two branches of an `if` allocate in the same way, `gcc` can make one
  call of the two, with `-Os` or if it inlines a function there. Both then
  have **the type of one of them**, also with `allocscc`.
* If a macro is defined with a `-D` option, or in a generated or other
  header that is not in the directory, it can change the size of an
  allocation without being noticed, so that this gets a wrong type.
* It works only for C on 64-bit x86.
* If the binary was built with `-flto` and its debugging information went
  through `dwz`, allocations in functions of headers usually get no type:
  it can't be told which source file's copy of the function they are in.
  If `dwz` also moved entries to a file that several binaries share, some
  other functions that these have in common can get none either.
* It finds no allocating calls in a static program, in a binary built in
  a directory with a space in its name, or if the `objdump` you have is
  too old for the compiler's DWARF 5, as version 2.38 is for clang's
  (`-gdwarf-4` helps).
* Two allocations on one source line that have different types get none,
  and neither does a line that also calls something through a pointer.
* If the linker or `gcc -O2` merges functions, because their code is the
  same, their allocations get no type. With `-flto` this is common. The
  debugging information doesn't say that `gcc` did so. It shows where the
  source names another function than the one that is called, but not in
  two cases, where **the type can be wrong**: if the function that is gone
  was called from one that a macro defines, and that was merged too, or if
  only its address was used and the binary has no symbol table.
* If `gcc` inlines an allocation function that calls `malloc()` in two
  places, as it often does with `-flto`, what it allocates gets no type,
  though the line is counted.
* Often only the start of the memory is described, for example a struct
  but not the text behind it.
* A type that the source uses only in a `sizeof` is not in the debugging
  information, so its allocations get none.
* The count can include types that the metadata doesn't have, such as
  `int[2][7]`. These allocations get none.

`LIBALLOCS_ALLOC_FNS` is as for `allocscc`: `Z` stands for the argument
that is the size, `z` for a number of elements and `p` for a pointer. A
running program's allocation has the type of the place that `malloc()`
returns to. So naming a function helps only if the compiler inlined it, or
made its call of `malloc()` a jump: otherwise that place is in the
function itself. The other way round, if any function ends with
`return malloc(...)` and the compiler made that a jump, what it allocates
has no type.

The metadata of the dynamic linker (`ld.so`) is only found under
`/usr/lib/meta` (or `$META_BASE`), so it is made with `make`, like the C
library's above. The first line deletes what an earlier `make` left,
which would otherwise be used again.

    $ rm -f /usr/lib/meta$( readlink -f /lib64/ld-linux-x86-64.so.2 )[-.]*
    $ make -f "$LIBALLOCS"/tools/Makefile.meta \
      RECONSTRUCT_SOURCES=$HOME/glibc-2.35 \
      /usr/lib/meta$( readlink -f /lib64/ld-linux-x86-64.so.2 )-meta.so

The servers in `DEBUGINFOD_URLS` are told the build IDs of your programs,
and what they answer is parsed on your machine, so list only servers you
trust with both. `sudo` normally drops this variable.

If you set `LIBALLOCS_FETCH_META=1` when you run a program, liballocs
starts this command by itself, in the background, for the binaries it
found no metadata for. The metadata is there from the next run; what the
command did is in `worker.log` in the cache.

If you've got this far, you may as well run the tests.

    $ cd liballocs/tests
    $ make -k                     # please report failures
