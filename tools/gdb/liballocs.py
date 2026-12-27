"""gdb commands that ask the liballocs in the running program about memory.

  whereis X        what contains X, innermost first
  whatreallyis X   the type liballocs has for X
  whyis X          where X was allocated

X is an lvalue. whereisat, whatreallyisat and whyisat take a pointer instead.
Load this with "source"; the commands call liballocs, so they need a process.
"""

import os
import re
import gdb

# enum uniqtype_kind
VOID, BASE, ENUMERATION, COMPOSITE, ADDRESS, SUBPROGRAM, SUBRANGE = range(0, 0xe, 2)
UNBOUNDED = (1 << 31) - 1
# liballocs names base types by encoding and width, so long and long long are one
C_NAMES = {
    "signed_char$$8": "char", "unsigned_char$$8": "unsigned char", "boolean$$8": "bool",
    "int$$16": "short", "uint$$16": "unsigned short", "int$$32": "int", "uint$$32": "unsigned int",
    "int$$64": "long", "uint$$64": "unsigned long",
    "float$$32": "float", "float$$64": "double", "float$$128": "long double",
}
MALLOCS = ("__default_lib_malloc", "__global_malloc")


class Level:
    """One allocation, or part of one, around the address asked about."""
    def __init__(self, begin, size, kind, desc, type=None, site=0):
        self.begin, self.size, self.kind = begin, size, kind
        self.desc, self.type, self.site = desc, type, site
        self.allocator = None   # its name, for a leaf
        self.either = []        # the types, if members overlap here
        self.locals = None      # for a frame, names by (address, size)

    def contains(self, addr, size=1):
        return self.begin <= addr and addr + size <= self.begin + self.size


def library():
    """The objfile of liballocs. Not just any that has our symbols: programs
    linked with -lallocs also load liballocs_dummyweaks.so, which has stubs."""
    if not gdb.selected_inferior().pid:
        raise gdb.GdbError("The program is not being run.")
    for name in ("liballocs_preload.so", "liballocs.so"):
        for o in gdb.objfiles():
            if o.owner is None and os.path.basename(o.filename or "") == name:
                return o
    raise gdb.GdbError("liballocs is not loaded in this process")


def symbol(name):
    lib = library()
    sym = lib.lookup_global_symbol(name) or lib.lookup_static_symbol(name)
    if sym is None:
        raise gdb.GdbError("liballocs has no debug info for " + name)
    return sym.value()


def struct(name):
    """A struct type of liballocs; another file may have its own of that name."""
    sym = library().lookup_static_symbol(name, gdb.SYMBOL_STRUCT_DOMAIN)
    if sym is None:
        raise gdb.GdbError("liballocs has no debug info for struct " + name)
    return sym.type


def call(name, *args):
    """Call a function of liballocs. Pass numbers and pointers only: for an
    array or a string, gdb would malloc in the program."""
    return symbol(name)(*args)


def holds_lock():
    try:
        return int(symbol("__liballocs_lock_depth")) != 0
    except (gdb.error, gdb.GdbError): # an older liballocs, or no thread-local storage yet
        return False


def check_locks():
    """Refuse a query that could wait forever for a lock."""
    if holds_lock():
        raise gdb.GdbError("this thread stopped while holding a liballocs lock, so a query could hang; "
            "let it run on first")
    if gdb.parameter("scheduler-locking") != "on":
        return # the other threads run during the query, and let go
    thread, frame = gdb.selected_thread(), gdb.selected_frame()
    try:
        for t in gdb.selected_inferior().threads():
            t.switch()
            if holds_lock():
                raise gdb.GdbError("thread %d holds a liballocs lock and scheduler-locking is on, "
                    "so a query could hang" % t.num)
    finally:
        thread.switch()
        frame.select()


# types

def is_array(t):
    return bool(t["un"]["array"]["is_array"])


def element(t):
    return t["related"][0]["un"]["t"]["ptr"]


def spell(t, size=None):
    """A uniqtype's name, C-like. An unbounded array's length is from size.
    There is no "struct": a uniqtype doesn't say whether it's that or a union."""
    if not t:
        return "unknown type"
    dims = ""
    while is_array(t):
        n, t = int(t["un"]["array"]["nelems"]), element(t)
        each = int(t["pos_maxoff"])
        if n == UNBOUNDED:
            n = size // each if size and each else ""
        dims += "[%s]" % n
        size = None
    kind = int(t["un"]["info"]["kind"])
    if kind == ADDRESS:
        pointee = spell(element(t))
        name = pointee + ("*" if pointee.endswith("*") else " *")
    elif kind == SUBPROGRAM:
        name = "function"
    else:
        s = call("__liballocs_uniqtype_name", t)
        name = s.string() if s else "(unnamed)"
        name = C_NAMES.get(name, name)
    return name + dims


# code and symbols

def info_symbol(addr):
    """The symbol at addr as "name+offset", or None."""
    out = gdb.execute("info symbol 0x%x" % addr, to_string=True)
    m = re.match(r"(.*?)(?: \+ (\d+))? in section ", out)
    return m and m.group(1) + ("+" + m.group(2) if m.group(2) else "")


def code(site):
    """A return address as "function+offset (file:line)", with the call's line."""
    s = info_symbol(site) or "0x%x" % site
    sal = gdb.find_pc_line(site - 1)
    if sal.symtab:
        s += " (%s:%d)" % (os.path.basename(sal.symtab.filename), sal.line)
    return s


# finding what contains an address

def recorded_site(base, t, usable):
    """The site of a heap or alloca chunk whose insert already has its type.
    The insert then has only the site's id, and __liballocs_get_alloc_site says
    NULL. Read the table of sites rather than call __liballocs_allocsite_by_id:
    the rows of an unloaded file point at nothing. 0 if we can't be sure."""
    try:
        insert = struct("insert") # the last thing in the chunk's usable size
        ins = gdb.Value(base + usable - insert.sizeof).cast(insert.pointer())["with_type"]
        if not ins["always_1"] or int(ins["uniqtype_shifted"]) << 3 != int(t):
            return 0
        table = symbol("allocsites_vectors_by_base_id")
        rows = [table[i] for i in range(int(symbol("allocsites_id_entry_slot_next_free")))]
        n = sum(int(r["count"]) for r in rows)
        i = int(ins["alloc_site_id"]) & 0x7fff
        if n > 0x7fff: # ids don't fit in the insert's 15 bits
            return 0
        for r in rows:
            if int(r["start_id"]) <= i < int(r["start_id"]) + int(r["count"]):
                site = int(r["file_base_addr"]) + int(r["ptr"][i - int(r["start_id"])]["allocsite_vaddr"])
                return site if int(call("__liballocs_allocsite_id", site)) == i else 0
    except gdb.MemoryError:
        pass
    return 0


def leaf(addr):
    """The leaf allocation at addr, checked to really contain it."""
    a = call("__liballocs_get_leaf_allocator", addr)
    base = int(call("__liballocs_get_base", addr))
    size = int(call("__liballocs_get_alloc_size", addr))
    if not a or not base or not size:
        err = call("__liballocs_get_alloc_info", addr, 0, 0, 0, 0, 0)
        raise gdb.GdbError("liballocs has no answer: "
            + (err["message"].string() if err else "nothing is known about 0x%x" % addr))
    # ask for the site before the type: the answer to either replaces it by the type
    site = int(call("__liballocs_get_alloc_site", addr))
    t = call("__liballocs_get_type", addr)
    name = a["name"].string()
    if name in MALLOCS:
        desc = "malloc chunk"
    elif name == "static-symbol":
        desc = "symbol " + (info_symbol(base) or "(unnamed)")
    else:
        desc = name + (" chunk" if name == "alloca" or "malloc" in name else "")
    found = Level(base, size, "leaf", desc, t)
    found.allocator = name
    if not found.contains(addr):
        raise gdb.GdbError("liballocs' answer (0x%x, %d bytes) doesn't contain 0x%x" % (base, size, addr))
    if name in MALLOCS:
        found.site = site or recorded_site(base, t, int(call("malloc_usable_size", base)))
    elif name == "alloca":
        ulong = gdb.lookup_type("unsigned long")
        usable = int(gdb.Value(base - ulong.sizeof).cast(ulong.pointer()).dereference())
        found.site = site or recorded_site(base, t, usable)
    elif not name.startswith("static"):
        found.site = site
    return found


def locals_of(f):
    """The names of frame f's variables in memory, by (address, size)."""
    names = {}
    try:
        block = f.block()
    except RuntimeError: # no debug info
        return names
    while block and not block.is_static and not block.is_global:
        for sym in block:
            if sym.is_variable or sym.is_argument:
                try:
                    v = sym.value(f)
                    if v.address is not None:
                        names.setdefault((int(v.address), v.type.sizeof), sym.name)
                except gdb.error: # in a register, or optimised out
                    pass
        block = block.superblock
    return names


def frame_level(addr):
    """The stack frame of this thread that contains addr, or None. liballocs
    can't walk the stack from a function called by gdb: it stops at gdb's frame."""
    f = gdb.newest_frame()
    if addr < int(f.read_register("sp")):
        return None
    frames = []
    past_main = gdb.parameter("backtrace past-main")
    gdb.execute("set backtrace past-main on")
    try:
        while f:
            if f.type() != gdb.INLINE_FRAME: # those are parts of the next one
                frames.append((f, f.pc(), int(f.read_register("sp")), f.name()))
            f = f.older()
    finally:
        gdb.execute("set backtrace past-main " + ("on" if past_main else "off"))
    for (f, pc, _, name), (_, caller_pc, caller_sp, _) in zip(frames, frames[1:]):
        found = call("__liballocs_pc_to_frame_uniqtype", pc)
        if not found["u"]:
            continue
        l = Level(caller_sp - int(found["o"]), int(found["u"]["pos_maxoff"]), "frame",
            "frame of " + (name or "0x%x" % pc), found["u"], caller_pc)
        if l.contains(addr):
            l.locals = locals_of(f)
            return l
    return None


def members(t, begin, addr, size, local_names):
    """The members of composite t, at begin, that contain [addr, addr + size).
    A frame's type has no names: not null ones, but no entry for them at all."""
    n = int(t["un"]["composite"]["nmemb"])
    names = t["related"][n]["un"]["memb_names"]["n"] if local_names is None else None
    for i in range(n):
        m = t["related"][i]["un"]["memb"]
        if not m["ptr"] or m["is_absolute_address"]:
            continue
        l = Level(begin + int(m["off"]), int(m["ptr"]["pos_maxoff"]), "member", "", m["ptr"])
        if l.contains(addr, size):
            if local_names is not None:
                l.desc = "." + local_names.get((l.begin, l.size), "?")
            else:
                l.desc = "." + (names[i].string() if names and names[i] else "?")
            yield l


def inside(level, addr, size):
    """The parts of level that contain [addr, addr + size), outermost first."""
    parts, begin, t, local_names = [], level.begin, level.type, level.locals
    while t:
        if is_array(t):
            t = element(t)
            each = int(t["pos_maxoff"])
            if not each:
                break
            i = (addr - begin) // each
            found = [Level(begin + i * each, each, "element", "[%d]" % i, t)]
            if not found[0].contains(addr, size):
                break
        elif int(t["un"]["info"]["kind"]) == COMPOSITE:
            found = list(members(t, begin, addr, size, local_names))
        else:
            break
        if not found:
            break
        l = found[0]
        if len(found) > 1:
            # a union, or locals that share a stack slot: we can't tell which
            l = Level(l.begin, max(f.size for f in found), "member", l.desc)
            for f in found[1:]:
                l.desc += "/" + f.desc if f.begin == l.begin else ", or +%d in %s" % (addr - f.begin, f.desc)
            l.either = [f.type for f in found]
        parts.append(l)
        begin, t, local_names = l.begin, l.type, None
    return parts


def mapping_name(addr):
    """What /proc/PID/maps calls the mapping at addr, or ""."""
    inferior = gdb.selected_inferior()
    connection = getattr(inferior, "connection", None)
    if connection and connection.type != "native":
        return ""
    try:
        with open("/proc/%d/maps" % inferior.pid) as f:
            for line in f:
                fields = line.split(None, 5)
                begin, end = (int(x, 16) for x in fields[0].split("-"))
                if begin <= addr < end:
                    return fields[5].strip() if len(fields) > 5 else ""
    except OSError:
        pass
    return ""


def containers(addr, inner):
    """The bigallocs that contain inner, which is at addr, innermost first."""
    found = []
    b = call("__lookup_deepest_bigalloc", addr)
    bigallocs = symbol("big_allocations")
    while b:
        begin, end, name = int(b["begin"]), int(b["end"]), b["allocated_by"]["name"].string()
        if name == "mmap":
            desc = ("memory mapping 0x%x-0x%x %s" % (begin, end, mapping_name(addr))).rstrip()
            found.append(Level(begin, end - begin, "mapping", desc))
        elif (name, begin) != (inner.allocator, inner.begin) and not (name == "stackframe" and inner.kind == "frame"):
            found.append(Level(begin, end - begin, "bigalloc", name))
        parent = int(b["parent"])
        b = bigallocs[parent].address if parent else None
    return found


def levels(addr, size):
    """Everything that contains [addr, addr + size), innermost first."""
    whole = frame_level(addr) or leaf(addr)
    around = containers(addr, whole)
    if whole.allocator == "mmap" and around: # then it is the mapping
        return around
    return inside(whole, addr, size)[::-1] + [whole] + around


# the commands

def whereis(addr, size):
    for i, l in enumerate(l for l in levels(addr, size) if l.size > size):
        s = "" if l.kind == "mapping" else ("+0x%x in " if l.kind == "bigalloc" else "+%d in ") % (addr - l.begin)
        s += l.desc
        if l.kind in ("leaf", "frame"):
            s += ", %d bytes" % l.size
        if l.kind == "leaf":
            s += ", " + spell(l.type, l.size)
            if l.site:
                s += ", allocated at " + (info_symbol(l.site) or "0x%x" % l.site)
        elif l.type and l.kind != "frame":
            s += "  " + spell(l.type)
        print("#%d  %s" % (i, s))


def whatreallyis(addr, size):
    found = levels(addr, size)
    exact = [l for l in found if (l.begin, l.size) == (addr, size)]
    l = (exact or found)[0]
    print(" or ".join(dict.fromkeys(spell(t) for t in l.either)) or spell(l.type, l.size))


def whyis(addr, size):
    l = frame_level(addr) or leaf(addr)
    if l.kind == "frame":
        print("local of %s, called at %s" % (l.desc[len("frame of "):], code(l.site)))
    elif l.desc.startswith("symbol "):
        print("%s, defined in %s" % (l.desc, gdb.solib_name(addr) or gdb.current_progspace().filename))
    elif l.site:
        print("%s allocated at %s" % (l.desc, code(l.site)))
    else:
        print("%s, allocation site unknown" % l.desc)


def lvalue(name, arg):
    v = gdb.parse_and_eval(arg)
    if v.type.code in (gdb.TYPE_CODE_REF, gdb.TYPE_CODE_RVALUE_REF):
        v = v.referenced_value()
    try:
        addr = v.address
    except gdb.error:
        addr = None
    if addr is None:
        raise gdb.GdbError("'%s' has no address; use %sat with a pointer" % (arg, name))
    return int(addr), max(v.type.sizeof, 1)


def pointer(name, arg):
    v = gdb.parse_and_eval(arg)
    t = v.type.strip_typedefs()
    if t.code == gdb.TYPE_CODE_ARRAY:
        return int(v.address), max(t.target().sizeof, 1)
    return int(v), max(t.target().sizeof, 1) if t.code == gdb.TYPE_CODE_PTR else 1


class Query(gdb.Command):
    def __init__(self, answer, parse, name, doc):
        self.__doc__ = doc
        self.name, self.answer, self.parse = name, answer, parse
        super().__init__(name, gdb.COMMAND_DATA, gdb.COMPLETE_EXPRESSION)

    def invoke(self, arg, from_tty):
        self.dont_repeat()
        if not arg:
            raise gdb.GdbError("%s needs an argument; see help %s" % (self.name, self.name))
        library()
        check_locks()
        self.answer(*self.parse(self.name, arg))


for f, doc in (whereis, "Show every allocation that contains %s, innermost first."), \
              (whatreallyis, "Show the type that liballocs has for %s."), \
              (whyis, "Show where %s was allocated."):
    n = f.__name__
    Query(f, lvalue, n, doc % "an lvalue" + "\nUsage: %s LVALUE\nFor a pointer, use %sat." % (n, n))
    Query(f, pointer, n + "at", doc % "what a pointer points to" + "\nUsage: %sat POINTER" % n)

# liballocs maps its page index lazily (SIGBUS) and traps system calls (SIGILL).
gdb.execute("handle SIGBUS SIGILL nostop noprint pass", to_string=True)
print("liballocs: gdb now passes SIGBUS and SIGILL to the program silently")
