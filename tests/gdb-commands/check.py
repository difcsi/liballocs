# Run by gdb: asks tools/gdb/liballocs.py about the objects in gdb-commands.c.
import os, re, traceback
import gdb

def expect(command, pattern):
    try:
        got = gdb.execute(command, to_string=True)
    except gdb.error as e:
        got = str(e) + "\n"
    if not re.fullmatch(pattern, got):
        raise AssertionError("%s\nexpected: %s\ngot: %s" % (command, pattern, got))
    print("ok: " + command)

def at(text):
    """What whyis prints for the call on the line of main() with this text."""
    lines = open("gdb-commands.c").read().split("int main")
    n = lines[0].count("\n") + lines[1][:lines[1].index(text)].count("\n") + 1
    return r"main\+\d+ \(gdb-commands\.c:%d\)" % n

# the bigallocs around everything
TOP = r"(#\d+  \+0x[0-9a-f]+ in [\w -]+\n)*#\d+  memory mapping 0x[0-9a-f]+-0x[0-9a-f]+.*\n"

def check():
    gdb.execute("set confirm off")
    gdb.execute("set pagination off")
    gdb.execute("set disable-randomization off")
    gdb.execute("source " + os.environ["LIBALLOCS"] + "/tools/gdb/liballocs.py")
    expect("whereis glob", r"The program is not being run\.\n")

    gdb.execute("break stop")
    gdb.execute("run")
    gdb.execute("up")
    expect("whatreallyis glob", r"int\[10\]\n")
    expect("whatreallyis big", r"unsigned long\[2\]\n")
    expect("whatreallyisat n", r"node\n")
    expect("whyis n[1].w[2]", "malloc chunk allocated at " + at("*n = malloc") + "\n")
    for _ in range(2): # liballocs records the type at the first query, and then no longer gives the site
        expect("whyis a[2]", "alloca chunk allocated at " + at("*a = alloca") + "\n")
    expect("whyis glob[4]", r"symbol glob, defined in .*/gdb-commands\n")
    chunk = "in malloc chunk, 144 bytes, node\\[3\\], allocated at " + at("*n = malloc").split(" ")[0] + "\n"
    expect("whereis n[1].w[2]", r"#0  \+16 in \.w  double\[4\]\n#1  \+32 in \[1\]  node\n#2  \+80 " + chunk + TOP)
    expect("whereis n[1]", r"#0  \+48 " + chunk + TOP)
    expect("whereis glob[4]", r"#0  \+16 in symbol glob, 40 bytes, int\[10\]\n" + TOP)
    expect("whereis a[2]", r"#0  \+8 in alloca chunk, \d+ bytes, int\[\d+\], allocated at main\+\d+\n" + TOP)
    expect("whatreallyis n[1].w[2]", r"double\n")
    expect("whatreallyis n[1].w", r"double\[4\]\n")
    # inside a union: every member that covers the address
    expect("whereisat (char*)u + 1", r"#0  \+1 in \.i/\.f\n#1  \+1 in \[0\]  num\n#2  \+1 in malloc chunk, .*\n" + TOP)
    gdb.execute("set var __liballocs_lock_depth = 1")
    expect("whereis glob[4]", r"this thread stopped while holding a liballocs lock, so a query could hang; "
        r"let it run on first\n")
    gdb.execute("set var __liballocs_lock_depth = 0")
    expect("whereisat (void*)0", r"liballocs has no answer: .+\n")
    expect("whereisat freed", r"liballocs(' answer .* doesn't contain| has no answer: ).+\n")
    expect("whereis 1+1", r"'1\+1' has no address; use whereisat with a pointer\n")

    for f in "plain", "withalloca":
        gdb.execute("continue")
        gdb.execute("up")
        expect("whyis loc.w[1]", "local of %s, called at %s\n" % (f, at(f + "(")))
        expect("whereis loc.w[1]", r"#0  \+8 in \.w  double\[4\]\n#1  \+24 in \.loc  node\n"
            r"#2  \+\d+ in frame of %s, \d+ bytes\n" % f + TOP)
        expect("show backtrace past-main", r".* is off\.\n") # restored
    gdb.execute("kill")

    gdb.execute("unset exec-wrapper")
    gdb.execute("file /bin/true")
    gdb.execute("starti")
    expect("whereisat $sp", r"liballocs is not loaded in this process\n")
    gdb.execute("kill")

try:
    check()
except BaseException:
    traceback.print_exc()
    gdb.execute("quit 1")
