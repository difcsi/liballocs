"""What the metadata calls the types that dumpallocs names.

In dumpallocs' names there are tags of the declarations, tags that the function defines itself, and tags that CIL makes up. Each has to
lead back to one type of the debug info. If one doesn't, or if the metadata tools could take another type for it, there is no name."""

import os, pickle, re
from typing import NamedTuple
from debuginfo import TAGGED, WIDE_CHARACTERS
from tokens import TAG_KEYWORDS, TYPEOF_OR_ATTRIBUTE, after_unit, closing, is_name

TEXT_ENUM = "__text_"       # see Declarations
WIDE_TYPES = dict(zip(WIDE_CHARACTERS, ("int$32", "unsigned_char$8", "uint$16", "uint$32")))
PREFIX, GENERIC_POINTER = "__uniqtype__", "__uniqtype____EXISTS1___PTR__1"

# what is around the names in the name of a pointer, array or function type
AROUND_NAMES = re.compile(r"(__ARR\d+_|__PTR_|__FUN_FROM_|__ARG\d+_|__VA_(?=__FUN_TO_)|__FUN_TO_)")
MADE_UP = re.compile(r"structure_type \S+ (\{ .* \};)")
NAME_IN_MADE_UP = re.compile(r"(member : |\[type = )([\w$]+)")
# without the arrays that have a bound: there dumpallocs writes the number of elements as the last index
POINTER_OR_ARRAY = re.compile(r"\((?:pointer_type \[type = @\w+\];|array_type \[type = @\w+\] \{ \})\)")
NO_TYPE = "(unspecified_type)"
MEMBERS = re.compile(r"\{ (?:member : @\w+; )+\};")
# the metadata tools stop at a line of 4095 characters, paths included, and lose all calls after it
NAME_LIMIT = 2000
UNITS_LIMIT = 1000          # units read for one name

TAG_IN_DECLARATIONS = re.compile(r"(?:__anon|\w+__local)_([0-9a-f]+)", re.A)
TAG_OF_CIL = re.compile(r"__anon(struct|union|enum)_(?:(\w+)_)?\d+", re.A)
# DW_ATE_boolean to DW_ATE_unsigned_char
ENCODINGS = {2: "boolean", 3: "complex_float", 4: "float", 5: "int", 6: "signed_char", 7: "uint", 8: "unsigned_char"}


class Definition(NamedTuple):
    """A struct, union or enum that the function defines. tag: None if it has none. declared: the first name that is declared with it, or
    None. names: those in its braces, without those in inner braces. start, end: the tokens where it can be used."""
    keyword: str
    tag: str
    declared: str
    names: frozenset
    first_line: int
    last_line: int
    start: int
    end: int

    def may_be(self, entry):
        """Whether it can be this entry."""
        members = {child.name for child in entry.children if child.name}
        return (self.tag, self.keyword) == (entry.name, TAGGED[entry.tag]) and members <= self.names \
            and self.first_line <= (entry.number("decl_line") or 0) <= self.last_line


def definitions_in(body):
    """The Definitions in some CodeLines."""
    # blocks: for each { that is open, that of the block it is in. The braces of a struct are none.
    tokens, blocks, found = body.tokens, [], []
    for i, token in enumerate(tokens):
        if token == "{":
            is_block = not any(definition.start == i for definition in found)
            blocks.append(i if is_block or not blocks else blocks[-1])
        elif token == "}" and blocks:
            blocks.pop()
        start = i + 1
        if token not in TAG_KEYWORDS:
            continue
        while tokens[start:start + 1] and tokens[start] in TYPEOF_OR_ATTRIBUTE:
            start = closing(tokens, start + 1)
        tag = tokens[start] if start < len(tokens) and is_name(tokens[start]) else None
        start += tag is not None
        if tokens[start:start + 1] == ["{"]:
            end = closing(tokens, start)
            found.append(Definition(token, tag, name_after(tokens, end), names_between(tokens, start + 1, end - 1), body.lines[i],
                body.lines[start], start, closing(tokens, blocks[-1]) if blocks else len(tokens)))
    return found


def name_after(tokens, i):
    """The first name that is declared with a type that ends before i."""
    while i < len(tokens) and tokens[i] not in (";", ",", ")", "=", "}"):
        if is_name(tokens[i]):
            return tokens[i]
        i = closing(tokens, i + 1) if tokens[i] in TYPEOF_OR_ATTRIBUTE else i + 1
    return None


def names_between(tokens, start, end):
    names = set()
    while start < end:
        if is_name(tokens[start]):
            names.add(tokens[start])
        start = after_unit(tokens, start) if tokens[start] == "{" else start + 1
    return frozenset(names)


def without_text_enums(type_):
    """The declarations have enums of their own for the wide characters."""
    for name, real_type in WIDE_TYPES.items():
        type_ = type_.replace(TEXT_ENUM + name, real_type if type_.startswith("structure_type") else real_type.replace("$", "$$"))
    return type_


def mangled(text):
    """As an identifier, in the way of cilallocs' identFromString."""
    data = text.encode("utf-8", errors="surrogateescape").replace(b"$", b"$$")
    return re.sub(rb"[^a-zA-Z0-9_$]", lambda m: b"$%02x" % m[0][0], data).decode()


class UnitsBefore:
    """What the names of types stand for in the units before one. folder: where processes share what they have read, as it takes long and
    needs much memory."""

    def __init__(self, info, unit, folder):
        self.info, self.unit, self.folder = info, unit, folder

    def layouts(self, name, file):
        """The layouts of the types with this name in the first unit that has the file and such a type. Nothing if it isn't before this
        one, None if it isn't known."""
        roots = [root for root in self.info.roots_with(file) if root.offset < self.unit.root.offset]
        for i, root in enumerate(roots):
            types = self.types_in(root) if i < UNITS_LIMIT else None
            if types is None:
                return None
            if name in types:
                return types[name]
        return ()

    def types_in(self, root):
        """name -> the layouts of its types in a unit, or None if it can't be read"""
        path = "%s/types-%x" % (self.folder, root.offset)
        if not os.path.exists(path):
            unit = self.info.unit_from(root)
            types = unit and {name: [unit.layout(entry) for entry in entries] for name, entries in unit.types_by_name.items()}
            with open("%s-%d" % (path, os.getpid()), "wb") as file:
                pickle.dump(types, file)
            os.replace(file.name, path)
        with open(path, "rb") as file:
            return pickle.load(file)


class TypeNames:
    """For a call in a function. file, line: where it is. body: the CodeLines of the function's body, macros expanded. call: the index of the
    call in its tokens."""

    def __init__(self, units_before, unit, function, file, line, body, call):
        self.units_before, self.unit, self.file, self.line, self.call = units_before, unit, file, line, call
        self.local_types = [entry for other in unit.root.children if other.tag == "subprogram" and function.name in unit.names_of(other)
            for entry in other.in_scope() if entry.tag in TAGGED]
        self.definitions = definitions_in(body)

    def translate(self, type_):
        """(the type's name, what it means whatever its unit), or None"""
        if type_ == GENERIC_POINTER:
            return type_, type_
        made_up = MADE_UP.fullmatch(type_)
        translated = self.translate_made_up(made_up[1]) if made_up else self.translate_name(type_[len(PREFIX):])
        return translated if translated and len(translated[0]) <= NAME_LIMIT else None

    def translate_name(self, name):
        parts, layouts = AROUND_NAMES.split(name), []
        for i in range(0, len(parts), 2):
            if parts[i] and parts[i] != "void" and "$$" not in parts[i]:
                entry = self.entry(parts[i])
                parts[i] = entry and self.unit.metadata_name(entry)
                if not parts[i] or not self.is_first(entry, parts[i]):
                    return None
                layouts.append(self.unit.layout(entry))
        name = PREFIX + "".join(parts)
        return name, (name, *layouts)

    def is_first(self, entry, name):
        """Whether the metadata tools find this type by its name: they look in all units that have the file, from the first on."""
        if name.startswith("0x"):
            return True
        others = self.units_before.layouts(name, self.file)
        return others is not None and all(other == self.unit.layout(entry) for other in others)

    def translate_made_up(self, members):
        """The metadata tools would take anything in the binary that has a member type's name, so it is given by its offset."""
        entries = [self.base_type(name) if "$" in name else self.entry(name) for _, name in NAME_IN_MADE_UP.findall(members)]
        if not all(entries):
            return None
        offsets = iter(entries)
        members = NAME_IN_MADE_UP.sub(lambda m: "%s@0x%x" % (m[1], next(offsets).offset), members)
        inner, simpler = None, members.replace("[type = %s]" % NO_TYPE, "[type = @0]")
        while inner != simpler:
            inner, simpler = simpler, POINTER_OR_ARRAY.sub("@0", simpler)
        if not MEMBERS.fullmatch(simpler):
            return None
        name = "dumpallocs_synthetic_" + mangled("%s\t%d\t%d" % (self.file, self.line, self.line))
        meaning = re.sub(r"@\w+", "@", members), *map(self.unit.layout, entries)
        return "structure_type %s %s" % (name, members), meaning

    def base_type(self, name):
        return next((entry for entry in self.unit.root.children if entry.tag == "base_type" and entry.number("byte_size")
            and "%s$%d" % (ENCODINGS.get(entry.number("encoding")), 8 * entry.number("byte_size")) == name), None)

    def entry(self, tag):
        """The struct, union or enum that has this tag for CIL, or None if it isn't certain."""
        renamed = re.fullmatch(r"(\w+)___\d+", tag, re.A)
        if renamed and any(definition.tag == renamed[1] for definition in self.definitions):
            return None
        in_declarations = TAG_IN_DECLARATIONS.fullmatch(tag)
        entry = in_declarations and self.unit.entries.get(int(in_declarations[1], 16))
        if entry and entry.tag in TAGGED and self.unit.tag_name(entry) == tag:
            return entry
        definitions = [definition for definition in self.definitions if definition.start < self.call < definition.end]
        named = [definition for definition in definitions if definition.tag == tag]
        entries = [entry for entry in self.unit.root.children if entry.tag in TAGGED and entry.name == tag]
        made_up = TAG_OF_CIL.fullmatch(tag)
        if made_up and not named and not entries:
            named = [definition for definition in definitions
                if (definition.keyword, definition.tag, definition.declared) == (made_up[1], None, made_up[2])]
        if named:
            entries = [entry for entry in self.local_types if named[0].may_be(entry)]
            named += [other for other in self.definitions if other is not named[0] and any(other.may_be(entry) for entry in entries)]
        return entries[0] if len(entries) == 1 and len(named) <= 1 else None
