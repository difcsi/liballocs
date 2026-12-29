"""Which allocating calls a binary has, and the types that dumpallocs gives them.

Nothing here decides a type. An answer is only refused: if it is text, if it rests on something that isn't known, or if another reading
of the source that the debug info doesn't rule out gives another."""

import functools, itertools, os, re, subprocess
from collections import Counter
from typing import NamedTuple
from debuginfo import ENV, TOOLS, Declarations, Frame, allocation_functions
from definitions import Definitions
from gcc import GNU_PRODUCER, TOOL_TIME_LIMIT, expand, standard_macros
from includes import Unreadable, UnitFiles
from landmarks import ALLOCATION, LISTED, SOME_CALL, CallSites, CodeLines, Landmark, is_there
from macros import Preprocessor, UnwantedMacros
from merged import Merged
from names import TEXT_ENUM, TypeNames, UnitsBefore, without_text_enums
from repair import STAND_INS, UNDECLARED, Mender
from source import IDENTIFIER, blocks_at, cut
from tokens import TAG_KEYWORDS, TOKEN, calls_around, calls_in, closing, is_name, names_declared_in, touched_names, variables_given

MENDS_LIMIT = 150           # changes to one reading of a function
READINGS_LIMIT = 200        # readings of a unit for one call

CIL_MESSAGE = re.compile(r"\.i\[(\d+):[^\]]*\] : (.*)|\.i:(\d+): (?!Warning)\w+: (.*)")
UNTYPED = "__uniqtype____uninterpreted_byte"
# the type of an array's elements, or of what is first in a made-up struct
LEADING_TYPE = re.compile(r"(?:__uniqtype__(?:__ARR\d+_)*|structure_type \S+ \{ member : (?:\(array_type \[type = )*)([\w$]+)", re.A)
CHARACTERS = {"signed_char$8", "unsigned_char$8"}
NOT_ALLOCATING = {"malloc_usable_size"}


class ObjectCall(NamedTuple):
    """A line of an .objallocs file: a call or jump that may allocate. callers: for each function that it is inlined in, innermost first,
    that function's name and where it is called, as (name, file, line). target: where it goes, or None if it is through a pointer."""
    binary: str
    return_address: int
    file: str
    line: int
    callers: tuple
    target: int = None

    def is_certain(self):
        """Whether it allocates by itself. objdumpallocs lists a direct call only for its name, but all calls through a pointer."""
        return self.target is not None or any(name in allocation_functions() for name, _, _ in self.callers)


class SourceCall(NamedTuple):
    """A call in the source that may allocate. file: as the .objallocs file spells it. callee: None if it isn't known. is_certain: whether
    it allocates without the source saying so. unknown_calls: the function's calls of which nothing says what is called, as (line,
    is_certain). count: how many calls that may allocate the binary has on the line."""
    file: str
    line: int
    frame: Frame
    callee: str
    is_certain: bool
    unknown_calls: frozenset = frozenset()
    count: int = 1


class FoundCalls(NamedTuple):
    """calls: the SourceCalls. places: ObjectCall -> (file, line) of its SourceCall. others: ObjectCall -> whether it may allocate, for
    those that have no SourceCall. failures: (ObjectCall, exception) for those that can't be told about."""
    calls: list
    places: dict
    others: dict
    failures: list


class Allocation(NamedTuple):
    """type: as in a line of an .allocs file. may_be_array: "1" or "0". meaning: equal for the same type, even if its name differs."""
    callee: str
    type: str
    may_be_array: str
    meaning: tuple = ()


class Answer(NamedTuple):
    """allocations: an Allocation for each allocating call on the line, all of one type. reason: why there are none."""
    allocations: tuple
    reason: str = ""
    is_read: bool = True

    def types(self):
        return {(allocation.meaning, allocation.may_be_array) for allocation in self.allocations}


def read_object_call(line):
    """The ObjectCall in a line of an .objallocs file. None if it can't be one."""
    binary, _, address, file, number, _, _, _, callers = (line.rstrip("\n").split("\t") + [""] * 9)[:9]
    if not re.fullmatch(r"0x[0-9a-f]+", address) or not re.fullmatch(r"\d+", number, re.A):
        return None
    inlined = (re.fullmatch(r"([^@]*)@(.*):(\d+)", caller, re.A) for caller in callers.split(";"))
    return ObjectCall(binary, int(address, 16), file, int(number), tuple((m[1], m[2], int(m[3])) for m in inlined if m))


class Dumpallocs:
    """CIL with the dumpallocs plugin. folder: where its input and output files go."""

    def __init__(self, folder):
        liballocs = os.path.dirname(TOOLS)
        library = os.environ.get("CIL_LIBDIR")
        cil = (library + "/../../../../.." if library else liballocs + "/contrib/cil") + "/_build/install/default"
        plugins = TOOLS + "/lang/c"
        self.folder, self.program = folder, cil + "/bin/cilly.native"
        self.options = ["--out", "/dev/null", "--decil", "--load", plugins + "/cilallocs/cilallocs.cmxs",
            "--load", plugins + "/dumpallocs/dumpallocs.cmxs", "--dodumpallocs", "--dumpallocs-pointer-type", "--keepunused",
            "--cstd", "c11"]
        ocaml_path = [cil + "/lib"] + [path for path in [os.environ.get("OCAMLPATH")] if path]
        self.env = dict(ENV, LANG="C", TMPDIR=folder, OCAMLPATH=":".join(ocaml_path),
            ELFTIN=os.environ.get("ELFTIN", liballocs + "/contrib/elftin"))

    def ask(self, code):
        """([(callee, type, array flag)] for all calls, or None if CIL can't read the code, [(line, message)])"""
        path = self.folder + "/function.i"
        with open(path, "w", encoding="utf-8", errors="replace") as file:
            file.write(code)
        if os.path.exists(path + ".allocs"):
            os.unlink(path + ".allocs")
        result = subprocess.run([self.program, *self.options, path], cwd=self.folder, env=self.env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace", timeout=TOOL_TIME_LIMIT)
        if result.returncode or not os.path.exists(path + ".allocs"):
            messages = [m.groups() for m in CIL_MESSAGE.finditer(result.stdout + result.stderr)]
            return None, [(int(a or b), text or other_text) for a, text, b, other_text in messages]
        with open(path + ".allocs", encoding="utf-8", errors="replace") as file:
            return [tuple(line.rstrip("\n").split("\t")[-3:]) for line in file], []


def judge(callee, type_, flag):
    """The Answer for what dumpallocs says of one call. Its type still has dumpallocs' name."""
    if type_ == UNTYPED:
        return Answer((), "dumpallocs gives no type")
    if UNDECLARED in type_:
        return Answer((), "the type rests on an undeclared name")
    leading = LEADING_TYPE.match(type_)
    name = leading[1].replace("$$", "$") if leading else ""
    if name in CHARACTERS or name.startswith(TEXT_ENUM):
        return Answer((), "text")
    return Answer((Allocation(callee, without_text_enums(type_), flag),))


class UnitReader:
    """Answers for the calls in one unit."""

    def __init__(self, info, unit, tree, dumpallocs):
        self.info, self.unit, self.tree, self.dumpallocs = info, unit, tree, dumpallocs
        self.units_before = UnitsBefore(info, unit, tree.folder)

    @functools.cached_property
    def files(self):
        return UnitFiles(self.unit, self.tree)

    @functools.cached_property
    def known_names(self):
        return set(IDENTIFIER.findall("\n".join(self.unit.declarations())))

    @functools.cached_property
    def functions(self):
        return {e.name for e in self.unit.root.children if e.tag == "subprogram"}

    @functools.cached_property
    def definitions(self):
        declared = [e for entry in self.unit.root.children for e in [entry] + (entry.children if entry.tag == "enumeration_type" else [])]
        return Definitions(self.tree, {e.name for e in declared if e.name}, set(self.unit.typedefs), self.files.includes.functions)

    @functools.cached_property
    def merged(self):
        """The functions of the unit that gcc may have merged others into."""
        unit = self.unit
        if unit.root.offset in self.info.link_step.trees:
            return self.info.link_step.merged(self.info, self.tree)
        functions = [entry for entry in unit.root.children if entry.tag == "subprogram"]
        defined = {}
        # dwz can put the entry that has the code, but no name, before the one with the name
        for entry in sorted(functions, key=lambda entry: not entry.name):
            if "declaration" not in entry.attributes:
                for name in unit.names_of(entry):
                    defined.setdefault(name, {unit.root.offset: entry})
        return Merged(self.info, self.tree, [entry for entry in functions if self.info.parts_of(entry)], defined,
            lambda entry: next((defined[name][unit.root.offset] for name in unit.names_of(entry) if name in defined), None),
            lambda entry: unit.root.offset, lambda _, number: self.tree.find(unit.files.get(number) or "", unit.comp_dir))

    @functools.cached_property
    def call_sites(self):
        return CallSites(self.unit)

    def source_calls(self, object_calls):
        """The FoundCalls for some ObjectCalls."""
        found, unknown, places, others, failures = {}, {}, {}, {}, []
        for call in object_calls:
            try:
                source_call = self.source_call(call)
            except Exception as error:
                if call.is_certain():
                    failures.append((call, error))
                else:
                    others[call] = True
                continue
            if not source_call:
                others[call] = self.may_allocate(call)
            else:
                found[call] = source_call
                places[call] = source_call.file, source_call.line
                if not source_call.callee:
                    unknown.setdefault(source_call.frame.function, set()).add((source_call.frame.line, source_call.is_certain))
        counts = count_calls(found)
        calls = [call._replace(unknown_calls=frozenset(unknown.get(call.frame.function, ())), count=counts[call.frame])
            for call in dict.fromkeys(found.values())]
        return FoundCalls(calls, places, others, failures)

    def may_allocate(self, call):
        """Whether an ObjectCall that isn't one of an allocation function's may allocate all the same, as far as the debug info says."""
        if self.is_no_call(call):
            return False
        called = self.call_sites.names.get(call.return_address)
        return not called or any(self.is_like_allocation(name) for name in called)

    def is_like_allocation(self, name):
        """Whether a function has a name like those that allocate, and returns a pointer, if that is known."""
        if not LISTED.search(name) or name in NOT_ALLOCATING:
            return False
        described = [entry for entry in self.unit.root.children if entry.tag == "subprogram" and name in self.unit.names_of(entry)
            and {"type", "prototyped"} & entry.attributes.keys()]
        returned = [self.unit.bare_type(self.unit.type_of(entry)) for entry in described]
        return "memalign" in name or not described or any(type_ and type_.tag == "pointer_type" for type_ in returned)

    def source_call(self, call):
        """The SourceCall of an ObjectCall, or None if it isn't an allocating one."""
        functions = set(allocation_functions())
        called = self.call_sites.names.get(call.return_address)
        is_other = called is not None and not called & functions
        if is_other and not any(name in functions for name, _, _ in call.callers) or self.is_no_call(call):
            return None
        frames = self.info.frames(call.return_address - 1)
        if not frames:
            raise Unreadable("the debug info doesn't say which function it is in")
        # inlined allocation functions are part of the call
        depth = next((i for i, frame in enumerate(frames) if frame.function not in functions), None)
        if depth is None or depth == 0 and is_other:
            return None
        if depth > len(call.callers):
            raise Unreadable("addr2line and objdumpallocs don't agree on where it is inlined")
        if depth:
            callee, file, line = call.callers[depth - 1]
        else:
            callee, file, line = min(called & functions) if called else None, call.file, call.line
        if line != frames[depth].line:
            raise Unreadable("addr2line and objdumpallocs don't agree on its line")
        return SourceCall(file, line, frames[depth], callee, callee is not None or call.is_certain())

    def is_no_call(self, call):
        """Whether it is a jump in a function, which objdumpallocs lists too."""
        return self.stays_in_function(call) or call.target is None and self.call_sites.is_missing(call.return_address)

    def stays_in_function(self, call):
        """Whether it is a jump in a function that has a name like an allocation function's."""
        entries = (entry for entry in self.unit.entries.values() if entry.tag == "subprogram" and entry.number("low_pc") and entry.number("high_pc"))
        return call.target is not None and any(entry.number("low_pc") <= call.return_address - 1 < entry.number("high_pc")
            and entry.number("low_pc") < call.target < entry.number("high_pc") for entry in entries)

    def answer(self, call):
        """The Answer for a SourceCall, or None if there turns out to be no allocating call, or if nothing shows that there is one."""
        try:
            return CallReader(self, call).answer()
        except Unreadable:
            if call.is_certain or self.has_allocation(call):
                raise
            return None

    def has_allocation(self, call):
        """Whether the line in the source calls an allocation function, as far as can be seen without its macros."""
        path = call.frame.file and self.tree.find(call.frame.file, self.unit.comp_dir)
        code = self.tree.read(path).code if path else []
        return 1 <= call.frame.line <= len(code) and not allocation_functions().keys().isdisjoint(IDENTIFIER.findall(code[call.frame.line - 1]))


class Version(NamedTuple):
    """A function as the compiler may have seen it, macros expanded."""
    header: str
    body: str
    first_line: int

    def header_lines(self):
        return CodeLines(self.header, self.first_line)

    def body_lines(self):
        return CodeLines(self.body, self.first_line + self.header.count("\n"))

    def lines(self):
        return CodeLines(self.header + self.body, self.first_line)


class CallReader:
    """Asks dumpallocs about a call, for every way to read the function around it that the debug info leaves open."""

    def __init__(self, unit_reader, call):
        self.unit, self.dumpallocs, tree = unit_reader.unit, unit_reader.dumpallocs, unit_reader.tree
        self.line, self.callee, self.functions = call.frame.line, call.callee, unit_reader.functions
        self.call, self.unit_reader = call, unit_reader
        self.path = call.frame.file and tree.find(call.frame.file, self.unit.comp_dir)
        if not self.path:
            raise Unreadable("the source directory doesn't have the file")
        self.function = self.entry_of(call.frame.function)
        self.known_names, self.definitions = unit_reader.known_names, unit_reader.definitions
        self.variables = self.unit.variables(self.function)
        is_file = lambda name: name and tree.find(name, self.unit.comp_dir) == self.path
        self.declared_lines = {line for file, line in self.unit.declared_at(call.frame.function) if is_file(file)}
        self.landmarks = unit_reader.call_sites.landmarks(self.function, unit_reader.info, is_file)
        self.landmarks |= {Landmark(line, ALLOCATION if is_certain else SOME_CALL) for line, is_certain in call.unknown_calls}
        file = tree.read(self.path)
        self.code, self.files = file.code, unit_reader.files
        self.groups = file.groups
        self.ifs_around = {start for group in file.groups if group[0][1] < self.line < group[-1][2] for _, start, _ in group}
        self.preprocessor = Preprocessor(self.files, self.path)
        self.versions, self.answers, self.misplaced = {}, {}, None

    def entry_of(self, function):
        """The most detailed entry of a function, whose name may be a linkage name."""
        entries = [e for e in self.unit.root.children if e.tag == "subprogram" and e.name and function in self.unit.names_of(e)]
        if not entries:
            raise Unreadable("the debug info has no function %s" % function)
        return max(entries, key=lambda e: len(e.children))

    def answer(self):
        """The answer that all readings agree on. The first that differs settles it. If what is open doesn't matter to the type, one is enough.

        The first reading decides what is open as C would with undefined names. For each decision that the result rests on there is
        another reading, with that decision the other way and the ones before it the same, and so on from there."""
        if GNU_PRODUCER.match(self.unit.root.attributes.get("producer", "")) and self.unit_reader.merged.has(self.function):
            return Answer((), "gcc may have merged another function into this one")
        answer, todo = None, [{}]
        for _ in range(READINGS_LIMIT):
            if not todo:
                break
            is_first = not answer
            decided = todo.pop(0)
            for other in self.read(decided, todo):
                if answer and answer.types() != other.types():
                    return Answer((), "readings of the source that are both possible give different types")
                answer = answer or other
                if not answer.allocations:
                    return answer
            if answer and is_first and todo:
                without_open = self.answer_without_open(decided)
                if without_open:
                    return without_open
        else:
            if answer:
                return Answer((), "too much is open in the source")
        if answer or self.answers and not self.callee:
            return answer
        if self.misplaced and not self.answers:
            raise Unreadable("no reading of the source fits the debug info, for example because " + self.misplaced)
        raise Unreadable("there is no allocating call on the line, as far as its macros are known")

    def read(self, decided, todo):
        """Yields the Answers of the reading with these decisions. Adds the readings to try because of it."""
        reading, rests_on = self.preprocessor.read(decided), set()
        for one in reading.passes:
            if self.line in one.skipped:
                rests_on.update(*(one.decisions.get(line, ()) for line in self.ifs_around))
                continue
            code = "\n".join("" if number in one.skipped else text for number, text in enumerate(self.code, 1))
            for block in blocks_at(code, self.line):
                version = self.version(block, one, reading, rests_on)
                if version and version not in self.answers:
                    self.answers[version] = self.ask(version)
                if version and self.answers[version]:
                    yield self.answers[version]
        before = dict(decided)
        for text, (tree, outcome) in reading.decisions.items():
            if text in rests_on and text not in decided:
                todo.append(dict(before, **{text: (tree, not outcome)}))
                before[text] = tree, outcome

    def answer_without_open(self, decided):
        """The Answer if everything that is open is unknown to dumpallocs too, or None if there is no type then. decided: the decisions of a
        reading that has the function."""
        for one in self.preprocessor.read(decided).passes:
            open_lines = {number for start, end in self.open_parts(one) for number in range(start, end + 1)}
            code = "\n".join("" if number in one.skipped | open_lines else text for number, text in enumerate(self.code, 1))
            blocks = [] if self.line in one.skipped else [block for block in blocks_at(code, self.line) if self.has_declared_line(block)]
            if len(blocks) == 1:
                first_line, header, body = blocks[0]
                macros, changes = macros_before(one, first_line), changes_inside(one, blocks[0])
                open_names = {name for name in used_macros(header + body, macros, changes) if one.rests_on.get(name)}
                version = self.expand(blocks[0], macros, changes, open_names)
                last_line = first_line + (header + body).count("\n")
                open_code = "\n".join(self.code[number - 1] for number in sorted(open_lines) if first_line <= number <= last_line)
                touched = self.names_touched_by(TOKEN.findall(open_code) + sorted(open_names))
                answer = version and self.ask(version, open_names, touched)
                if answer and answer.allocations:
                    return answer
        return None

    def has_declared_line(self, block):
        first_line, header, _ = block
        return not self.declared_lines.isdisjoint(range(first_line, first_line + header.count("\n") + 1))

    def open_parts(self, one):
        """The lines of the branches, as (first, last), that may be compiled or not, without that of the call."""
        for group in self.groups:
            if any(start in one.decisions for _, start, _ in group):
                for _, start, end in group:
                    if not start < self.line < end:
                        yield start, end

    def names_touched_by(self, tokens):
        """The variables of the function that this code may change, also through the macros that it uses, whichever definition they have."""
        touched, seen, todo = set(), set(), [tokens]
        while todo:
            tokens = todo.pop()
            touched.update(touched_names(tokens))
            for i, token in enumerate(tokens):
                if is_name(token) and token not in self.functions and tokens[i + 1:i + 2] == ["("] and not self.definitions.is_count(token):
                    touched.update(variables_given(tokens, i + 1))
                if token not in seen:
                    seen.add(token)
                    todo += self.files.definitions.get(token, ())
        return touched.intersection(self.variables)

    def version(self, block, one, reading, rests_on):
        """The Version of a block of the source in this Pass, or None if it isn't the function in the binary. Adds the decisions that it
        rests on."""
        first_line, header, body = block
        last_line = first_line + (header + body).count("\n")
        macros, changes = macros_before(one, first_line), changes_inside(one, block)
        used = used_macros(header + body, macros, changes)
        rests_on.update(*(decisions for line, decisions in one.decisions.items() if first_line <= line <= last_line))
        rests_on.update(*(one.rests_on.get(name, ()) for name in used))
        key = block, tuple(sorted(used.items())), tuple(changes)
        if key not in self.versions:
            version = self.expand(block, macros, changes)
            is_function = version and self.has_header(version) and self.has_landmarks(version, CodeLines(header + body, first_line))
            self.versions[key] = version if is_function else None
        return self.versions[key]

    def expand(self, block, macros, changes, open_names=frozenset()):
        """The Version of a block of the source, with these macros left as they are."""
        first_line, header, body = block
        is_unwanted = UnwantedMacros(self.unit, self.known_names, macros, changes, self.function, header + body)
        wanted = {name: macro for name, macro in standard_macros().items() if name not in macros and name not in self.known_names}
        wanted.update(macros)
        wanted = {name: macro for name, macro in wanted.items() if name not in open_names and not is_unwanted(name)}
        changes = [change for change in changes if change[1] not in open_names and not is_unwanted(change[1])]
        text = expand(header + body, first_line, wanted, changes, self.files.language)
        expanded = cut(text, self.line - first_line + 1)
        if not expanded:
            return None
        return Version(*expanded[1:], first_line + expanded[0] - 1)

    def has_header(self, version):
        """Whether it is the function, by its name on the line where the debug info has its declaration."""
        header, name = version.header_lines(), self.function.name
        if any(token == name and line in self.declared_lines for token, line in zip(header.tokens, header.lines)):
            return True
        self.misplaced = self.misplaced or "%s doesn't stand where the debug info says" % name
        return False

    def has_landmarks(self, version, source):
        """Whether the names that the debug info places in the function are there, before or after macro expansion."""
        lines = version.lines()
        known_names = self.known_names - self.files.includes.defined_names
        known_names |= {*self.variables, *names_declared_in(lines.tokens), *allocation_functions()}
        for landmark in sorted(self.landmarks, key=lambda landmark: (landmark.line, landmark.kind, sorted(landmark.names))):
            if not source.lines[0] <= landmark.line <= source.lines[-1] \
                    or not is_there(landmark, source, lines, known_names, self.functions):
                self.misplaced = "line %d doesn't have the %s of %s that the debug info has there" \
                    % (landmark.line, landmark.kind, min(landmark.names, default="something"))
                return False
        return True

    def ask(self, version, open_names=frozenset(), touched=frozenset()):
        """The Answer for a version. None if it has no allocating call. open_names, touched: what else is unknown, see Mender."""
        body, calls = self.find_calls(version)
        if not calls:
            return None
        on_line = sum(body.lines[i] == self.line for i in calls)
        if not self.callee and self.has_other_call(version) or self.call.count > on_line and self.may_have_macro(version, open_names):
            return Answer((), "another call there may allocate, and nothing says which of them this is")
        # gcc may have made one of these functions from another
        calls = [i for i in calls if body.tokens[i] == self.callee] or calls
        answers = [self.ask_about(version, body.tokens, call, open_names, touched) for call in calls]
        for answer in answers:
            if not answer.allocations:
                return answer
        if any(answer.types() != answers[0].types() for answer in answers):
            return Answer((), "the calls on this line have different types")
        return Answer(tuple({allocation.callee: allocation for answer in answers for allocation in answer.allocations}.values()))

    def has_other_call(self, version):
        """Whether there is another call around the line that may be the one in the binary, whose callee isn't known: a call through a pointer
        if it is one, or else one of a function that has a name like an allocation function's."""
        body = version.body_lines()
        for name in calls_in(body.tokens, *body.statements_at(self.line), set(self.unit.typedefs)):
            if name in allocation_functions():
                continue
            if self.call.is_certain:
                if name and self.unit_reader.is_like_allocation(name):
                    return True
            elif not name or name in self.variables or name not in self.functions and not self.definitions.is_function(name):
                return True
        return False

    def may_have_macro(self, version, open_names):
        """Whether a name in the statements on the line may be a macro that isn't known."""
        body = version.body_lines()
        start, end = body.statements_at(self.line)
        names = {token for i, token in enumerate(body.tokens) if start <= i < end and is_name(token)
            and (i == 0 or body.tokens[i - 1] not in (".", "->", "goto") + TAG_KEYWORDS)}
        names -= {*self.variables, *names_declared_in(body.tokens), *allocation_functions()} - open_names
        return not names.isdisjoint(open_names) or self.definitions.may_have_macro(names)

    def find_calls(self, version):
        """(the CodeLines of the body, the indices of the calls in it that the binary may have on the line): those there, and those that are
        an argument of a call there. gcc gives such an argument the line of the outer call, unless it has to be converted."""
        body = version.body_lines()
        tokens, functions = body.tokens, set(allocation_functions())
        places = {i: {body.lines[i]}.union(*(body.lines[start:end] for start, end in calls_around(tokens, i, closing(tokens, i + 1))))
            for i, token in enumerate(tokens[:-1]) if token in functions and tokens[i + 1] == "(" and tokens[i - 1] not in (".", "->")}
        near = [i for i in places if self.line in places[i]]
        # a line where the binary has a call too has its own, if there is only one that can be it
        others = {landmark.line for landmark in self.landmarks if landmark.kind == ALLOCATION} | {line for line, _ in self.call.unknown_calls}
        calls = [i for i in near if body.lines[i] == self.line or body.lines[i] not in others
            or any(body.lines[i] in lines for other, lines in places.items() if other != i)]
        return body, near if calls and len(calls) < self.call.count else calls

    def ask_about(self, version, tokens, call, open_names, touched):
        """The Answer for one call: from as much of the function as CIL can parse, or else from the call alone."""
        header = self.unit.declare(self.unit.type_of(self.function), self.function.name + self.unit.parameters(self.function, with_names=True))
        declarations = self.declarations(version)
        for is_alone in False, True:
            mender = Mender(self.unit, self.function, header, tokens, call, self.line, self.known_names, self.definitions,
                open_names, touched)
            if is_alone:
                mender.keep_only_call()
            answers = {judge(*row) for row in self.mend(mender, declarations) if row[0] == mender.callee}
            if len(answers) > 1:
                return Answer((), "dumpallocs gives several types")
            if answers:
                answer = answers.pop()
                is_known = all(mender.is_known(allocation.type) for allocation in answer.allocations)
                return self.with_names(answer, version, call) if is_known else Answer((), "it rests on something that isn't known")
        return Answer((), "CIL can't parse the call", is_read=False)

    def with_names(self, answer, version, call):
        """The Answer with the metadata's names."""
        names = TypeNames(self.unit_reader.units_before, self.unit, self.function, self.call.file, self.call.line, version.body_lines(), call)
        translated = [names.translate(allocation.type) for allocation in answer.allocations]
        if None in translated:
            return Answer((), "the metadata has no name that is only this type's")
        return Answer(tuple(allocation._replace(type=type_, meaning=meaning) for allocation, (type_, meaning) in zip(answer.allocations, translated)))

    def declarations(self, version):
        words = set(IDENTIFIER.findall(version.header + version.body)) - {self.function.name}
        declarations = Declarations(self.unit, words)
        for variables in self.variables.values():
            for type_, _ in variables:
                declarations.add_type(type_)
        tokens = version.body_lines().tokens
        called = {token for token, after in zip(tokens, tokens[1:]) if after == "(" and is_name(token) and token not in self.known_names}
        functions = ["extern long %s ();" % name for name in sorted(called.difference(self.variables)) if self.definitions.is_function(name)]
        return declarations.lines + functions + STAND_INS

    def mend(self, mender, declarations):
        """What dumpallocs says of the function once CIL can parse it, or nothing."""
        for _ in range(MENDS_LIMIT):
            code, first_line = mender.text(declarations)
            rows, errors = self.dumpallocs.ask(code)
            if rows is not None:
                return rows
            if not mender.mend(errors, first_line):
                break
        return []


def count_calls(found):
    """frame -> the number of calls in the binary for its line, given the SourceCall of each ObjectCall. If the function is inlined in several
    places, the highest of them. An allocation function that is inlined is one call, though it can have several in different places."""
    counts = Counter()
    for call, source_call in found.items():
        inlined = tuple(itertools.takewhile(lambda caller: caller[0] in allocation_functions(), call.callers))
        place = inlined and (inlined, call.file, call.line, call.target)
        counts[source_call.frame, call.callers[len(inlined):], source_call.callee, place] += 1
    of_callee, of_instance, highest = {}, Counter(), {}
    for (frame, callers, callee, _), count in counts.items():
        of_callee[frame, callers, callee] = max(count, of_callee.get((frame, callers, callee), 0))
    for (frame, callers, _), count in of_callee.items():
        of_instance[frame, callers] += count
    for (frame, _), count in of_instance.items():
        highest[frame] = max(count, highest.get(frame, 0))
    return highest


def macros_before(one, line):
    """The macros of a Pass at this line."""
    macros = dict(one.macros)
    macros.update((name, macro) for changed_line, name, macro in one.changes if changed_line < line)
    return macros


def changes_inside(one, block):
    """The changes to the macros of a Pass that are in this block."""
    first_line, header, body = block
    return [change for change in one.changes if first_line <= change[0] <= first_line + (header + body).count("\n")]


def used_macros(code, macros, changes):
    """name -> its definitions, for the names that this code may lead to"""
    used, todo = {}, set(IDENTIFIER.findall(code))
    seen = set(todo)
    while todo:
        name = todo.pop()
        definitions = [macros[name]] if name in macros else []
        definitions += [macro for _, changed, macro in changes if changed == name]
        used[name] = repr(definitions)
        for macro in definitions:
            new = set(IDENTIFIER.findall(macro[1])) - seen if macro else set()
            seen |= new
            todo |= new
    return used
