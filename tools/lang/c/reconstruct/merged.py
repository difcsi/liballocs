"""Which functions gcc has merged others into. It does that if their code is the same, whatever their types are called, and the debug info doesn't
say so. What such a function allocates can have the type of either, so it gets none.

The binary shows it: the source names another function where this one is called or inlined, a static function is called from another unit, or
another function that the source defines is at the same address, or only a jump to it. If one was merged into another, what this calls stands
for what the source of the first calls. Where that is something else, it was merged too."""

import functools, re
from collections import Counter
from source import IDENTIFIER, LITERAL, blank, blocks_at, separate

SITES = {"call_site": "call_return_pc", "GNU_call_site": "low_pc"}
ALIASES = {"typedef", "const_type", "volatile_type", "restrict_type", "atomic_type"}
FLOATS = {3: "complex", 4: "float"}     # by DW_AT_encoding


class Merged:
    """functions: the entries of some functions with code, with what is inlined in them. defined: name -> {the unit's offset: the entry} of
    the functions that their units define. definition: gives the entry that defines the function of an entry. unit_of: gives the offset of the
    unit that such an entry is in. path_of: gives the path of a file in the source by its number and an entry or address that has it."""

    def __init__(self, info, tree, functions, defined, definition, unit_of, path_of):
        self.tree, self.defined, self.definition, self.unit_of, self.path_of = tree, defined, definition, unit_of, path_of
        starts = {part[0]: definition(function) for function in functions if definition(function) for part in info.parts_of(function)}
        calls, callers = {}, {}     # function -> those that it calls, and that call it
        self.times = times = Counter()      # (function, entry that calls it, place)
        self.inlined = set()        # (function, one that is inlined there)
        self.found = {}     # function that others were merged into -> these, as far as the source names them
        function_at = lambda address: starts.get(address) or starts.get(info.code.jump(info.code.after_landing(address)))
        for address, function in starts.items():
            places = [address] + [other for other in info.jumps.get(address, ()) if other not in starts]
            # without .part.0 and the like
            bases = [name.split(".")[0] for place in places for name in info.symbols.get(place, ()) if ".localalias" not in name]
            others = {other for name in bases for other in defined.get(name, {}).values() if name != function.name or bases.count(name) > 1}
            if others - {function}:
                self.found.setdefault(function, set()).update(others - {function})
        todo = [(child, function) for function in functions for child in function.children]
        while todo:
            entry, around = todo.pop()
            caller, function, place = definition(around), None, None
            if entry.tag == "inlined_subroutine":
                function, place = definition(entry), (path_of(entry, entry.number("call_file")), entry.number("call_line"), entry.number("call_column"))
            elif entry.tag in SITES and entry.number(SITES[entry.tag]):
                address = entry.number(SITES[entry.tag])
                target, row = info.code.target(address) or info.code.jump(address - 2), info.row_at(address - 1)
                function = target and function_at(target)
                place = row and (path_of(address - 1, row[1]), *row[2:])
            if function and caller and function is not caller:
                calls.setdefault(caller, set()).add(function)
                callers.setdefault(function, set()).add(caller)
                times[function, around, place] += 1
                if entry.tag == "inlined_subroutine":
                    self.inlined.add((caller, function))
            todo += [(child, entry if entry.tag == "inlined_subroutine" else around) for child in entry.children]
        for (function, around, place), count in times.items():
            is_named, others = self.named(function, definition(around), place)
            if is_named:
                # this function doesn't stand for another that is called as often there
                others = {other for other in others if times.get((other, around, place), 0) < count
                    and not self.is_called_in_arguments(other, around, place) and self.place(other)[0] and self.may_be_same(function, other)}
            if others or not is_named:
                self.found.setdefault(function, set()).update(others)
        todo = [(function, other) for function, others in self.found.items() for other in {None} | others]
        while todo:
            function, other = todo.pop()
            for called in calls.get(function, ()):
                instead = self.called_instead(called, function, other) if other else set() if callers[called] <= self.found.keys() else None
                if instead is not None:
                    todo += [(called, one) for one in instead - self.found.get(called, set())] + [(called, None)] * (called not in self.found)
                    self.found.setdefault(called, set()).update(instead)

    def called_instead(self, called, function, other):
        """The functions that another one calls where the one that it was merged into calls this one. None if it is this one, or if the source
        of the other can't be read."""
        words, own = self.words_of(other), self.defined.get(called.name, {}).get(self.unit_of(other))
        others = {own or called} if words is None or called.name in words else set()
        if words and (function, called) in self.inlined:
            # gcc has inlined small functions before it merges. Then the callers are the same, but these need not be, or are in another order.
            others |= self.functions(words, other)
        elif words:
            others |= {one for one in self.only_in(other, function) if self.may_be_same(called, one)}
        is_other_static = not own and "external" not in called.attributes
        return None if others == {called} and not is_other_static else others - {called}

    @functools.lru_cache(maxsize=None)
    def only_in(self, function, other):
        """The functions that the source of a function names, and that of another doesn't."""
        return self.functions(self.words_of(function) - (self.words_of(other) or set()), function)

    def functions(self, names, user):
        """The functions that these names can mean where another function has them."""
        units = [self.defined[name] for name in names if name in self.defined]
        return {function for its in units for function in ([its[self.unit_of(user)]] if self.unit_of(user) in its else its.values())}

    @functools.lru_cache(maxsize=None)
    def words_of(self, function):
        """The names that the source of a function calls, and those behind its macros. None if it can't be read."""
        return set().union(*map(self.names_behind, self.called_in(self.source_of(function)[1]))) if self.source_of(function)[1] else None

    def place(self, function):
        return self.path_of(function, function.number("decl_file")), function.number("decl_line")

    @functools.lru_cache(maxsize=None)
    def source_of(self, function):
        """(header, body) of a function in the source"""
        path, line = self.place(function)
        code = "\n".join(self.lines(path)[line - 1:]) if path and line else ""
        block = next(blocks_at(code, code.count("\n", 0, code.find("{")) + 1), None)
        return block[1:] if block and function.name in IDENTIFIER.findall(block[1]) else ("", "")

    def may_be_same(self, function, other):
        """Whether two functions have as many parameters and return the same kind of value, as far as that is known. gcc merges no other
        whole functions."""
        return all(None in both or both[0] == both[1] for both in zip(self.signature(function), self.signature(other)))

    @functools.lru_cache(maxsize=None)
    def signature(self, function):
        header = self.source_of(function)[0]
        header = header[header.find(function.name):]
        return (header.count(","), "..." in header) if header else None, self.returned(function)

    def returned(self, function):
        """The kind and size of what a function returns, or None if that isn't known."""
        entry, entries = function, self.entries_beside(function.parent)
        if entry.attributes.keys() & {"abstract_origin", "specification"}:
            return None
        for _ in entries:
            if entry is not function and entry.tag not in ALIASES:
                break
            if "type" not in entry.attributes:
                return "void"
            entry = entries.get(entry.attributes["type"])
            if not entry:
                return None
        if entry.tag == "pointer_type":
            return "pointer"
        kind = {"base_type": FLOATS.get(entry.number("encoding"), "integer"), "enumeration_type": "integer", "structure_type": "struct",
            "union_type": "union"}.get(entry.tag)
        size = entry.number("byte_size")
        return (kind, size) if kind and size is not None else None

    @functools.lru_cache(maxsize=None)
    def entries_beside(self, parent):
        return {entry.offset: entry for entry in parent.children}

    def called_in(self, text):
        """The names in a piece of code that are called, or are macros or given to one."""
        names = [name for name, call in re.findall(r"\b([A-Za-z_]\w*)\b\s*(\(?)", text) if call or name in self.tree.definitions]
        return names + [name for macro in re.finditer(r"\b[A-Za-z_]\w*\b", text) if macro[0] in self.tree.definitions
            for name in IDENTIFIER.findall(arguments(text, macro.end()))]

    def text_at(self, place):
        """The code from the beginning of a line, and the match of the name at a column of it, or None"""
        path, line, column = place
        text = "\n".join(self.lines(path)[line - 1:line + 200])
        return text, IDENTIFIER.match(text, column - 1) if column else None

    def named(self, function, caller, place):
        """(whether the source can mean this function at a place in a caller, the other functions that it can mean there)"""
        units = self.defined.get(function.name, {})
        own = units.get(self.unit_of(caller))
        if own and own is not function:
            return False, {own}
        if not place or not place[0] or not place[1]:
            return False, set()
        text, at = self.text_at(place)
        if not at:
            names = IDENTIFIER.findall(text.split("\n")[0])
            return function.name in names, self.functions(set().union(*map(self.names_behind, names)), caller) - {function}
        # gcc can give a call that is an argument the place of the outer call, and gives what comes from a macro that of the macro
        names = [at[0], *(IDENTIFIER.findall if at[0] in self.tree.definitions else self.called_in)(arguments(text, at.end()))]
        behind = set().union(*(self.names_behind(name) for name in names))
        others = self.functions(behind, caller) - {function}
        if function.name not in behind or not own and "external" not in function.attributes:
            return False, others
        return True, others

    def is_called_in_arguments(self, function, around, place):
        """Whether a function is called wherever the arguments of what stands at a place name it, and that itself can't mean it."""
        text, at = self.text_at(place)
        if not at or function.name in self.names_behind(at[0]):
            return False
        end = at.end() + len(arguments(text, at.end()))
        starts = [found.start() for found in IDENTIFIER.finditer(text, at.end(), end) if function.name in self.names_behind(found[0])]
        return bool(starts) and all((function, around, (place[0], place[1] + text.count("\n", 0, start), start - text.rfind("\n", 0, start)))
            in self.times for start in starts)

    def has(self, function):
        """Whether others may have been merged into a function."""
        definition = self.definition(function)
        return not definition or definition.offset in {function.offset for function in self.found}

    @functools.lru_cache(maxsize=None)
    def lines(self, path):
        """The code of a file, with spaces in the place of literals too."""
        with open(path, encoding="latin-1") as file:
            return LITERAL.sub(lambda literal: blank(literal[0]), separate(file.read())[0]).split("\n")

    @functools.lru_cache(maxsize=None)
    def names_behind(self, name):
        """A name, and if it is a macro, the names in its definitions and in those of the macros that they use."""
        seen, todo = {name}, [name]
        while todo:
            new = {name for _, text in self.tree.definitions.get(todo.pop(), ()) for name in IDENTIFIER.findall(text)} - seen
            seen |= new
            todo += new
        return seen


def arguments(text, start):
    """What is in the parentheses that come next."""
    depth, end = 0, start
    for token in re.finditer(r"[()]|\w+", text[start:]):
        depth += {"(": 1, ")": -1}.get(token[0], 0)
        if depth <= 0:
            break
        end = start + token.end()
    return text[start:end]
