"""Binaries built with gcc -flto. Their code is in units that the link step wrote, called <artificial>, with its lines and calls. For the
name, types and variables of a function, its entry there refers to the unit that it was compiled in."""

import bisect, functools, os
from collections import Counter
from merged import SITES, Merged

NAME = "<artificial>"
FUNCTIONS = {"subprogram", "inlined_subroutine"}
REFERENCES_LIMIT = 10       # from one entry of a function to the next
NO_PREFIXES = "", ""
HEADER_LINES = 10           # from a function's name to its {


class LinkStep:
    """roots: the first entries of all units. tables: offset -> LineTable. read_unit: gives the entries of the unit at an offset.
    read_functions: gives those of the functions that all units declare or define. parts_of: gives [(start, end)] of the code of an entry.

    code: line table -> the functions here, each with all that is inlined in it. trees: offset of a unit -> those of them that have code from it.
    lines: file -> the lines that code here is from."""

    def __init__(self, roots, tables, read_unit, read_functions, parts_of):
        self.roots, self.offsets, self.tables, self.parts_of = roots, [root.offset for root in roots], tables, parts_of
        self.units, self.prefixes = {root.number("stmt_list"): root for root in roots if root.name == NAME}, NO_PREFIXES
        self.functions = {entry.offset: entry for entry in read_functions()} if self.units else {}
        self.merge_twins()
        for entry in self.functions.values():
            if self.root_of(entry.offset).name == NAME and "linkage_name" in entry.attributes:
                # without .part.0 and the like, which gcc's changed copies have
                entry.attributes["linkage_name"] = entry.attributes["linkage_name"].split(".")[0]
        self.code, self.trees, self.lines = {table: [] for table in self.units}, {}, {}
        for table, root in self.units.items():
            for function in read_unit(root.offset)[0].children:
                if function.tag == "subprogram" and parts_of(function):
                    self.code[table].append(function)
                    self.add(function)
        self.prefixes = self.find_prefixes()
        self.paths.cache_clear()
        for table in self.units:
            for number, line in {row[1:3] for _, _, rows in tables[table].sequences for row in rows}:
                self.lines.setdefault(self.paths(table).get(number), set()).add(line)
        self.sources = Counter(self.path(root.name or "", root) for root in roots)

    def merge_twins(self):
        """dwz -m can leave a unit two entries of a function, its own and one that several binaries share. The first one stands for both."""
        first = {}
        for offset, entry in self.functions.items():
            root = self.root_of(offset)
            if entry.name and root.name != NAME:
                key = root.offset, entry.name, "declaration" in entry.attributes, self.place(entry)
                self.functions[offset] = first.setdefault(key, entry)

    def place(self, entry):
        """(path, line) of a function"""
        table = self.table_of(entry)
        return self.paths(table).get(entry.number("decl_file")) if table in self.tables else None, entry.number("decl_line")

    def add(self, function):
        todo, units = [function], set()
        while todo:
            entry = todo.pop()
            entry.children = [child for child in entry.children if child.tag in FUNCTIONS | SITES.keys() | {"lexical_block"}]
            todo += entry.children
            if entry.tag in FUNCTIONS:
                units.add(self.unit_of(entry))
        for offset in units - {None}:
            self.trees.setdefault(offset, []).append(function)

    def path(self, name, root):
        path, (here, there) = os.path.normpath(os.path.join(root.attributes.get("comp_dir", ""), name)), self.prefixes
        return os.path.join(there, path[len(here) + 1:]) if root.name == NAME and here and path.startswith(here + "/") else path

    def find_prefixes(self):
        """How the paths of the link step begin, and how the same begin in the other units, where only those were compiled with -ffile-prefix-map.
        The functions show it whose code begins where they are defined. If they don't agree, there is nothing to be changed."""
        found = set()
        for table, functions in self.code.items():
            # the first at an address: the others can be of what is inlined there
            row_at = {row[0]: row for _, _, rows in self.tables[table].sequences for row in reversed(rows)}
            for function in functions:
                origin, row = self.origin(function), row_at.get(self.parts_of(function)[0][0])
                if origin and row and 0 <= row[2] - (origin.number("decl_line") or 0) < HEADER_LINES:
                    here = self.paths(table).get(row[1], "").split("/")
                    there = self.paths(self.table_of(origin)).get(origin.number("decl_file"), "").split("/")
                    if here != there and here[-1] == there[-1]:
                        while here and there and here[-1] == there[-1]:
                            here.pop(), there.pop()
                        found.add(("/".join(here), "/".join(there)))
        return found.pop() if len(found) == 1 else NO_PREFIXES

    @functools.lru_cache(maxsize=None)
    def paths(self, table):
        """number -> path of the files in a line table"""
        root = next(root for root in self.roots if root.number("stmt_list") == table)
        return {number: self.path(name, root) for number, name in self.tables[table].files.items()}

    def root_of(self, offset):
        return self.roots[bisect.bisect(self.offsets, offset) - 1]

    def table_of(self, entry):
        """The line table of the unit that an entry is in."""
        return self.root_of(entry.offset).number("stmt_list")

    def origin(self, entry):
        """The entry of a function in the unit that it was compiled in, or None."""
        for _ in range(REFERENCES_LIMIT):
            if not entry or self.root_of(entry.offset).name != NAME:
                return entry and self.functions.get(entry.offset, entry)
            entry = self.functions.get(entry.attributes.get("abstract_origin"))
        return None

    def unit_of(self, entry):
        """The offset of that unit."""
        origin = self.origin(entry)
        return origin and self.root_of(origin.offset).offset

    @functools.lru_cache(maxsize=None)
    def merged(self, info, tree):
        """The functions here that gcc may have merged others into."""
        defined = {}
        for entry in self.functions.values():
            root = self.root_of(entry.offset)
            if entry.name and "declaration" not in entry.attributes and root.name != NAME and not self.parts_of(root):
                defined.setdefault(entry.name, {})[root.offset] = entry
        # what undwz.py has put into units without a name is there once more in those that it can be from, if dwz has left it there
        for its in defined.values():
            places = {self.place(entry) for offset, entry in its.items() if self.root_of(offset).name}
            for offset in [offset for offset, entry in its.items() if not self.root_of(offset).name and self.place(entry) in places]:
                del its[offset]
        path_of = lambda at, number: tree.find(self.paths(info.sequence_at(at)[0] if isinstance(at, int) else self.table_of(at)).get(number, ""), "/")
        return Merged(info, tree, [function for functions in self.code.values() for function in functions], defined, self.origin, self.unit_of, path_of)

    @functools.lru_cache(maxsize=None)
    def frames(self, table, address):
        """The function at an address and those it is inlined in, innermost first, as (its entry in the unit it was compiled in, the entry here).
        Nothing if that isn't known."""
        found, inside = [], self.code[table]
        while True:
            here = [entry for entry in inside if entry.tag in FUNCTIONS and any(start <= address < end for start, end in self.parts_of(entry))]
            if not here:
                return found
            if len(here) > 1 or not self.origin(here[0]):
                return []
            found.insert(0, (self.origin(here[0]), here[0]))
            inside = here[0].in_scope()

    def complete(self, unit):
        """Adds the code of its functions to a unit, with files as in its own line table, and without the places of what isn't from it."""
        numbers = self.numbers_in(unit)
        for function in self.trees.get(unit.root.offset, ()):
            to_unit = {number: numbers.get(path) for number, path in self.paths(self.table_of(function)).items()}
            todo = [(function, None, None)]
            while todo:
                entry, parent, around = todo.pop()
                added = type(entry)(entry.offset, entry.tag, parent)
                added.attributes = dict(entry.attributes)
                if entry.tag in FUNCTIONS and self.origin(entry):
                    added.attributes["abstract_origin"] = self.origin(entry).offset
                if "call_file" in added.attributes:
                    file = to_unit.get(entry.number("call_file")) if around == unit.root.offset else None
                    added.attributes.update(call_file=file, call_line=file and entry.number("call_line"))
                unit.entries[entry.offset] = added
                inside = self.unit_of(entry) if entry.tag in FUNCTIONS else around
                todo += [(child, added, inside) for child in entry.children]
        unit.elsewhere = {offset: entry for offset, entry in self.functions.items() if offset not in unit.entries}
        source = self.path(unit.root.name or "", unit.root)
        if self.sources[source] == 1 and source in numbers:
            unit.lines[unit.files[numbers[source]]] |= self.lines.get(source, set())

    @functools.lru_cache(maxsize=None)
    def numbers_in(self, unit):
        """path -> number of the files in the line table of a unit"""
        return {os.path.normpath(name): number for number, name in unit.files.items()}

    def files_in(self, unit, table):
        """number -> how a unit spells it, of the files in a line table of the link step"""
        numbers = self.numbers_in(unit)
        return {number: unit.files.get(numbers.get(path)) for number, path in self.paths(table).items()}
