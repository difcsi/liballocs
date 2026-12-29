"""What the debug info of a binary says about its C code, read with readelf and addr2line, and C declarations written from it."""

import bisect, functools, hashlib, math, os, re, subprocess, sys
from collections import Counter
from typing import NamedTuple
from binary import Binary
import linkstep
from source import IDENTIFIER

TOOLS = os.path.realpath(os.path.join(os.path.dirname(os.path.realpath(__file__)), "../../.."))
ENV = dict(os.environ, LC_ALL="C")

# DW_LANG_C89, C, C99, C11, C17, C23
C_LANGUAGES = {1, 2, 0xc, 0x1d, 0x2c, 0x3e}
BASE_TYPE_NAME = re.compile(r"[A-Za-z_]\w*(?: [A-Za-z_]\w*)*", re.A)
TEXT_ATTRIBUTES = {"name", "linkage_name", "producer", "comp_dir"}
REFERENCE_ATTRIBUTES = {"type", "specification", "abstract_origin"}
UNUSABLE_NAME = "unusable name"
SYSTEM_DEBUG_DIR = "/usr/lib/debug"

ENTRY = re.compile(r" <(\w+)><(\w+)>: Abbrev Number: \d+(?: \((?:DW_TAG_)?([^()]+)\))?")
ATTRIBUTE = re.compile(r"\s+<\w+>\s+DW_AT_(\w+)\s*: (?:\((\w+)\) )?(?:\([^()]*(?:offset|index|string): \w+\): )?(.*)")
REFERENCE = re.compile(r"<(?:0x)?([0-9a-f]+)>")
NUMBER = re.compile(r"(-?\d+|0x[0-9a-f]+)(?=\s|$)(?! byte block)")

TABLE_OFFSET = re.compile(r"\s+Offset:\s+(\w+)\s*$")
TABLE_PART = re.compile(r" ?The (Directory|File Name) Table| ?(Line Number) Statements:")
# number, directory, time and size or a checksum, name
TABLE_NAME = re.compile(r"\s+(\d+)\s+(?:(\d+)\s+)?(?:\d+\s+\d+\s+|0x[0-9a-f]+\s+)?(?:\([^)]*\): )?(.*)")

STRUCTS = {"structure_type": "struct", "union_type": "union"}
TAGGED = dict(STRUCTS, enumeration_type="enum")
LAYOUT_NUMBERS = ("byte_size", "encoding", "count", "upper_bound", "const_value", "data_member_location", "data_bit_offset", "bit_offset",
    "bit_size")
QUALIFIERS = {"const_type": "const ", "volatile_type": "volatile ", "restrict_type": "__restrict ", "atomic_type": ""}

# names of units: the link step's, and those that undwz.py makes for functions if dwz has left open what file they were compiled with
NOT_OF_A_FILE = linkstep.NAME, None

# how far to follow references to tell whether two entries are equal: 6 was enough for real units
ROUNDS_LIMIT = 20

# where the names of the first unit in .debug_str_offsets begin, in 32-bit DWARF
FIRST_STRING_OFFSETS = 8

# C's own names, which to DWARF are plain integers
WIDE_CHARACTERS = "wchar_t", "char8_t", "char16_t", "char32_t"
BUILTIN_TYPEDEFS = {"__builtin_va_list", "__gnuc_va_list", "va_list"}
BASE_TYPES = {
    "complex double": "double _Complex", "complex float": "float _Complex", "complex long double": "long double _Complex",
    "complex _Float128": "_Float128 _Complex", "__int128 unsigned": "unsigned __int128",
    "char8_t": "unsigned char", "char16_t": "unsigned short", "char32_t": "unsigned int", "wchar_t": "int"}


class NoDebugInfo(Exception):
    pass


class Frame(NamedTuple):
    function: str
    file: str
    line: int


def output_of(*command):
    """The lines that a command writes. If the caller stops reading, the command is ended."""
    with subprocess.Popen(command, env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding="utf-8", errors="surrogateescape") as process:
        try:
            yield from process.stdout
            if process.wait() < 0:
                raise subprocess.CalledProcessError(process.returncode, command)
        finally:
            process.kill()


def find_debug_file(binary):
    """The file that sticky_root_die::create() in liballocstool takes too, as offsets in the debug info must mean the same to both. It is the
    first that exists, whether it has debug info or not."""
    binary = os.path.realpath(binary)
    candidates = [binary] if has_debug_info(binary) else debug_files_of(binary)
    found = next(filter(os.path.isfile, candidates), None)
    if not found or not has_debug_info(found):
        raise NoDebugInfo(binary)
    return found


def has_debug_info(path):
    return any(re.search(r"\] \.z?debug_info ", text) for text in output_of("readelf", "-W", "-S", path))


def debug_files_of(binary):
    """Where the debug info of a binary that has none can be: by its build ID, or else by its debuglink."""
    directories = [name for name in os.environ.get("LIBALLOCS_DEBUG_PATH", "").split(":") if name] + [SYSTEM_DEBUG_DIR]
    build_id = shell_function("read_build_id", binary)
    paths = ["%s/.build-id/%s/%s.debug" % (name, build_id[:2], build_id[2:40]) for name in directories if build_id]
    directory, link = os.path.dirname(binary), shell_function("read_debuglink", binary)
    paths.append(SYSTEM_DEBUG_DIR + binary)
    if link:
        beside = [directory + "/" + link] if link != os.path.basename(binary) else []
        paths += beside + [directory + "/.debug/" + link, SYSTEM_DEBUG_DIR + directory + "/" + link]
    return paths


def shell_function(name, argument):
    """What a function in debug-funcs.sh writes."""
    return "".join(output_of("bash", "-c", '. "$1/debug-funcs.sh" && "$2" "$3"', "bash", TOOLS, name, argument)).strip("\n")


class Entry:
    """A debugging information entry. A name that couldn't be one in C is kept as UNUSABLE_NAME."""
    __slots__ = "offset", "tag", "parent", "attributes", "children"

    def __init__(self, offset, tag, parent):
        self.offset, self.tag, self.parent, self.attributes, self.children = offset, tag, parent, {}, []
        if parent:
            parent.children.append(self)

    @property
    def name(self):
        return self.attributes.get("name")

    def is_named(self):
        return "name" in self.attributes or UNUSABLE_NAME in self.attributes

    def number(self, attribute):
        value = self.attributes.get(attribute)
        return value if isinstance(value, int) else None

    def in_scope(self):
        """What is in a function, blocks included."""
        for child in self.children:
            yield child
            if child.tag == "lexical_block":
                yield from child.in_scope()

    def with_descendants(self):
        yield self
        for child in self.children:
            yield from child.with_descendants()

    def may_be_at(self, address):
        """Whether a function has code there, as far as its entry says. One that the linker has removed begins at 0."""
        if "low_pc" not in self.attributes:
            return "ranges" in self.attributes
        start, end = self.number("low_pc"), self.number("high_pc")
        return start is None or end is None or 0 < start <= address < end

    def read_attribute(self, key, form, value):
        if key in TEXT_ATTRIBUTES:
            if key == "name" and self.tag != "compile_unit":
                allowed = BASE_TYPE_NAME if self.tag == "base_type" else IDENTIFIER
                if not allowed.fullmatch(value):
                    key = UNUSABLE_NAME
        elif key in REFERENCE_ATTRIBUTES:
            reference = REFERENCE.match(value)
            value = int(reference[1], 16) if reference else None
        elif form and form.startswith("addrx"):
            # readelf 2.38 looks these up in the wrong place
            value = None
        else:
            number = NUMBER.match(value)
            value = int(number[1], 0) if number else value
            if key == "high_pc" and form != "addr" and number:
                start = self.number("low_pc")
                value = None if start is None else start + value
        self.attributes[key] = value


def read_entries(texts):
    """Yields each entry when the next one begins, so with its attributes, but without its children."""
    ancestors, entry = [], None
    for text in texts:
        start = ENTRY.match(text)
        if start:
            if entry:
                yield entry
            entry = None
            if start[3]:
                del ancestors[int(start[1], 16):]
                entry = Entry(int(start[2], 16), start[3], ancestors[-1] if ancestors else None)
                ancestors.append(entry)
        elif entry:
            attribute = ATTRIBUTE.match(text)
            if attribute:
                entry.read_attribute(*attribute.groups())
    if entry:
        yield entry


class LineTable:
    """files: number -> name. sequences: (first address, end, rows), with each row as (address, file number, line, column).

    A sequence at address 0 is of code that the linker has removed, and is left out."""

    def __init__(self):
        self.directories, self.files, self.sequences, self.part = {}, {}, [], None
        self.begin_sequence()

    def begin_sequence(self):
        self.file, self.line, self.column, self.start, self.address, self.rows = 1, 1, 0, None, 0, []

    def read(self, text):
        part = TABLE_PART.match(text)
        if part:
            self.part = part[1] or part[2]
        elif self.part == "Line Number":
            self.read_statement(text)
        elif self.part:
            name = TABLE_NAME.match(text)
            if name and self.part == "Directory":
                self.directories[int(name[1])] = name[3]
            elif name:
                # directory 0 is the build directory, whether it is listed or not
                directory = int(name[2] or 0)
                self.files[int(name[1])] = os.path.join(self.directories.get(directory, "") if directory else "", name[3])

    def read_statement(self, text):
        address = re.search(r"(?:Address|PC) .*?\bto (0x[0-9a-f]+)", text)
        if address:
            self.address = int(address[1], 16)
            if self.start is None:
                self.start = self.address
        line = re.search(r"Line by -?\d+ to (\d+)", text)
        if line:
            self.line = int(line[1])
        if "]  Special opcode" in text or "]  Copy" in text:
            self.rows.append((self.address, self.file, self.line, self.column))
        elif "]  Set column to" in text:
            self.column = int(re.search(r"to (\d+)", text)[1])
        elif "]  Set File Name to entry" in text:
            self.file = int(re.search(r"entry (\d+)", text)[1])
        elif text.rstrip().endswith("End of Sequence"):
            if self.start:
                self.sequences.append((self.start, self.address, self.rows))
            self.begin_sequence()


def read_line_tables(path):
    """offset -> LineTable"""
    tables, table = {}, None
    for text in output_of("readelf", "-wNl", path):
        offset = TABLE_OFFSET.match(text)
        if offset:
            table = tables[int(offset[1], 16)] = LineTable()
        elif table:
            table.read(text)
    return tables


class DebugInfo:
    def __init__(self, binary):
        self.path, self.code = find_debug_file(binary), Binary(binary)
        self.tables = read_line_tables(self.path)
        self.unit_offsets = self.find_units()
        self.sequences = [(start, end, offset, rows)
            for offset, table in self.tables.items() for start, end, rows in table.sequences]
        self.units = {}
        self.link_step = linkstep.LinkStep(self.roots, self.tables, self.read_unit, self.read_functions, self.parts_of)

    def find_units(self):
        """line table -> unit, for the C units that can be read"""
        roots = list(read_entries(output_of("readelf", "-W", "-wNi", "--dwarf-depth=1", self.path)))
        self.went_through_dwz = any(root.tag == "partial_unit" for root in roots) \
            or any(" .gnu_debugaltlink " in text for text in output_of("readelf", "-W", "-S", self.path))
        if self.went_through_dwz:
            print("warning: %s: dwz has processed this debug info and moved types out of its units: it can't be used, and calls that need "
                "these types get none" % self.path, file=sys.stderr)
        roots = self.roots = [root for root in roots if root.tag == "compile_unit"]
        uses = Counter(root.number("stmt_list") for root in roots)
        units = [root for root in roots if root.number("language") in C_LANGUAGES and root.number("stmt_list") is not None
            and root.name not in NOT_OF_A_FILE]
        shared = [root for root in units if uses[root.number("stmt_list")] > 1]
        misnamed = [root for root in units if root not in shared and root.number("str_offsets_base") not in (None, FIRST_STRING_OFFSETS)]
        reasons = []
        if misnamed:
            reasons.append("readelf gives %d the names of another unit, as clang wrote DWARF 5 (compile with -gdwarf-4)" % len(misnamed))
        if shared:
            reasons.append("%d share a line table, as LLVM wrote an assembly file for several units (let it write an object file)" % len(shared))
        if reasons:
            print("warning: %s: %d of its %d C units are left out: %s"
                % (self.path, len(misnamed + shared), len(units), "; ".join(reasons)), file=sys.stderr)
        left_out = {root.offset for root in misnamed + shared}
        return {root.number("stmt_list"): root.offset for root in units if root.offset not in left_out}

    def sequence_at(self, address):
        """(line table, rows) of the code at this address. None if there is none, or if the linker has folded several functions into it."""
        covering = [(table, rows) for start, end, table, rows in self.sequences if start <= address < end]
        return covering[0] if len(covering) == 1 else None

    def table_at(self, address):
        """The line table of the unit that the code at this address was compiled in. None if there is none, or if it isn't C. For a call in an
        inlined allocation function, it is the unit of what calls that."""
        sequence = self.sequence_at(address)
        table = sequence and sequence[0]
        if table in self.link_step.units:
            origins = [origin for origin, _ in self.link_step.frames(table, address) if origin.name not in allocation_functions()]
            table = self.link_step.table_of(origins[0]) if origins else None
        return table if table in self.unit_offsets else None

    def is_described(self, address):
        """Whether the debug info says which function the code at this address is in, whatever its language."""
        sequence = self.sequence_at(address)
        return bool(sequence) and (sequence[0] not in self.link_step.units or bool(self.link_step.frames(sequence[0], address)))

    def unit_at(self, address):
        """The unit with the line table that table_at() gives, or None."""
        table = self.table_at(address)
        if table is not None and table not in self.units:
            self.units[table] = Unit(self.read_unit(self.unit_offsets[table]), self.tables[table])
            self.link_step.complete(self.units[table])
        return self.units.get(table)

    def unit_from(self, root):
        """The unit with this first entry, or None if it can't be read. It isn't kept."""
        table = root.number("stmt_list")
        return Unit(self.read_unit(root.offset), self.tables[table]) if self.unit_offsets.get(table) == root.offset else None

    @functools.lru_cache(maxsize=None)
    def roots_with(self, file):
        """The first entries of all units whose line table has this file, spelled as in a Frame."""
        found = []
        for root in self.roots:
            table, comp_dir = self.tables.get(root.number("stmt_list")), root.attributes.get("comp_dir", "")
            if table and root.name not in NOT_OF_A_FILE and any(os.path.join(comp_dir, name) == file for name in table.files.values()):
                found.append(root)
        return found

    def read_unit(self, offset):
        entries = []
        for entry in read_entries(output_of("readelf", "-W", "-wNi", "--dwarf-start=%d" % offset, self.path)):
            if entries and not entry.parent:
                break
            entries.append(entry)
        return entries

    def row_at(self, address):
        """The row of the line table for the code at this address, as addr2line has it: the last of those that aren't behind it."""
        _, rows = self.sequence_at(address) or (None, [])
        i = bisect.bisect(rows, (address, math.inf)) - 1
        return rows[i] if i >= 0 else None

    def place_of(self, address, unit):
        """(file, line) of the code at this address in a unit, or None. The part of a function that is hardly ever run can be without lines."""
        row = self.row_at(address)
        if not row:
            return None
        table = self.sequence_at(address)[0]
        files = self.link_step.files_in(unit, table) if table in self.link_step.units else unit.files
        return files.get(row[1]), row[2]

    @functools.cached_property
    def ranges(self):
        """offset -> [(start, end)] of the code of an entry that has several parts"""
        found, first = {}, None
        for text in output_of("readelf", "-W", "-wNR", self.path):
            row = re.match(r" +([0-9a-f]{8}) (?:([0-9a-f]+) ([0-9a-f]+)|(<End of list>))?", text)
            if row and row[4]:
                first = None
            elif row:
                first = int(row[1], 16) if first is None else first
                found.setdefault(first, [])
                if row[2]:
                    found[first].append((int(row[2], 16), int(row[3], 16)))
        return found

    def parts_of(self, entry):
        """[(start, end)] of the code of a function"""
        if "ranges" in entry.attributes:
            return self.ranges.get(entry.number("ranges"), [])
        start, end = entry.number("low_pc"), entry.number("high_pc")
        return [(start, end)] if start and end else []

    @functools.cached_property
    def symbols(self):
        """address -> the names of the functions there"""
        found = {}
        for path in {self.path, self.code.path}:
            for text in output_of("readelf", "-W", "-s", path):
                symbol = re.match(r" *\d+: ([0-9a-f]+) +\w+ FUNC +\w+ +\w+ +(?!UND)\w+ ([^\s@]+)", text)
                if symbol:
                    found.setdefault(int(symbol[1], 16), set()).add(symbol[2])
        return found

    @functools.cached_property
    def jumps(self):
        """address -> where functions are that are only a jump to it"""
        found = {}
        for address in self.symbols:
            found.setdefault(self.code.jump(self.code.after_landing(address)), []).append(address)
        return found

    def read_functions(self):
        """The entries of the functions that all units declare or define, without what is in them"""
        for entry in read_entries(output_of("readelf", "-W", "-wNi", "--dwarf-depth=2", self.path)):
            if entry.tag == "subprogram" and entry.parent:
                entry.parent.children.remove(entry)
                yield entry

    def frames(self, address):
        """The function at this address and those it is inlined in, innermost first. Nothing if they aren't in the unit there."""
        unit = self.unit_at(address)
        if not unit:
            return []
        if self.sequence_at(address)[0] in self.link_step.units:
            return self.link_frames(address, unit)
        output = [text.rstrip("\n") for text in output_of("addr2line", "-fi", "-e", self.path, hex(address))]
        frames = []
        for function, place in zip(output[::2], output[1::2]):
            known = re.match(r"(.*):([1-9]\d*)(?: \(discriminator \d+\))?$", place)
            if not known:
                return []
            frames.append(Frame(function, known[1], int(known[2])))
        # addr2line may take a removed function, which begins at 0, for what is really there
        places = [(frame.file, frame.line) for frame in frames]
        is_there = places and places[0] == self.place_of(address, unit) and unit.inlined_calls.issuperset(places[1:]) \
            and unit.has_code_at(frames[-1].function, address)
        return frames if is_there else []

    def link_frames(self, address, unit):
        """The same for code from the link step. Only the files of this unit are known."""
        frames, place = [], self.place_of(address, unit)
        for origin, entry in self.link_step.frames(self.sequence_at(address)[0], address):
            if not place or not place[1]:
                return []
            frames.append(Frame(origin.name, *place))
            table = self.link_step.table_of(entry)
            place = self.link_step.files_in(unit, table).get(entry.number("call_file")), entry.number("call_line")
        return frames


class Unit:
    """A compilation unit. root: its first entry. files: number -> name, spelled as in a Frame."""

    def __init__(self, entries, table):
        self.root, self.entries, self.layouts = entries[0], {e.offset: e for e in entries}, {}
        self.elsewhere = {}     # offset -> entry, for functions of other units that this one refers to
        self.comp_dir = self.root.attributes.get("comp_dir", "")
        self.files = {number: os.path.join(self.comp_dir, name) for number, name in table.files.items()}
        self.lines = {name: set() for name in self.files.values()}
        for _, _, rows in table.sequences:
            for _, number, line, _ in rows:
                if number in self.files:
                    self.lines[self.files[number]].add(line)
        if self.was_undone():
            self.merge_twins()
        self.typedefs = {e.name: e for e in self.root.children if e.tag == "typedef" and e.name}

    def was_undone(self):
        """Whether undwz.py has put entries back here. Such a unit imports itself."""
        imports = (REFERENCE.match(str(entry.attributes.get("import"))) for entry in self.root.children if entry.tag == "imported_unit")
        return any(found and int(found[1], 16) == self.root.offset for found in imports)

    def merge_twins(self):
        """dwz -m can leave a unit an entry of its own beside an equal one that several binaries share. The first one stays. Two are equal if
        they say the same, and so do all that they refer to. Functions stay, as the shared one can lack its variables."""
        groups = {}
        for entry in self.root.children:
            if "decl_line" in entry.attributes and entry.tag != "subprogram":
                groups.setdefault(self.saying(entry), []).append(entry)
        groups = [group for group in groups.values() if len(group) > 1]
        kinds, todo = {}, [entry for group in groups for entry in group]
        while todo:
            entry = todo.pop()
            if entry.offset not in kinds:
                kinds[entry.offset] = self.saying(entry)
                todo += entry.children + [self.entries[to] for to in self.targets(entry) if to in self.entries]
        count = 0
        for _ in range(ROUNDS_LIMIT):
            if len(set(kinds.values())) == count:
                break
            numbers = {kind: number for number, kind in enumerate(set(kinds.values()))}
            count, kinds = len(numbers), {offset: numbers[kind] for offset, kind in kinds.items()}
            kinds = {offset: (kind, *(kinds.get(to, (to,)) for to in self.targets(self.entries[offset])),
                *(kinds[child.offset] for child in self.entries[offset].children)) for offset, kind in kinds.items()}
        else:
            return
        instead = {}
        for group in groups:
            first = {}
            for entry in group:
                twin = first.setdefault(kinds[entry.offset], entry)
                if twin is not entry:
                    instead.update((e.offset, t.offset) for e, t in zip(entry.with_descendants(), twin.with_descendants()))
        self.root.children = [entry for entry in self.root.children if entry.offset not in instead]
        self.entries = {offset: entry for offset, entry in self.entries.items() if offset not in instead}
        for entry in self.entries.values():
            for attribute in REFERENCE_ATTRIBUTES & entry.attributes.keys():
                entry.attributes[attribute] = instead.get(entry.attributes[attribute], entry.attributes[attribute])

    def saying(self, entry):
        """What an entry says itself, but not what it refers to."""
        said = {key: value for key, value in entry.attributes.items() if key not in REFERENCE_ATTRIBUTES and key != "sibling"}
        if "decl_file" in said:
            said["decl_file"] = os.path.normpath(self.files.get(said["decl_file"], ""))
        return entry.tag, len(entry.children), frozenset(said.items())

    def targets(self, entry):
        return [entry.attributes.get(attribute) for attribute in sorted(REFERENCE_ATTRIBUTES)]

    @functools.cached_property
    def inlined_calls(self):
        """Where the calls of inlined functions are, as (file, line). The line table doesn't always have them."""
        return {(self.files.get(e.number("call_file")), e.number("call_line"))
            for e in self.entries.values() if e.tag == "inlined_subroutine"}

    def has_code_at(self, function, address):
        return any(e.tag == "subprogram" and e.may_be_at(address) and function in self.names_of(e) for e in self.entries.values())

    def names_of(self, function):
        """Its name and its linkage name. They can be in another entry for the same function."""
        other = self.referred_function(function)
        return {e.attributes[key] for e in (function, other) if e for key in ("name", "linkage_name") if key in e.attributes}

    def referred_function(self, function):
        """The entry that says more about a function, or None."""
        offset = function.attributes.get("specification", function.attributes.get("abstract_origin"))
        return self.entries.get(offset) or self.elsewhere.get(offset)

    def declarations(self):
        """C declarations of everything."""
        return Declarations(self).lines

    def declared_at(self, function):
        """Where the definitions of this name are, as (file, line)."""
        places = set()
        for entry in self.root.children:
            if entry.tag == "subprogram" and "declaration" not in entry.attributes:
                specification = self.entries.get(entry.attributes.get("specification"))
                described = dict(specification.attributes if specification else {}, **entry.attributes)
                file, line = self.files.get(described.get("decl_file")), described.get("decl_line")
                if function in self.names_of(entry) and file and line:
                    places.add((file, line))
        return places

    def variables(self, function):
        """name -> [(type, line)] of the parameters and local variables of a function"""
        found = {}
        for entry in function.in_scope():
            if entry.tag in ("formal_parameter", "variable") and entry.name and entry.name != "__PRETTY_FUNCTION__":
                found.setdefault(entry.name, []).append((self.type_of(entry), entry.number("decl_line") or 0))
        return found

    def type_of(self, entry):
        """The entry of its type. None is void."""
        if "type" not in entry.attributes:
            return None
        if entry.attributes["type"] not in self.entries:
            raise ValueError("a type is not in its unit")
        return self.entries[entry.attributes["type"]]

    def bare_type(self, entry):
        """Without typedefs and qualifiers."""
        for _ in self.entries:
            if entry is None or entry.tag != "typedef" and entry.tag not in QUALIFIERS:
                return entry
            entry = self.type_of(entry)
        raise ValueError("a type refers to itself")

    @functools.cached_property
    def referrers(self):
        """offset -> the entries that refer to the one there"""
        found = {}
        for entry in self.entries.values():
            for attribute in REFERENCE_ATTRIBUTES & entry.attributes.keys():
                found.setdefault(entry.attributes[attribute], []).append(entry)
        return found

    def abstract_name(self, entry):
        """What libdwarfpp calls a struct, union or enum: without a name of its own, by that of the only entry that refers to it and to
        no other unnamed one, or else by its offset. None if that name couldn't be one in C."""
        if entry.is_named():
            return entry.name
        referrers = self.referrers.get(entry.offset, [])
        if len(referrers) == 1 and referrers[0].tag != entry.tag and referrers[0].is_named():
            referrer = referrers[0]
            targets = (self.entries.get(referrer.attributes.get(attribute)) for attribute in REFERENCE_ATTRIBUTES)
            if not any(target and target is not entry and not target.is_named() and target.tag != referrer.tag for target in targets):
                return referrer.name
        return "0x%x" % entry.offset

    @functools.cached_property
    def types_by_name(self):
        """abstract name -> the structs, unions, enums and base types"""
        found = {}
        for entry in self.entries.values():
            if entry.tag in TAGGED:
                found.setdefault(self.abstract_name(entry), []).append(entry)
            elif entry.tag == "base_type":
                found.setdefault("bool" if entry.name == "_Bool" else entry.name, []).append(entry)
        return found

    def metadata_name(self, entry):
        """The name by which the metadata tools find a struct, union or enum. None if another type of the unit has it too, as they take the
        first one."""
        name = self.abstract_name(entry)
        return name if name and len(self.types_by_name[name]) == 1 else None

    def layout(self, entry, is_whole=True):
        """What a type is made of, equal for the same type in another unit. is_whole: a struct, union or enum isn't told by its name alone."""
        entry = self.bare_type(entry)
        if entry is None:
            return None
        if entry.tag in TAGGED and not is_whole:
            return entry.tag, entry.name
        if (entry.offset, is_whole) not in self.layouts:
            target = "type" in entry.attributes and self.layout(self.type_of(entry), is_whole and entry.tag == "array_type")
            parts = [(child.tag, child.name, *map(child.number, LAYOUT_NUMBERS), "type" in child.attributes
                and self.layout(self.type_of(child), is_whole and child.tag == "member")) for child in entry.children]
            made_of = entry.tag, entry.name, *map(entry.number, LAYOUT_NUMBERS), target, *parts
            self.layouts[entry.offset, is_whole] = hashlib.sha256(repr(made_of).encode("utf-8", errors="surrogateescape")).hexdigest()
        return self.layouts[entry.offset, is_whole]

    def tag_name(self, entry):
        """What a struct, union or enum is called in the declarations. One without a name, or not at top level, gets a new name."""
        if not entry.name:
            return "__anon_%x" % entry.offset
        return entry.name if entry.parent is self.root else "%s__local_%x" % (entry.name, entry.offset)

    def typedef_name(self, entry):
        """What a typedef is called in the declarations. None for one in a function: there may be another of its name at top level."""
        return entry.name if entry.parent is self.root or entry.name in WIDE_CHARACTERS else None

    def declared_type(self, entry):
        """The entry of its type, past typedefs that the declarations don't have."""
        target = self.type_of(entry)
        if target and target.tag == "typedef" and not self.typedef_name(target):
            return self.declared_type(target)
        return target

    def declare(self, entry, name=""):
        """C text that gives the name this type."""
        if entry is None:
            return "void " + name
        if entry.tag == "base_type":
            if not entry.name:
                raise ValueError("a base type has no usable name")
            return BASE_TYPES.get(entry.name, entry.name) + " " + name
        if entry.tag in TAGGED:
            return "%s %s %s" % (TAGGED[entry.tag], self.tag_name(entry), name)
        target = self.declared_type(entry)
        if entry.tag == "typedef":
            typedef = self.typedef_name(entry)
            return typedef + " " + name if typedef else self.declare(target, name)
        if entry.tag == "pointer_type":
            needs_parentheses = target and target.tag in ("array_type", "subroutine_type")
            return self.declare(target, "(*%s)" % name if needs_parentheses else "*" + name)
        if entry.tag in QUALIFIERS:
            qualifier = QUALIFIERS[entry.tag]
            if target and target.tag in ("pointer_type", "restrict_type"):
                return self.declare(target, qualifier + name)
            return qualifier + self.declare(target, name)
        if entry.tag == "array_type":
            return self.declare(target, name + "".join("[%d]" % self.length(e) for e in entry.children))
        if entry.tag == "subroutine_type":
            return self.declare(target, name + self.parameters(entry))
        raise ValueError("no C type: " + entry.tag)

    def length(self, dimension):
        count, last = dimension.number("count"), dimension.number("upper_bound")
        if count is None:
            count = 0 if last is None else last + 1
        return count if 0 <= count < 1 << 62 else 0

    def parameters(self, function, with_names=False):
        """The parameter list of a function or function type."""
        texts = [self.declare(self.type_of(e), with_names and e.name or "")
            for e in function.children if e.tag == "formal_parameter"]
        if any(e.tag == "unspecified_parameters" for e in function.children):
            return "(%s)" % ", ".join(texts + ["..."] if texts else [])
        return "(%s)" % (", ".join(texts) or ("void" if "prototyped" in function.attributes else ""))

    def define(self, entry):
        """C text that defines a struct, union or enum."""
        return self.declare(entry) + self.body(entry)

    def body(self, entry):
        if entry.tag == "enumeration_type":
            return "{ %s }" % ", ".join("%s = %d" % (e.name, e.number("const_value")) for e in entry.children if e.name)
        members = []
        for member in entry.children:
            if member.tag != "member":
                continue
            target, bits = self.type_of(member), member.number("bit_size")
            if not member.name and target and target.tag in STRUCTS and not target.name:
                members.append("%s %s;" % (STRUCTS[target.tag], self.body(target)))
            elif member.name:
                members.append(self.declare(target, member.name) + ("" if bits is None else " : %d" % bits) + ";")
        return "{ %s }" % " ".join(members)


class Declarations:
    """C declarations for one unit, each after those it needs: of what these words need, or of everything. The words are those of a function,
    without its own name.

    Each wide character type is an enum of its own here, so that dumpallocs' answer still tells it from an integer."""

    def __init__(self, unit, words=None):
        self.unit, self.words, self.lines = unit, words, []
        self.done, self.announced, self.incomplete = set(), set(), []
        self.add_text_types()
        self.add_types()
        self.add_standard_types()
        self.add_variables_and_functions()
        self.complete()

    def add_type(self, entry):
        """Also declares this type, for example that of a local variable."""
        self.need(entry, True)
        self.complete()

    def is_used(self, name):
        return self.words is None or name in self.words

    def add_text_types(self):
        for name in WIDE_CHARACTERS:
            self.lines.append("enum __text_%s { __text_%s_0 = -1, __text_%s_1 = 1 };" % (name, name, name))
        self.lines.append("typedef __builtin_va_list __gnuc_va_list; typedef __builtin_va_list va_list;")

    def add_types(self):
        types = [e for e in self.unit.root.children if e.name != "__va_list_tag"]
        for entry in types:
            if entry.tag == "enumeration_type" and any(self.is_used(e.name) for e in [entry] + entry.children):
                self.need(entry, True)
            elif entry.tag in STRUCTS and entry.name and self.is_used(entry.name):
                self.announce(entry)
        for entry in types:
            if (entry.tag in STRUCTS or entry.tag == "typedef") and entry.name and self.is_used(entry.name):
                self.need(entry, True)

    def add_standard_types(self):
        for name in WIDE_CHARACTERS:
            if name not in self.unit.typedefs:
                self.lines.append("typedef enum __text_%s %s;" % (name, name))
        described = {e.name for e in self.unit.root.children}
        self.lines += [text for name, text in standard_types().items() if name not in described and self.is_used(name)]

    def add_variables_and_functions(self):
        seen = set()
        for entry in self.unit.root.children:
            name = entry.name
            if entry.tag not in ("variable", "subprogram") or not name or name in seen or not self.is_used(name) \
                    or name.startswith("__builtin_") or name in WIDE_CHARACTERS:
                continue
            seen.add(name)
            if entry.tag == "subprogram" and "declaration" in entry.attributes and not {"type", "prototyped"} & entry.attributes.keys():
                # older gccs leave the type out if the function is only called
                self.lines.append("extern %s;" % (allocation_functions().get(name) or "long %s ()" % name))
                continue
            target = self.unit.type_of(entry)
            self.need(target, False)
            if entry.tag == "subprogram":
                self.need_parameters(entry)
                name += self.unit.parameters(entry)
            self.lines.append("extern %s;" % self.unit.declare(target, name))
        for name, prototype in allocation_functions().items():
            if prototype and name not in seen and self.is_used(name):
                self.lines.append("extern %s;" % prototype)
            # what repair.py calls instead in the calls that aren't asked about, so that they get no type
            self.lines.append("extern void *__other_%s ();" % name)

    def announce(self, entry):
        """A struct has to be known at top level before a parameter list mentions it."""
        if entry.offset not in self.announced:
            self.announced.add(entry.offset)
            self.lines.append(self.unit.declare(entry) + ";")
            self.incomplete.append(entry)

    def complete(self):
        while self.incomplete:
            self.need(self.incomplete.pop(0), True)

    def need(self, entry, by_value):
        """Adds what has to come before a use of this type."""
        if entry is None or entry.tag == "base_type":
            return
        if entry.tag in STRUCTS:
            self.need_struct(entry, by_value)
        elif entry.tag == "enumeration_type":
            self.define_once(entry)
        elif entry.tag == "typedef":
            self.need_typedef(entry, by_value)
        elif entry.tag == "subroutine_type":
            self.need(self.unit.type_of(entry), False)
            self.need_parameters(entry)
        else:
            by_value = entry.tag == "array_type" or by_value and entry.tag != "pointer_type"
            self.need(self.unit.type_of(entry), by_value)

    def need_parameters(self, function):
        for entry in function.children:
            if entry.tag == "formal_parameter":
                self.need(self.unit.type_of(entry), False)

    def need_struct(self, entry, by_value):
        is_at_top_level = entry.name and entry.parent is self.unit.root
        if entry.name != "__va_list_tag" and (is_at_top_level or not by_value):
            self.announce(entry)
        if by_value and entry.offset not in self.done and "declaration" not in entry.attributes:
            self.done.add(entry.offset)
            for member in entry.children:
                if member.tag == "member":
                    self.need(self.unit.type_of(member), True)
            self.lines.append(self.unit.define(entry) + ";")

    def define_once(self, enum):
        if enum.offset not in self.done and "declaration" not in enum.attributes:
            self.done.add(enum.offset)
            self.lines.append(self.unit.define(enum) + ";")

    def need_typedef(self, entry, by_value):
        target, name = self.unit.type_of(entry), self.unit.typedef_name(entry)
        if by_value or not name:
            self.need(target, by_value)
        if not name or name in self.done or name in BUILTIN_TYPEDEFS:
            return
        self.done.add(name)
        if name in WIDE_CHARACTERS:
            self.lines.append("typedef enum __text_%s %s;" % (name, name))
            return
        self.need(target, False)
        self.lines.append("typedef %s;" % self.unit.declare(target, name))


def allocation_functions():
    """name -> prototype, or None for those that only LIBALLOCS_ALLOC_FNS names, as in a normal build"""
    functions = {
        "malloc": "void *malloc (unsigned long)",
        "calloc": "void *calloc (unsigned long, unsigned long)",
        "realloc": "void *realloc (void *, unsigned long)"}
    for name in re.findall(r"([A-Za-z_]\w*)\(", os.environ.get("LIBALLOCS_ALLOC_FNS", "")):
        functions.setdefault(name, None)
    return functions


@functools.lru_cache(maxsize=None)
def standard_types():
    """name -> declaration, for the types of the headers that every C compiler has"""
    result = subprocess.run(["gcc", "-ffreestanding", "-E", "-P", "-xc", "-"], input="#include <stddef.h>\n#include <stdint.h>\n",
        env=ENV, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8")
    found = re.finditer(r"typedef [\w\s]*?\b(\w+)\s*;", result.stdout)
    return {m[1]: m[0] for m in found if m[1] not in WIDE_CHARACTERS}
