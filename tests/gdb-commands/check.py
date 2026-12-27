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
    expect("whatreallyisat n", r"node\n")
    expect("whyis n[1].w[2]", "malloc chunk allocated at " + at("*n = malloc") + "\n")
    for _ in range(2): # liballocs records the type at the first query, and then no longer gives the site
        expect("whyis a[2]", "alloca chunk allocated at " + at("*a = alloca") + "\n")
    expect("whyis glob[4]", r"symbol glob, defined in .*/gdb-commands\n")
    expect("whereisat (void*)0", r"liballocs has no answer: .+\n")
    expect("whereisat freed", r"liballocs(' answer .* doesn't contain| has no answer: ).+\n")
    expect("whereis 1+1", r"'1\+1' has no address; use whereisat with a pointer\n")

    for f in "plain", "withalloca":
        gdb.execute("continue")
        gdb.execute("up")
        expect("whyis loc.w[1]", "local of %s, called at %s\n" % (f, at(f + "(")))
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
