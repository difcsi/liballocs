"""Whether a function in the source is the one in the binary: names stand on the lines where the debug info has them."""

import bisect, functools, re
from typing import NamedTuple
from debuginfo import REFERENCE, allocation_functions
from gcc import GNU_PRODUCER, builtin_functions
from tokens import TOKEN, is_name

VARIABLE, CALL, SOME_CALL, ALLOCATION = "variable", "call", "some call", "allocating call"
# what objdumpallocs takes for an allocating call, by a part of the name
LISTED = re.compile(r"malloc|calloc|realloc|memalign|valloc|alloca")


class Landmark(NamedTuple):
    """names: any of them does. SOME_CALL is through a pointer. An ALLOCATION without names is of something that is called like one."""
    line: int
    kind: str
    names: frozenset = frozenset()


class CodeLines:
    """The tokens of a part of a file, and the line of each."""

    def __init__(self, code, first_line):
        self.tokens, self.lines = [], []
        line, end = first_line, 0
        for token in TOKEN.finditer(code):
            line += code.count("\n", end, token.start())
            end = token.start()
            if token[0] != "#":     # nothing in C, and for CIL the start of a line marker
                self.tokens.append(token[0])
                self.lines.append(line)

    def statements_at(self, line):
        """(start, end) of the statements that have tokens on this line, or of the one that goes on over it"""
        start, end = bisect.bisect_left(self.lines, line), bisect.bisect_right(self.lines, line) - 1
        if end < start:
            start = end = max(start - 1, 0)
        while start > 0 and self.tokens[start - 1] not in (";", "{", "}"):
            start -= 1
        while end < len(self.tokens) - 1 and self.tokens[end] not in (";", "{", "}"):
            end += 1
        return start, end + 1


class CallSites:
    """The calls that the debug info of a unit has."""

    def __init__(self, unit):
        self.unit, self.names = unit, {}
        # function name -> the entries of its instances, inlined or not, and of those of its name in other units
        self.instances = {}
        for entry in unit.entries.values():
            if entry.tag in ("call_site", "GNU_call_site"):
                self.names[self.address(entry)] = self.names_called(entry)
            elif entry.tag in ("subprogram", "inlined_subroutine") and entry.attributes.get("abstract_origin") not in unit.elsewhere:
                for name in unit.names_of(entry):
                    self.instances.setdefault(name, []).append(entry)

    def is_missing(self, return_address):
        """Whether the debug info would have a call there, but hasn't. gcc says so of a function if all of its calls have a site. clang says it
        too, but leaves calls out."""
        if return_address in self.names or not GNU_PRODUCER.match(self.unit.root.attributes.get("producer", "")):
            return False
        functions = [entry for entry in self.unit.entries.values() if entry.tag == "subprogram" and entry.may_be_at(return_address - 1)]
        return bool(functions) and all({"call_all_calls", "GNU_all_call_sites"} & entry.attributes.keys() for entry in functions)

    def address(self, entry):
        """What the call returns to."""
        return entry.number("call_return_pc" if entry.tag == "call_site" else "low_pc")

    def names_called(self, entry):
        """The names of the function that is called: none if it is called through a pointer, None if they aren't known"""
        if entry.tag == "call_site":
            reference = REFERENCE.match(str(entry.attributes.get("call_origin")))
            called = reference and int(reference[1], 16)
        else:
            called = entry.attributes.get("abstract_origin")
        if called is None and self.unit.elsewhere and not {"call_target", "GNU_call_site_target"} & entry.attributes.keys():
            return None     # with -flto, gcc doesn't say so if it is a part of a function that it has split
        function = self.unit.entries.get(called) or self.unit.elsewhere.get(called)
        if called in self.unit.elsewhere:
            for name in self.unit.names_of(function):
                self.instances.setdefault(name, []).append(function)
        return set() if called is None else function and self.unit.names_of(function) or None

    @functools.cached_property
    def builtins(self):
        """Functions that gcc may call without their being in the source, or replace with others."""
        names = set().union(*(names for names in self.names.values() if names), self.instances)
        own = {name for name, entries in self.instances.items() if not any(self.has_place(entry) for entry in entries)}
        return (builtin_functions(frozenset(names)) | own) - set(allocation_functions())

    def has_place(self, function):
        """Whether it is declared in the source. gcc's own functions, such as __stack_chk_fail, aren't."""
        for _ in self.unit.entries:
            if not function or "decl_line" in function.attributes:
                return function is not None
            function = self.unit.referred_function(function)
        return False

    def landmarks(self, function, info, is_file):
        """The Landmarks of a function in the file for which is_file is true."""
        found = set()
        for entry in function.in_scope():
            if entry.tag in ("variable", "formal_parameter") and entry.name and is_file(self.unit.files.get(entry.number("decl_file"))):
                found.add(Landmark(entry.number("decl_line"), VARIABLE, frozenset([entry.name])))
        for instance in self.instances.get(function.name, ()):
            for entry in instance.in_scope():
                if entry.tag == "inlined_subroutine":
                    place, names = (self.unit.files.get(entry.number("call_file")), entry.number("call_line")), self.unit.names_of(entry)
                elif self.is_site(entry):
                    place, names = info.place_of(self.address(entry) - 1, self.unit) or (None, None), self.names[self.address(entry)]
                else:
                    continue
                # a call of itself can be one of the part that gcc has split off
                if place[1] and is_file(place[0]) and function.name not in (names or ()):
                    found.add(self.call_landmark(place[1], names))
        return {landmark for landmark in found if landmark and landmark.line}

    def is_site(self, entry):
        return entry.tag in ("call_site", "GNU_call_site") and bool(self.address(entry))

    def call_landmark(self, line, names):
        functions = set(allocation_functions())
        if names is None or names & self.builtins or any(name.startswith("__builtin_") for name in names) and not names & functions:
            return None
        if names & functions:
            # gcc may have made one of them from another
            return Landmark(line, ALLOCATION, frozenset(functions))
        return Landmark(line, CALL if names else SOME_CALL, frozenset(names))


def is_there(landmark, source, expanded, known_names, functions):
    """Whether one of the names is on the line, or, but for an allocating call, something that could be a macro with it.

    source, expanded: the function's CodeLines before and after macro expansion. known_names: what the debug info or the function
    declares, and that isn't a macro in any file."""
    start, end = source.statements_at(landmark.line)
    words = set(source.tokens[start:end])
    start, end = expanded.statements_at(landmark.line)
    tokens = expanded.tokens[start:end] + [""]
    words.update(tokens)
    if landmark.kind == ALLOCATION:
        names = landmark.names or {word for word in words if word in allocation_functions() or LISTED.search(word)}
        return not words.isdisjoint(names)
    if not words.isdisjoint(landmark.names) or landmark.kind == SOME_CALL and not words.isdisjoint(("switch", "goto")):
        return True         # of the latter, objdumpallocs lists the jumps through a table
    for i, token in enumerate(tokens[:-1]):
        is_member = tokens[i - 1:i] in (["."], ["->"])
        if is_name(token) and token not in known_names and not is_member:
            return True     # a macro that isn't known, which can have it
        is_called = tokens[i + 1] == "(" and landmark.kind != VARIABLE
        if is_called and (landmark.kind == SOME_CALL and is_name(token) or is_member or token in (")", "]") or is_name(token) and token not in functions):
            return True
    return False
