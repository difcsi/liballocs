#!/usr/bin/env python3
"""usage: undwz.py FILE [SHARED] OUTPUT, or undwz.py --whole FILE [SHARED] OUTPUT

Makes debug info that dwz has processed readable for the metadata generators: OUTPUT is FILE with the units it uses of the
SHARED file added at the end of each section, and with compilation units in the place of partial units. With --whole, each
unit has all its entries again instead, as before dwz; location lists and indexes don't follow, so that isn't for debuggers.
Exit status: 0 done, 1 refused, 3 nothing to do, 4 FILE needs a shared file, whose build ID is printed."""

import array, bisect, contextlib, functools, os, resource, stat, struct, sys, zlib

# FILE and SHARED may come from anywhere, so the work is bounded by the size of their sections, and messages quote no text from them.
# A length or offset is compared with what there is where it is read.
MEMORY_LIMIT, MEMORY_BASE, MEMORY_PER_BYTE = 4 << 30, 512 << 20, 16
SECTION_LIMIT = 1 << 30
COPIES_LIMIT = 64 << 20
# what --whole may write and look at. Real files took up to 7 bytes for each of .debug_info, and 1 for each of .debug_line.
WHOLE_BASE, WHOLE_PER_BYTE, NAMES_PER_BYTE = 4 << 20, 24, 4
NAME_LIMIT = 4096
CHUNK = 1 << 20

REFUSED, NOTHING_TO_DO, SHARED_NEEDED = 1, 3, 4

SHF_COMPRESSED, ELFCOMPRESS_ZLIB, SHT_PROGBITS, SHT_NOBITS = 0x800, 1, 1, 8
COMPILE_UNIT, PARTIAL_UNIT, IMPORTED_UNIT, SUBPROGRAM = 0x11, 0x3c, 0x3d, 0x2e
AT_NAME, AT_STMT_LIST, AT_LANGUAGE, AT_COMP_DIR, AT_PRODUCER, AT_DECLARATION, LANG_C99 = 3, 0x10, 0x13, 0x1b, 0x25, 0x3c, 0xc
AT_DECL_FILE, AT_CALL_FILE = 0x3a, 0x58
# what gcc calls the units that it makes when it links (-flto)
LINK_STEP = b"<artificial>"
GNU = b"GNU "
UT_COMPILE, UT_PARTIAL = 1, 3
DATA2, DATA4, DATA8, STRING, BLOCK, STRP, UDATA, REF_ADDR, SEC_OFFSET, EXPRLOC, LINE_STRP, IMPLICIT_CONST = \
    5, 6, 7, 8, 9, 0xe, 0xf, 0x10, 0x17, 0x18, 0x1f, 0x21
REF4, REFS_IN_UNIT = 0x13, {0x11, 0x12, 0x13, 0x14, 0x15}
GNU_REF_ALT, GNU_STRP_ALT = 0x1f20, 0x1f21
TEXT_FORMS = STRING, STRP, LINE_STRP, GNU_STRP_ALT
SUPPLEMENTARY = 0x1c, 0x1d, 0x24
FIXED = {1: 8, 5: 2, DATA4: 4, DATA8: 8, 0xb: 1, 0xc: 1, STRP: 4, REF_ADDR: 4, 0x11: 1, 0x12: 2, 0x13: 4, 0x14: 8, SEC_OFFSET: 4,
    0x19: 0, 0x1e: 16, LINE_STRP: 4, 0x20: 8, IMPLICIT_CONST: 0, 0x25: 1, 0x26: 2, 0x27: 3, 0x28: 4, 0x29: 1, 0x2a: 2, 0x2b: 3,
    0x2c: 4, GNU_REF_ALT: 4, GNU_STRP_ALT: 4}
LEB = {0xd, UDATA, 0x15, 0x1a, 0x1b, 0x22, 0x23, 0x1f01, 0x1f02}
BLOCKS = {0xa: 1, 3: 2, 4: 4}
# offsets into, or indices of, sections that are not merged
ELSEWHERE = {SEC_OFFSET, 0x1a, 0x1b, 0x22, 0x23, 0x25, 0x26, 0x27, 0x28, 0x29, 0x2a, 0x2b, 0x2c, 0x1f01, 0x1f02}
CONSTANT = {0xb, 5, DATA4, DATA8, 0xd, UDATA}
# attributes whose data4 or data8 is an offset into .debug_loc, .debug_ranges or .debug_macinfo before DWARF 4
OFFSETS_AS_DATA = {2, 0x19, 0x2a, 0x38, 0x40, 0x43, 0x46, 0x48, 0x4a, 0x4d, 0x55, 0x2119, 0x2132, 0x2133, 0x2137}
OPS_WITH_REFS = {0x9a, 0xa0, 0xf2, 0xfd}
INDEXES = ".debug_aranges", ".debug_names", ".gdb_index", ".debug_pubnames", ".debug_pubtypes", ".debug_gnu_pubnames", ".debug_gnu_pubtypes"
MERGED = ".debug_info", ".debug_abbrev", ".debug_str", ".debug_line", ".debug_line_str"

class Refused(Exception):
    pass

MALFORMED = Refused, IndexError, KeyError, OverflowError, ValueError, struct.error, zlib.error

def u16(b, o): return struct.unpack_from("<H", b, o)[0]
def u32(b, o): return struct.unpack_from("<I", b, o)[0]
def put32(b, o, v): struct.pack_into("<I", b, o, v)

def uleb(b, o):
    r = 0
    for shift in range(0, 70, 7):
        c = b[o]
        o += 1
        r |= (c & 0x7f) << shift
        if c < 0x80:
            return r, o
    raise Refused("malformed number")

def to_uleb(n):
    r = bytearray()
    while n >= 0x80:
        r.append(n & 0x7f | 0x80)
        n >>= 7
    r.append(n)
    return r

def sleb(n):
    r = bytearray()
    while n >= 0x40:
        r.append(n & 0x7f | 0x80)
        n >>= 7
    r.append(n)
    return r

class Elf:
    def __init__(self, path, what):
        self.what = what
        try:
            self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except (OSError, ValueError) as e:
            raise Refused("%s: %s" % (what, getattr(e, "strerror", None) or "bad name"))
        s = os.fstat(self.fd)
        if not stat.S_ISREG(s.st_mode):
            raise Refused(what + " is not a regular file")
        self.size = s.st_size
        ident = os.pread(self.fd, 6, 0)
        if ident[:4] != b"\177ELF" or len(ident) < 6 or ident[4] not in (1, 2) or ident[5] not in (1, 2):
            raise Refused(what + " is not an ELF file")
        order, wide = "<" if ident[5] == 1 else ">", ident[4] == 2
        self.is_supported = wide and order == "<"
        layout = struct.Struct(order + ("IIQQQQIIQQ" if wide else "10I"))
        self.header = bytearray(self.read(0, 64 if wide else 52))
        shoff = struct.unpack_from(order + ("Q" if wide else "I"), self.header, 0x28 if wide else 0x20)[0]
        entry_size, n, self.strndx = struct.unpack_from(order + "HHH", self.header, 0x3a if wide else 0x2e)
        if n and entry_size != layout.size:
            raise Refused(what + " has a bad section header table")
        table = self.read(shoff, n * layout.size) if n else b""
        self.sections = [list(h) for h in layout.iter_unpack(table)]
        self.names = b"".join(self.chunks(self.strndx)) if self.strndx < n else b""

    def read(self, offset, size):
        if offset + size > self.size:
            raise Refused(self.what + " is truncated")
        data = os.pread(self.fd, size, offset)
        if len(data) != size:
            raise Refused(self.what + " is truncated")
        return data

    def find(self, name):
        """The numbers of the sections with that name."""
        return [i for i, h in enumerate(self.sections) if self.names.startswith(name.encode() + b"\0", h[0])]

    def chunks(self, number):
        section = self.sections[number]
        flags, offset, size = section[2], section[4], section[5]
        if section[1] == SHT_NOBITS:
            return
        if offset + size > self.size:
            raise Refused(self.what + " is truncated")
        if not flags & SHF_COMPRESSED:
            if size > SECTION_LIMIT:
                raise Refused(self.what + " has a section that is too large")
            for o in range(offset, offset + size, CHUNK):
                yield self.read(o, min(CHUNK, offset + size - o))
            return
        if size < 24:
            raise Refused(self.what + " is truncated")
        kind, _, full_size, _ = struct.unpack("<IIQQ", self.read(offset, 24))
        if kind != ELFCOMPRESS_ZLIB:
            raise Refused(self.what + " is not compressed with zlib")
        if full_size > SECTION_LIMIT:
            raise Refused(self.what + " has a section that is too large")
        z, left = zlib.decompressobj(), full_size
        for o in range(offset + 24, offset + size, CHUNK):
            data, piece = self.read(o, min(CHUNK, offset + size - o)), None
            while data or piece:
                piece = z.decompress(data, CHUNK)
                data = z.unconsumed_tail
                left -= len(piece)
                if left < 0:
                    break
                yield piece
            if z.eof or left < 0:
                break
        if left:
            raise Refused(self.what + " has a section whose size is not what it says")

    def section(self, name):
        found = self.find(name)
        if len(found) > 1:
            raise Refused("%s has several sections %s" % (self.what, name))
        data = bytearray()
        for piece in self.chunks(found[0]) if found else ():
            data += piece
        return data

    def write(self, path, contents, dropped):
        """A copy with other contents in these sections. What was in the file stays where it was."""
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o666)
        except OSError as e:
            raise Refused("the output: " + e.strerror)
        try:
            with open(fd, "wb") as f:
                for o in range(0, self.size, CHUNK):
                    f.write(self.read(o, min(CHUNK, self.size - o)))
                self.write_sections(f, contents, dropped)
        except BaseException as e:
            os.unlink(path)
            if isinstance(e, OSError):
                raise Refused("the output: " + e.strerror)
            raise

    def write_sections(self, f, contents, dropped):
        names, sections = self.names + b"\0", [list(h) for h in self.sections]
        def align():
            f.write(bytes(-f.tell() % 8))
        for name, pieces in contents.items():
            found = self.find(name)
            if found:
                h = sections[found[0]]
            elif any(map(len, pieces)):
                h = [len(names), SHT_PROGBITS, 0x30 if "str" in name else 0, 0, 0, 0, 0, 0, 1, 1 if "str" in name else 0]
                names += name.encode() + b"\0"
                sections.append(h)
            else:
                continue
            align()
            h[1], h[2], h[4], h[8] = SHT_PROGBITS, h[2] & ~SHF_COMPRESSED, f.tell(), 1
            for piece in pieces:
                f.write(piece)
            h[5] = f.tell() - h[4]
        # an empty one in its place, so that the others keep their numbers
        for i in (i for name in dropped for i in self.find(name)):
            sections[i] = [len(self.names)] + [0] * 9
        h = sections[self.strndx]
        h[2], h[4], h[5] = h[2] & ~SHF_COMPRESSED, f.tell(), len(names)
        f.write(names)
        align()
        header = bytearray(self.header)
        struct.pack_into("<Q", header, 0x28, f.tell())
        struct.pack_into("<H", header, 0x3c, len(sections))
        for h in sections:
            f.write(struct.pack("<IIQQQQIIQQ", *h))
        f.seek(0)
        f.write(header)

def declarations(b, o):
    """The entries of the abbreviation table there: code, tag, where the tag is, attributes, where their list ends, where the next is."""
    while True:
        code, tag_at = uleb(b, o)
        if not code:
            yield 0, 0, 0, (), 0, tag_at
            return
        tag, o = uleb(b, tag_at)
        o, attributes = o + 1, []
        while True:
            last = o
            at, form_at = uleb(b, o)
            form, o = uleb(b, form_at)
            if not at and not form:
                break
            value = None
            if form == IMPLICIT_CONST:
                value, o = uleb(b, o)
            attributes.append((at, form, value, form_at))
        yield code, tag, tag_at, attributes, last, o

class Start:
    """A section of which only the first part may be needed, and that in order."""
    def __init__(self, pieces):
        self.pieces, self.start, self.data = pieces, 0, b""

    def read(self, offset, size):
        while offset + size > self.start + len(self.data):
            piece = next(self.pieces, None)
            if piece is None:
                break
            kept = self.data[max(0, offset - self.start):]
            self.start += len(self.data) - len(kept)
            self.data = kept + piece
        return self.data[offset - self.start:offset - self.start + size]

def after(info, p, form, version, end):
    """Where the value of an attribute ends."""
    if form == REF_ADDR and version == 2:
        return p + 8
    if form in FIXED:
        return p + FIXED[form]
    if form in LEB:
        while info[p] >= 0x80:
            p += 1
        return p + 1
    if form == STRING:
        return info.index(0, p, end) + 1
    if form in BLOCKS:
        return p + BLOCKS[form] + int.from_bytes(info[p:p + BLOCKS[form]], "little")
    n, p = uleb(info, p)
    return p + n

def has_partial_units(elf):
    """Reads only the header and the tag of each unit. What it can't follow, it leaves to the generators."""
    if not elf.is_supported or not elf.find(".debug_info"):
        return False
    try:
        info, abbrevs = Start(elf.chunks(elf.find(".debug_info")[0])), elf.section(".debug_abbrev")
        # by the offset of a table: the tags read so far, the rest of it, and where that starts
        tables, left, o = {}, len(abbrevs), 0
        while True:
            b = info.read(o, 24)
            if len(b) < 12 or u32(b, 0) >= 0xfffffff0:
                return False
            if u16(b, 4) >= 5:
                if b[6] == UT_PARTIAL:
                    return True
            else:
                offset, root = u32(b, 6), uleb(b, 11)[0]
                if offset >= len(abbrevs):
                    return False
                table = tables.setdefault(offset, [{}, declarations(abbrevs, offset), offset])
                while root not in table[0]:
                    code, tag, _, _, _, end = next(table[1])
                    table[0][code] = tag
                    left -= end - table[2]
                    table[2] = end
                    if not code or left < 0:
                        return False
                if table[0][root] == PARTIAL_UNIT:
                    return True
            o += 4 + u32(b, 0)
    except (MemoryError,) + MALFORMED:
        return False

SKIP, SKIP_LEB, SKIP_STRING, SKIP_BLOCK, SKIP_EXPRESSION, REFERENCE, SHARED_REFERENCE, OFFSET, LANGUAGE, \
    MAYBE_OFFSET, COPY, OMIT, FILE, FUNCTION_FILE, OWN, SHARED = range(16)

class Table:
    """entries: by code, what to do with the attributes of such a DIE; those that take no space are left out. units: by code, the
    attributes of units"""
    __slots__ = "entries", "units", "partial", "end"

class Abbrevs:
    def __init__(self, data, is_shared):
        self.data, self.is_shared, self.tables, self.copies, self.alt_forms = data, is_shared, {}, {}, {}
        self.size = self.left = len(data)

    def table(self, offset):
        t = self.tables.get(offset)
        if not t:
            if offset >= self.size:
                raise Refused("malformed debug info: no abbreviations at 0x%x" % offset)
            t = self.tables[offset] = Table()
            t.entries, t.units, t.partial = {}, {}, []
            start = offset
            for code, tag, tag_at, attributes, last, t.end in declarations(self.data, offset):
                self.left -= t.end - start
                start = t.end
                if self.left < 0:
                    raise Refused("abbreviation tables overlap")
                if code in t.entries:
                    raise Refused("an abbreviation has two meanings")
                if code:
                    t.entries[code] = self.entry(tag, attributes)
                if tag in (COMPILE_UNIT, PARTIAL_UNIT):
                    t.units[code] = attributes
                if tag == PARTIAL_UNIT:
                    if self.data[tag_at] != PARTIAL_UNIT:
                        raise Refused("malformed number")
                    t.partial.append((tag_at, last, any(a[0] == AT_LANGUAGE for a in attributes)))
        return t

    def entry(self, tag, attributes):
        steps, language = [], None
        is_unit = tag in (COMPILE_UNIT, PARTIAL_UNIT)
        for at, form, value, form_at in attributes:
            if form in SUPPLEMENTARY:
                raise Refused("a supplementary file (DWARF 5) is not supported")
            if form in (GNU_REF_ALT, GNU_STRP_ALT):
                if self.is_shared:
                    raise Refused("the shared file refers to another shared file")
                if self.data[form_at] < 0x80 or self.data[form_at + 1] >= 0x80:
                    raise Refused("malformed number")
                self.alt_forms[form_at] = REF_ADDR if form == GNU_REF_ALT else STRP
            if is_unit and at == AT_LANGUAGE:
                if form == IMPLICIT_CONST:
                    language = value
                elif form in CONSTANT:
                    steps.append((LANGUAGE, FIXED.get(form)))
                    continue
                else:
                    raise Refused("a language with form 0x%x is not supported" % form)
            if form == GNU_REF_ALT:
                step = SHARED_REFERENCE, None
            elif form == REF_ADDR:
                step = REFERENCE, None
            elif form == GNU_STRP_ALT or self.is_shared and form == STRP:
                step = OFFSET, ".debug_str"
            elif self.is_shared and form == LINE_STRP:
                step = OFFSET, ".debug_line_str"
            elif self.is_shared and at == AT_STMT_LIST and form in (SEC_OFFSET, DATA4):
                step = OFFSET, ".debug_line"
            elif self.is_shared and (at == AT_STMT_LIST or form in ELSEWHERE):
                raise Refused("attribute 0x%x with form 0x%x in the shared file is not supported" % (at, form))
            elif self.is_shared and at in OFFSETS_AS_DATA and form in (DATA4, DATA8):
                step = MAYBE_OFFSET, (at, form)
            elif form in FIXED:
                if not FIXED[form]:
                    continue
                step = SKIP, FIXED[form]
                if steps and steps[-1][0] == SKIP:
                    step = SKIP, steps.pop()[1] + FIXED[form]
            elif form in LEB:
                step = SKIP_LEB, None
            elif form == STRING:
                step = SKIP_STRING, None
            elif form == EXPRLOC or form == BLOCK:
                step = SKIP_EXPRESSION, None
            elif form in BLOCKS:
                step = SKIP_BLOCK, BLOCKS[form]
            else:
                raise Refused("form 0x%x is not supported" % form)
            steps.append(step)
        return tag == PARTIAL_UNIT, language, steps

    def without_alt_forms(self):
        """The new forms are written in as many bytes as the old ones."""
        for at, form in self.alt_forms.items():
            self.data[at:at + 2] = bytes((form | 0x80, 0))

    def for_compile_units(self, offset, language):
        """Where a copy of the table is that has compilation units with this language in the place of partial units."""
        key = offset, language
        if key not in self.copies:
            t, data = self.tables[offset], self.data
            copy = self.copies[key] = len(data)
            if copy - self.size + t.end - offset + 5 * len(t.partial) > self.size + COPIES_LIMIT:
                raise Refused("the abbreviations get too large")
            for tag_at, last, has_language in t.partial:
                data += data[offset:tag_at]
                data.append(COMPILE_UNIT)
                data += data[tag_at + 1:last]
                if not has_language:
                    data += bytes((AT_LANGUAGE, IMPLICIT_CONST)) + sleb(language)
                offset = last
            data += data[offset:t.end]
        return self.copies[key]

class Unit:
    """references, shared_references: indices of its first and last one in the arrays of its file"""
    __slots__ = "start", "end", "root", "version", "is_shared", "is_partial", "abbrev", "abbrev_at", "language", "references", \
        "shared_references", "moved_by", "imports", "uses", "refers_to_others", "content", "lines"

class Units:
    """All units of a file. Offsets into the shared file's strings and line tables are adjusted as they are read."""
    def __init__(self, info, abbrevs, is_shared, shared_sizes, base, with_operands=False):
        self.info, self.is_shared, self.shared_sizes, self.base, self.with_operands = info, is_shared, shared_sizes, base, with_operands
        self.abbrevs = Abbrevs(abbrevs, is_shared)
        # positions and targets
        self.references, self.shared_references = [(array.array("I"), array.array("I")) for _ in range(2)]
        self.units, self.starts, o = [], array.array("I"), 0
        while o < len(info):
            u = self.read_header(o)
            first = len(self.references[0]), len(self.shared_references[0])
            self.read_dies(u, o)
            u.references, u.shared_references = (first[0], len(self.references[0])), (first[1], len(self.shared_references[0]))
            self.units.append(u)
            self.starts.append(o)
            o = u.end

    def read_header(self, o):
        info, u = self.info, Unit()
        if u32(info, o) >= 0xfffffff0:
            raise Refused("64-bit DWARF is not supported")
        u.start, u.end, u.version, u.is_shared, u.language = o, o + 4 + u32(info, o), u16(info, o + 4), self.is_shared, None
        if u.end > len(info):
            raise Refused("the unit at 0x%x is longer than its section" % o)
        if not 2 <= u.version <= 5:
            raise Refused("DWARF version %d is not supported" % u.version)
        if u.version == 5 and info[o + 6] not in (UT_COMPILE, UT_PARTIAL):
            raise Refused("unit type %d is not supported" % info[o + 6])
        address_size = info[o + 7 if u.version == 5 else o + 10]
        if address_size != 8:
            raise Refused("address size %d is not supported" % address_size)
        u.abbrev_at = o + 8 if u.version == 5 else o + 6
        u.abbrev = u32(info, u.abbrev_at)
        return u

    def read_dies(self, u, o):
        info, end, entries = self.info, u.end, self.abbrevs.table(u.abbrev).entries
        p = root = u.root = o + 12 if u.version == 5 else o + 11
        code = uleb(info, p)[0]
        u.is_partial, language, _ = entries[code] if code else (False, None, None)
        u.language = language
        while p < end:
            code = info[p]
            p += 1
            if code >= 0x80:
                code, p = uleb(info, p - 1)
            if not code:
                continue
            for step, detail in entries[code][2]:
                if step == SKIP:
                    p += detail
                elif step == SKIP_LEB:
                    while info[p] >= 0x80:
                        p += 1
                    p += 1
                elif step == SKIP_STRING:
                    p = info.index(0, p, end) + 1
                elif step == SKIP_EXPRESSION:
                    n, p = uleb(info, p)
                    if n > end - p:
                        raise Refused("a block is longer than its unit")
                    if self.is_shared and n and info[p] in OPS_WITH_REFS:
                        raise Refused("location operation 0x%x in the shared file is not supported" % info[p])
                    if self.with_operands and n > 4 and info[p] in OPS_WITH_REFS:
                        self.references[0].append(p + 1)
                        self.references[1].append(u32(info, p + 1))
                    p += n
                elif step == SKIP_BLOCK:
                    n, p = int.from_bytes(info[p:p + detail], "little"), p + detail
                    if n > end - p:
                        raise Refused("a block is longer than its unit")
                    p += n
                elif step == MAYBE_OFFSET:
                    if u.version < 4:
                        raise Refused("attribute 0x%x with form 0x%x in the shared file is not supported" % detail)
                    p += FIXED[detail[1]]
                elif step == LANGUAGE:
                    language, p = uleb(info, p) if detail is None else (int.from_bytes(info[p:p + detail], "little"), p + detail)
                    if u.language is None:
                        u.language = language
                else:
                    value = u32(info, p)
                    if step == OFFSET:
                        if value >= self.shared_sizes[detail]:
                            raise Refused("offset 0x%x is outside the shared file's %s" % (value, detail))
                        put32(info, p, value + self.base[detail])
                    elif step == REFERENCE:
                        self.references[0].append(p)
                        self.references[1].append(value)
                        if u.version == 2:
                            # as large as an address there
                            p += 4
                            if u32(info, p):
                                raise Refused("malformed reference")
                    else:
                        if u.version == 2:
                            raise Refused("a reference to the shared file in DWARF version 2 is not supported")
                        self.shared_references[0].append(p)
                        self.shared_references[1].append(value)
                    p += 4
        if p != end:
            raise Refused("the unit at 0x%x does not end where it says" % o)
        if u.language is not None and u.language > 0xffff:
            raise Refused("language 0x%x is not supported" % u.language)

    def at(self, offset):
        i = bisect.bisect_right(self.starts, offset) - 1
        if i < 0 or offset >= self.units[i].end:
            raise Refused("%s refers to 0x%x, which is in no unit" % ("the shared file" if self.is_shared else "the file", offset))
        return self.units[i]

def reachable(own, shared):
    """The units of the file and the shared ones they use. Those without a language get one from a unit that uses them."""
    reached = set()
    # compilation units come first, as only they are sure to have a language; a partial unit may be there without being used
    todo = sorted(reversed(own.units), key=lambda u: not u.is_partial)
    while todo:
        u = todo.pop()
        if u in reached:
            continue
        reached.add(u)
        units = shared if u.is_shared else own
        for (_, to), (first, last), target in (units.references, u.references, units), (units.shared_references, u.shared_references, shared):
            v = None
            for i in range(first, last):
                if v and v.start <= to[i] < v.end:
                    continue
                v = target.at(to[i])
                if v not in reached:
                    if v.language is None:
                        v.language = u.language
                    todo.append(v)
    return reached

def move_references(info, references, units, shared):
    at, to = references
    v = None
    for u in units:
        first, last = u.references if u.is_shared else u.shared_references
        for i in range(first, last):
            if not v or not v.start <= to[i] < v.end:
                v = shared.at(to[i])
            put32(info, at[i], to[i] + v.moved_by)

def read_names(line, p, header_end, visit):
    """The directories or the files in the header of a DWARF 5 line table. visit gets the parts of each: content, form and place."""
    n = line[p]
    p += 1
    formats = []
    for _ in range(n):
        content, p = uleb(line, p)
        form, p = uleb(line, p)
        formats.append((content, form))
    count, p = uleb(line, p)
    # an entry takes at least a byte for each form, and forms that take none are refused below
    if count and not formats or count * len(formats) > header_end - p:
        raise Refused("malformed line table")
    for _ in range(count):
        parts = []
        for content, form in formats:
            parts.append((content, form, p))
            if form == STRING:
                p = line.index(0, p, header_end) + 1
            elif form == UDATA:
                _, p = uleb(line, p)
            elif FIXED.get(form):
                p += FIXED[form]
            else:
                raise Refused("form 0x%x in a line table is not supported" % form)
        visit(parts)
    return p

def adjust_line_tables(line, sizes, base):
    """In DWARF 5 they name files by offsets into the string sections."""
    def adjust(parts):
        for _, form, p in parts:
            if form in (LINE_STRP, STRP):
                section = ".debug_str" if form == STRP else ".debug_line_str"
                if u32(line, p) >= sizes[section]:
                    raise Refused("offset 0x%x is outside the shared file's %s" % (u32(line, p), section))
                put32(line, p, u32(line, p) + base[section])
    o = 0
    while o < len(line):
        if u32(line, o) >= 0xfffffff0:
            raise Refused("64-bit DWARF is not supported")
        end, version = o + 4 + u32(line, o), u16(line, o + 4)
        if end > len(line):
            raise Refused("a line table is longer than its section")
        if not 2 <= version <= 5:
            raise Refused("line table version %d is not supported" % version)
        header_length = o + (8 if version == 5 else 6)
        header_end = header_length + 4 + u32(line, header_length)
        if header_end > end:
            raise Refused("malformed line table")
        if version == 5:
            p = o + 18 + line[o + 17] - 1
            for _ in range(2):
                p = read_names(line, p, header_end, adjust)
            if p > header_end:
                raise Refused("malformed line table")
        o = end

class LineTables:
    """The names in the headers of all line tables."""
    def __init__(self, line, own_size, strings):
        self.line, self.own_size, self.strings, self.tables, self.numbers, self.paths = line, own_size, strings, {}, {}, {}
        self.left = max(WHOLE_BASE, NAMES_PER_BYTE * len(line))

    def text(self, form, place, data=None):
        data = self.line if data is None else data
        if form != STRING:
            data, place = self.strings[STRP if form == GNU_STRP_ALT else form], u32(data, place)
        end = data.find(0, place, place + NAME_LIMIT)
        if end < 0:
            raise Refused("a file name is too long or has no end")
        return bytes(data[place:end])

    def table(self, o):
        """Where its header ends, and its files as (directory, name), by number."""
        if o not in self.tables:
            line = self.line
            version = u16(line, o + 4)
            header_length = o + (8 if version == 5 else 6)
            header_end = header_length + 4 + u32(line, header_length)
            self.spend(header_end - o)
            if not 2 <= version <= 5 or header_end > min(len(line), o + 4 + u32(line, o)):
                raise Refused("malformed line table")
            p = header_length + (9 if version >= 4 else 8)
            p += line[p]
            directories, files = [], []
            if version == 5:
                def visit(parts, found=directories):
                    names = [self.text(form, place) for content, form, place in parts if content == 1]
                    numbers = [uleb(line, place)[0] if form == UDATA else int.from_bytes(line[place:place + FIXED[form]], "little")
                        for content, form, place in parts if content == 2]
                    found.append((numbers[0] if numbers else 0, names[0]))
                p = read_names(line, p, header_end, visit)
                if o < self.own_size:
                    # the unit's own directory, which may be a relative one
                    directories[0] = 0, b""
                read_names(line, p, header_end, lambda parts: visit(parts, files))
            else:
                directories.append((0, b""))
                files.append((0, b""))
                for found in directories, files:
                    while line[p]:
                        name = self.text(STRING, p)
                        p += len(name) + 1
                        directory = 0
                        if found is files:
                            directory, p = uleb(line, p)
                            for _ in range(2):
                                _, p = uleb(line, p)
                        found.append((directory, name))
                    p += 1
            self.tables[o] = header_end, [(directories[number][1], name) for number, name in files]
        return self.tables[o]

    def path(self, o, comp_dir, number):
        key = o, comp_dir, number
        if key not in self.paths:
            directory, name = self.table(o)[1][number]
            path = os.path.join(comp_dir, directory, name)
            self.spend(len(path))
            # dwz takes this one for the same everywhere
            self.paths[key] = name if name == b"<built-in>" else os.path.normpath(path)
        return self.paths[key]

    def spend(self, size):
        self.left -= size
        if self.left < 0:
            raise Refused("the names of files take too long")

    def numbers_of(self, o, comp_dir):
        """By path."""
        if (o, comp_dir) not in self.numbers:
            numbers = self.numbers[o, comp_dir] = {}
            # in DWARF 5 the first file is usually there twice, and compilers use its second number
            for number in [*range(1, len(self.table(o)[1])), 0]:
                numbers.setdefault(self.path(o, comp_dir, number), number)
        return self.numbers[o, comp_dir]

class Codes:
    """Abbreviations for entries of partial units, with codes that no unit of the file has."""
    def __init__(self, first):
        self.first, self.codes, self.texts, self.steps = first, {}, [], {}

    def code(self, text):
        if text not in self.codes:
            self.codes[text] = self.first + len(self.texts)
            self.texts.append(to_uleb(self.codes[text]) + text)
        return self.codes[text]

    def steps_for(self, abbrevs, offset):
        """By code: the new one, and what to do with the attributes."""
        key = abbrevs.is_shared, offset
        if key not in self.steps:
            self.steps[key] = {code: self.convert(abbrevs.data, tag, tag_at, attributes, SHARED if abbrevs.is_shared else OWN)
                for code, tag, tag_at, attributes, _, _ in declarations(abbrevs.data, offset) if code}
        return self.steps[key]

    def convert(self, data, tag, tag_at, attributes, reference):
        """The new code, whether it defines a function, and what to do with the attributes: a step, the form, and the value if that is in the
        abbreviation."""
        _, p = uleb(data, tag_at)
        def takes_space(form, value):
            return value is None and FIXED.get(form) != 0
        if tag == IMPORTED_UNIT and not data[p]:
            return None, False, [(OMIT, form, value) for _, form, value, _ in attributes if takes_space(form, value)]
        text, steps = to_uleb(tag) + data[p:p + 1], []
        is_function = tag == SUBPROGRAM and all(attribute[0] != AT_DECLARATION for attribute in attributes)
        for at, form, value, form_at in attributes:
            step, new_form, constant = COPY, form, b""
            if at in (AT_DECL_FILE, AT_CALL_FILE) and (form in CONSTANT or form == IMPLICIT_CONST):
                step, new_form = FUNCTION_FILE if is_function and at == AT_DECL_FILE else FILE, DATA2
            elif form in REFS_IN_UNIT:
                step, new_form = REFERENCE, REF4
            elif form == REF_ADDR:
                step = reference
            elif form == GNU_REF_ALT:
                step, new_form = SHARED, REF_ADDR
            elif form == GNU_STRP_ALT:
                new_form = STRP
            elif form == IMPLICIT_CONST:
                _, p = uleb(data, form_at)
                constant = data[p:after(data, p, 0xd, 0, 0)]
            elif form in ELSEWHERE and form != SEC_OFFSET:
                raise Refused("form 0x%x in a partial unit is not supported" % form)
            text += to_uleb(at) + to_uleb(new_form) + constant
            if step != COPY or takes_space(form, value):
                steps.append((step, form, value))
        return self.code(bytes(text + b"\0\0")), is_function, steps

class Content:
    """What a partial unit has below its first entry, in a form that fits into any unit. old, new: where its entries were and are.
    Pairs of places in the data and what belongs there: inner (another place in it), own and shared (entries of the two files), files.
    functions: where those that it defines were, and the numbers of their files."""
    def __init__(self, u, file, p, codes, spend):
        info, end, data = file.info, u.end - 1, bytearray()
        self.data, self.codes, self.old, self.new, self.functions = data, set(), array.array("I"), array.array("I"), ([], [])
        self.inner, self.own, self.shared, self.files = [(array.array("I"), array.array("I")) for _ in range(4)]
        if p < u.end and info[end]:
            raise Refused("the unit at 0x%x does not end with its first entry" % u.start)
        steps_for = codes.steps_for(file.abbrevs, u.abbrev)
        while p < end:
            self.old.append(p)
            self.new.append(len(data))
            code, p = uleb(info, p)
            if not code:
                data.append(0)
                continue
            code, is_function, steps = steps_for[code]
            if is_function:
                self.functions[0].append(self.old[-1])
                self.functions[1].append(None)
            if code:
                data += to_uleb(code)
                self.codes.add(code)
            for step, form, constant in steps:
                value, q = info[p:p], p
                if constant is None:
                    q = after(info, p, form, u.version, u.end)
                    value = info[p:q]
                p = q
                if step == COPY:
                    if form in (EXPRLOC, BLOCK):
                        n, first = uleb(value, 0)
                        if n > 4 and value[first] in OPS_WITH_REFS:
                            self.own[0].append(len(data) + first + 1)
                            self.own[1].append(u32(value, first + 1))
                    data += value
                    continue
                if step == OMIT:
                    continue
                number = constant if constant is not None else uleb(value, 0)[0] if form in LEB else int.from_bytes(value, "little")
                if step == FUNCTION_FILE:
                    self.functions[1][-1] = number
                    step = FILE
                pairs, number, size = {REFERENCE: (self.inner, u.start + number, 4), FILE: (self.files, number, 2),
                    OWN: (self.own, number, len(value)), SHARED: (self.shared, number, len(value))}[step]
                pairs[0].append(len(data))
                pairs[1].append(number)
                data += bytes(size)
            spend(len(data) - self.new[-1])
        for i, target in enumerate(self.inner[1]):
            self.inner[1][i] = self.place(target)

    def place(self, target):
        i = bisect.bisect_left(self.old, target)
        if i == len(self.old) or self.old[i] != target:
            raise Refused("a reference to 0x%x, where no entry begins" % target)
        return self.new[i]

class WholeUnit:
    """A unit of the output: all of root, a compilation unit of the file, or if has_own is not set only a first entry like its own. After
    that comes what is in some partial units. parts: these, and where in the unit the content of each begins. files: the unit whose
    line table it has."""
    __slots__ = "root", "has_own", "parts", "files", "head", "start", "size", "abbrev"

    def __init__(self, root, has_own, parts, files=None):
        self.root, self.has_own, self.parts, self.files = root, has_own, parts, files or root

class Whole:
    """The units of a file, each with the content of all partial units that it imports.

    A unit may also refer to an entry that dwz moved out of another unit (-flto does that). At least two had that entry, and nothing says
    which was meant. So it gets a unit of its own, which has no name, with all that it refers to: whatever is in there was in each. The
    exceptions are in origins()."""
    def __init__(self, own, shared, line_tables):
        self.own, self.shared, self.line_tables, self.new_lines = own, shared, line_tables, bytearray()
        self.codes = Codes(1 + max((code for t in own.abbrevs.tables.values() for code in t.entries), default=0))
        self.left = min(SECTION_LIMIT, max(WHOLE_BASE, WHOLE_PER_BYTE * (len(own.info) + len(shared.info))))
        for u in own.units + shared.units:
            self.find_links(u)
        self.is_linked = any(u.refers_to_others for u in own.units)
        self.units = [WholeUnit(u, True, self.parts_of(u)) for u in own.units if not u.is_partial]
        self.holders, self.apart, self.units_of_functions = {}, {}, {}
        for unit in self.units:
            for u in unit.parts:
                self.holders.setdefault(u, {})[unit] = None
        # home() adds more
        for unit in self.units:
            for u in [unit.root] * unit.has_own + [*unit.parts]:
                for used in u.uses:
                    self.home(unit, used)
        # those of their own first, as the generators can take the last one of several equal types
        self.units.sort(key=lambda unit: unit.has_own)
        start = 0
        for unit in self.units:
            self.lay_out(unit)
            unit.start = start
            start += unit.size
            if unit.has_own:
                unit.root.moved_by = unit.start - unit.root.start
        own.abbrevs.without_alt_forms()
        self.abbrevs, self.abbrevs_at = bytearray(), {}
        for unit in self.units:
            unit.abbrev = self.abbrevs_for(unit)

    def file(self, u):
        return self.shared if u.is_shared else self.own

    def spend(self, size):
        self.left -= size
        if self.left < 0:
            raise Refused("the units get too large")

    def find_links(self, u):
        """The partial units that it imports, and those that it refers to. Units of the shared file all count as such."""
        u.imports, u.uses, u.refers_to_others, u.content, u.lines = {}, {}, False, None, None
        file = self.file(u)
        for (_, to), (first, last), target in (file.references, u.references, file), \
                (file.shared_references, u.shared_references, self.shared):
            v = None
            for i in range(first, last):
                if not v or not v.start <= to[i] < v.end:
                    v = target.at(to[i])
                if v.is_partial or v.is_shared:
                    (u.imports if to[i] == v.root else u.uses)[v] = None
                elif v is not u:
                    u.refers_to_others = True

    def text(self, u, name):
        """An attribute of its first entry."""
        form, value = self.first_entry(u)[0].get(name, (None, None))
        return self.line_tables.text(form, 0, value) if form in TEXT_FORMS else b""

    def parts_of(self, u):
        """The partial units with entries that this one had. dwz -m leaves out some imports of shared units, but it also makes a unit import
        what this only refers to in another one. gcc's units refer to no others, except for the link step's; clang's do with -flto."""
        is_closed = self.text(u, AT_PRODUCER).startswith(GNU) and self.text(u, AT_NAME) != LINK_STEP and not u.refers_to_others
        imports_count = is_closed or not self.is_linked and self.text(u, AT_NAME) != LINK_STEP
        def links(v):
            return [w for w in v.imports if imports_count or not w.is_shared] + [w for w in v.uses if is_closed and w.is_shared or v.is_shared]
        return self.reachable(u, links)

    def reachable(self, u, links):
        found, todo = {}, [u]
        while todo:
            for v in links(todo.pop()):
                self.spend(1)
                if v not in found:
                    self.spend(v.end - v.start)
                    found[v] = 0
                    todo.append(v)
        return found

    def home(self, unit, u, to=None):
        """The unit in which a reference of this one to a partial unit, or to an entry there, ends."""
        if u in unit.parts:
            return unit
        if u.is_shared:
            starts, units = self.origins(u)
            if to is None:
                origin = None not in units and next(iter(units), None)
            else:
                # an entry behind a function is as good as part of it: that unit has all of these
                origin = units and units[max(0, bisect.bisect_right(starts, to) - 1)]
            if origin:
                return origin
        if u not in self.apart:
            holders = {} if u.is_shared else self.holders.get(u, {})
            def everywhere(v):
                for w in [*v.imports, *v.uses]:
                    self.spend(1 + len(holders))
                    if w.is_shared or holders.keys() <= self.holders.get(w, {}).keys():
                        yield w
            root = next(iter(holders), unit).root
            self.apart[u] = WholeUnit(root, False, {**self.reachable(u, everywhere), u: 0}, u if u.is_shared else root)
            self.units.append(self.apart[u])
        return self.apart[u]

    def origins(self, u):
        """Where the functions of a shared unit begin, and the unit that each is from: if only one of the file has the function's file in its
        line table, which names the files of all entries that the unit had. Otherwise None."""
        if u not in self.units_of_functions:
            if not u.content:
                self.read_content(u)
            units, (table, _) = {None: None}, self.lines_of(u)
            for number in u.content.functions[1]:
                if number not in units:
                    self.spend(8 * len(self.units_with_file))
                    named = {unit for directory, files in self.units_with_file.items()
                        for unit in files.get(self.line_tables.path(table, directory, number), ())}
                    units[number] = named.pop() if len(named) == 1 and u in next(iter(named)).parts else None
            self.units_of_functions[u] = u.content.functions[0], [units[number] for number in u.content.functions[1]]
        return self.units_of_functions[u]

    @functools.cached_property
    def units_with_file(self):
        """Directory -> path -> the units with this directory that have the file in their line table, or if the directory is empty all that
        have it. There are at most two, as that is enough to know that the unit isn't known."""
        tables, found = {}, {b"": {}}
        for unit in self.units:
            if unit.has_own and self.text(unit.root, AT_NAME) != LINK_STEP and AT_STMT_LIST in self.first_entry(unit.root)[0]:
                tables.setdefault(self.lines_of(unit.root), []).append(unit)
        for (table, directory), units in tables.items():
            for path in self.line_tables.numbers_of(table, directory):
                for key in {directory, b""}:
                    known = found.setdefault(key, {}).setdefault(path, [])
                    known += units[:2 - len(known)]
        return found

    def first_entry(self, u):
        """Its attributes, as name: (form, value), and where it ends."""
        info, found = self.file(u).info, {}
        code, p = uleb(info, u.root)
        attributes = self.file(u).abbrevs.table(u.abbrev).units[code]
        self.spend(8 * len(attributes))
        for at, form, _, _ in attributes:
            q = after(info, p, form, u.version, u.end)
            found[at] = form, info[p:q]
            p = q
        return found, p

    def lines_of(self, u):
        """Where its line table is, and the directory that this is relative to."""
        if not u.lines:
            attributes, _ = self.first_entry(u)
            form, directory = attributes.get(AT_COMP_DIR, (STRING, b"\0"))
            if AT_STMT_LIST not in attributes or form not in TEXT_FORMS:
                raise Refused("the unit at 0x%x has no line table or an unknown directory" % u.start)
            u.lines = u32(attributes[AT_STMT_LIST][1], 0), self.line_tables.text(form, 0, directory)
        return u.lines

    def lay_out(self, unit):
        u = unit.root
        if unit.has_own:
            if unit.parts and self.own.info[u.end - 1]:
                raise Refused("the unit at 0x%x does not end with its first entry" % u.start)
            unit.head, unit.size = None, u.end - u.start
        else:
            unit.head = self.new_head(unit)
            unit.size = len(unit.head) + 1
        for v in unit.parts:
            if (v.version == 2) != (u.version == 2):
                raise Refused("a partial unit of DWARF version 2 in another version is not supported")
            if not v.content:
                self.read_content(v)
            unit.parts[v] = unit.size - 1
            unit.size += len(v.content.data)
        self.spend(unit.size)

    def read_content(self, u):
        u.content = Content(u, self.file(u), self.first_entry(u)[1], self.codes, self.spend)

    def new_head(self, unit):
        """A header and a first entry, without a name. Each such unit has a copy of the line table's header, as no two may have the same."""
        u = unit.root
        attributes, _ = self.first_entry(u)
        table, _ = self.lines_of(unit.files)
        end, _ = self.line_tables.table(table)
        self.spend(end - table)
        lines = struct.pack("<I", self.line_tables.own_size + len(self.new_lines))
        self.new_lines += struct.pack("<I", end - table - 4) + self.line_tables.line[table + 4:end]
        head = struct.pack("<IHBBI", 0, 5, UT_COMPILE, 8, 0) if u.version == 5 else struct.pack("<IHIB", 0, u.version, 0, 8)
        first = [(AT_LANGUAGE, DATA2, struct.pack("<H", LANG_C99 if u.language is None else u.language)),
            (AT_STMT_LIST, SEC_OFFSET if u.version >= 4 else DATA4, lines)]
        if AT_COMP_DIR in attributes:
            form, directory = attributes[AT_COMP_DIR]
            first.append((AT_COMP_DIR, STRP if form == GNU_STRP_ALT else form, directory))
        text = bytes((COMPILE_UNIT, 1)) + b"".join(to_uleb(at) + to_uleb(form) for at, form, _ in first) + b"\0\0"
        return head + to_uleb(self.codes.code(text)) + b"".join(value for _, _, value in first)

    def abbrevs_for(self, unit):
        codes = set().union(*(v.content.codes for v in unit.parts))
        if not unit.has_own:
            codes.add(uleb(unit.head, unit.root.root - unit.root.start)[0])
        key = unit.has_own and unit.root.abbrev, frozenset(codes)
        if key not in self.abbrevs_at:
            self.abbrevs_at[key] = len(self.abbrevs)
            if unit.has_own:
                table = self.own.abbrevs
                self.abbrevs += table.data[unit.root.abbrev:table.table(unit.root.abbrev).end - 1]
            for code in sorted(codes):
                self.abbrevs += self.codes.texts[code - self.codes.first]
            self.abbrevs.append(0)
            self.spend(len(self.abbrevs) - self.abbrevs_at[key])
        return self.abbrevs_at[key]

    def data(self):
        """The bytes of each unit."""
        for unit in self.units:
            u = unit.root
            data = self.own.info[u.start:u.end] if unit.has_own else bytearray(unit.head + b"\0")
            put32(data, 0, unit.size - 4)
            put32(data, u.abbrev_at - u.start, unit.abbrev)
            if unit.has_own:
                for (at, to), (first, last), file in (self.own.references, u.references, self.own), \
                        (self.own.shared_references, u.shared_references, self.shared):
                    self.set_references(data, -u.start, at[first:last], to[first:last], unit, file)
            end = data.pop()
            for v, start in unit.parts.items():
                c = v.content
                data += c.data
                for at, to in zip(*c.inner):
                    put32(data, start + at, start + to)
                self.set_references(data, start, *c.own, unit, self.file(v))
                self.set_references(data, start, *c.shared, unit, self.shared)
                numbers = {number: self.file_number(number, v, unit.files) for number in set(c.files[1])}
                for at, number in zip(*c.files):
                    struct.pack_into("<H", data, start + at, numbers[number])
            data.append(end)
            yield data

    def set_references(self, data, start, places, targets, unit, file):
        """The places, from start, get the new offsets of entries in this file."""
        v = None
        for at, to in zip(places, targets):
            if not v or not v.start <= to < v.end:
                v = file.at(to)
            if not v.is_partial and not v.is_shared:
                to += v.moved_by
            elif to == v.root:
                # a unit that imports itself says nothing
                to = unit.start + unit.root.root - unit.root.start
            else:
                home = self.home(unit, v, to)
                to = home.start + home.parts[v] + v.content.place(to)
            put32(data, start + at, to)

    def find_file(self, number, part, u):
        """The number in the line table of u of a file in that of a partial unit, or None."""
        (table, directory), (new_table, new_directory) = self.lines_of(part), self.lines_of(u)
        if table == new_table:
            return number
        # in the shared file, directories are relative to that of a unit or begin with it, even if it is a relative one itself
        for base in [new_directory, b""] if part.is_shared else [directory or new_directory]:
            self.spend(1)
            found = self.line_tables.numbers_of(new_table, new_directory).get(self.line_tables.path(table, base, number))
            if found is not None:
                return found
        return None

    def file_number(self, number, part, u):
        found = self.find_file(number, part, u)
        if found is None:
            raise Refused("the unit at 0x%x does not have a file that its entries are in" % u.start)
        return found

def read_link(elf):
    link = elf.section(".gnu_debugaltlink")
    build_id = bytes(link[link.find(0) + 1:])
    if link.find(0) < 0 or len(build_id) != 20 or not any(build_id):
        raise Refused("bad .gnu_debugaltlink")
    return build_id

def merge(path, shared_path, output, whole):
    main = Elf(path, "the file")
    has_link = main.find(".gnu_debugaltlink")
    if not has_link and not main.find(".debug_sup") and not has_partial_units(main):
        return NOTHING_TO_DO
    if not main.is_supported:
        raise Refused("only 64-bit little-endian files are supported")
    if main.find(".debug_sup"):
        raise Refused("a supplementary file (DWARF 5) is not supported")
    elfs, other = [main], {name: bytearray() for name in MERGED}
    if has_link:
        build_id = read_link(main)
        if not shared_path:
            print(build_id.hex())
            return SHARED_NEEDED
        shared = Elf(shared_path, "the shared file")
        if not shared.is_supported:
            raise Refused("only 64-bit little-endian files are supported")
        if shared.section(".note.gnu.build-id") != b"\4\0\0\0\x14\0\0\0\3\0\0\0GNU\0" + build_id:
            raise Refused("the shared file has another build ID")
        elfs.append(shared)
        other = {name: shared.section(name) for name in MERGED}
    if any(e.section(".debug_types") for e in elfs):
        raise Refused("type units (.debug_types) are not supported")
    if any(e.find(name.replace(".debug", ".zdebug")) for e in elfs for name in MERGED):
        raise Refused("the old kind of compression (.zdebug) is not supported")
    own = {name: main.section(name) for name in MERGED}
    for e, sections in zip(elfs, (own, other)):
        for name in ".debug_str", ".debug_line_str":
            if sections[name] and sections[name][-1]:
                raise Refused("%s: %s does not end with a string" % (e.what, name))

    base, sizes = ({name: len(sections[name]) for name in MERGED} for sections in (own, other))
    units = Units(own[".debug_info"], own[".debug_abbrev"], False, sizes, base, whole)
    shared_units = Units(other[".debug_info"], other[".debug_abbrev"], True, sizes, base)
    adjust_line_tables(other[".debug_line"], sizes, base)
    if whole:
        strings = {STRP: own[".debug_str"] + other[".debug_str"], LINE_STRP: own[".debug_line_str"] + other[".debug_line_str"]}
        w = Whole(units, shared_units, LineTables(own[".debug_line"] + other[".debug_line"], base[".debug_line"], strings))
        main.write(output, {".debug_info": w.data(), ".debug_abbrev": [w.abbrevs], ".debug_str": [strings[STRP]],
            ".debug_line": [own[".debug_line"], w.new_lines], ".debug_line_str": [strings[LINE_STRP]]}, (".gnu_debugaltlink",) + INDEXES)
        return 0

    reached = reachable(units, shared_units)
    used = [u for u in shared_units.units if u in reached]
    end = len(units.info)
    for u in used:
        u.moved_by = end - u.start
        end += u.end - u.start
    move_references(units.info, units.shared_references, units.units, shared_units)
    move_references(shared_units.info, shared_units.references, used, shared_units)

    units.abbrevs.without_alt_forms()
    for file, some in (units, units.units), (shared_units, used):
        for u in some:
            if u.is_partial:
                u.abbrev = file.abbrevs.for_compile_units(u.abbrev, LANG_C99 if u.language is None else u.language)
                if u.version == 5:
                    file.info[u.start + 6] = UT_COMPILE
                put32(file.info, u.abbrev_at, u.abbrev)
    for u in used:
        put32(shared_units.info, u.abbrev_at, u.abbrev + len(own[".debug_abbrev"]))
    contents = {name: [own[name], other[name]] for name in MERGED}
    contents[".debug_info"][1:] = [memoryview(shared_units.info)[u.start:u.end] for u in used]
    main.write(output, contents, [".gnu_debugaltlink"])
    return 0

def limit_memory(paths):
    size = 0
    for path in paths:
        with contextlib.suppress(OSError, ValueError):
            size += os.stat(path).st_size
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    limits = [MEMORY_LIMIT, MEMORY_BASE + MEMORY_PER_BYTE * size] + [l for l in (soft, hard) if l != resource.RLIM_INFINITY]
    resource.setrlimit(resource.RLIMIT_AS, (min(limits), hard))

def main():
    whole = sys.argv[1:2] == ["--whole"]
    files = sys.argv[1 + whole:]
    if len(files) not in (2, 3):
        sys.exit(__doc__.splitlines()[0])
    try:
        limit_memory(files[:-1])
        return merge(files[0], files[1] if len(files) == 3 else None, files[-1], whole)
    except Refused as e:
        reason = str(e)
    except MemoryError:
        reason = "it takes too much memory"
    except OSError as e:
        reason = e.strerror
    except MALFORMED:
        reason = "malformed debug info"
    except Exception as e:
        reason = "unexpected " + type(e).__name__
    print("undwz.py: " + reason, file=sys.stderr)
    return REFUSED

if __name__ == "__main__":
    sys.exit(main())
