"""Which macro definitions the compiler saw at a line, worked out without its include paths and options.

An #if whose outcome nothing shows is decided one way or the other, and the decision is noted with everything that rests on it.
A definition is None if the macro is known to be undefined, and otherwise (parameters or None, replacement)."""

import os, re
from collections import Counter
from typing import NamedTuple
from debuginfo import allocation_functions
from expressions import Evaluation, Facts, text_of, without_not
from includes import Unreadable
from source import IDENTIFIER, definition
from tokens import KEYWORDS, MEMBER_OR_NUMBER_OR_LITERAL

STEPS_LIMIT = 400000        # directives followed in one reading of a unit
NESTING_LIMIT = 100
RECURSION_LIMIT = 2         # how often a file can be open already when it is included again

IFS = "if", "ifdef", "ifndef"
ELSES = "elif", "else"
NOTHING = frozenset()


class Pass:
    """One time that the compiler read the target file. macros: name -> definition, on entry. changes: [(line, name, definition)].
    skipped: the lines that weren't compiled. decisions: line of an #if -> the decisions that its outcome rests on.
    rests_on: macro -> the decisions that its definitions rest on, on entry or later."""

    def __init__(self, macros, rests_on):
        self.macros, self.rests_on, self.changes, self.skipped, self.decisions = macros, rests_on, [], set(), {}


class OpenFile(NamedTuple):
    path: str
    line: list      # the only element is the line of the current directive
    record: Pass


class Preprocessor:
    """Follows the directives of a unit up to a target file, for one choice of decisions at a time."""

    def __init__(self, unit_files, target):
        self.unit_files, self.target = unit_files, target
        first = Reading(unit_files, target, {}, Counter(), [])
        # these were read by way of files that aren't known
        self.unreached = [path for path in unit_files.includes.files if path in unit_files.includes.named and not first.visits[path]]
        self.visits = Reading(unit_files, target, {}, first.visits, self.unreached).visits

    def read(self, decided):
        """The Reading with these decisions, given as text -> (tree, outcome)."""
        return Reading(self.unit_files, self.target, decided, self.visits, self.unreached)


class Reading:
    """The files of a unit as the compiler may have read them. passes: each Pass over the target file.

    An #if is decided, in this order, by what the debug info shows, by the macros collected so far, and by facts about names that nothing
    defines. What is still open goes as C would have it with those names undefined.
    decisions: text -> (tree, outcome), for what was open. rests_on: macro -> the decisions that its definition rests on."""

    def __init__(self, unit_files, target, decided, usual_visits, unreached):
        self.unit_files, self.includes, self.files = unit_files, unit_files.includes, unit_files.includes.files
        self.primary, self.target, self.usual_visits = unit_files.primary, target, usual_visits
        self.facts, self.decisions = Facts(unit_files.facts.outcomes), {}
        for tree, outcome in decided.values():
            self.facts.add_decision(tree, outcome)
        self.macros = dict.fromkeys(self.includes.guard_names)      # nothing defines them but their files
        self.macros.update(unit_files.predefined)
        self.rests_on, self.steps = {}, STEPS_LIMIT
        self.stack, self.passes, self.visits = [], [], Counter()
        self.unreached, self.place_of_target = list(unreached), None
        self.read_unit()

    def read_unit(self):
        if self.target in self.unreached:
            self.unreached.remove(self.target)
            self.place_of_target = self.unknown_include()
            if self.place_of_target is None:
                self.read_unreached()
                self.follow(self.target, NOTHING)
        if self.primary in self.files:
            self.follow(self.primary, NOTHING)
        self.read_unreached()
        if not self.visits[self.target]:
            self.follow(self.target, NOTHING)

    def unknown_include(self):
        """The index of the last #include in the unit's main file that nothing is known of, best one of a file like the target."""
        if self.primary not in self.files:
            return None
        directives = self.files[self.primary].directives
        unknown = [i for i, (_, keyword, rest) in enumerate(directives)
            if keyword.startswith("include") and not self.includes.resolve(self.primary, rest)]
        kind = os.path.splitext(self.target)[1]
        alike = [i for i in unknown if os.path.splitext(directives[i][2].strip('"<>'))[1] == kind]
        return (alike or unknown or [None])[-1]

    def read_unreached(self):
        todo, self.unreached = self.unreached, []
        for path in todo:
            if not self.visits[path]:
                self.follow(path, NOTHING)

    def follow(self, path, decisions):
        """Reads a file. decisions: those that its being included rests on."""
        file, guard = self.files[path], self.guard(path)
        if sum(open_file.path == path for open_file in self.stack) > RECURSION_LIMIT or len(self.stack) > NESTING_LIMIT:
            raise Unreadable("its unit's #includes go too deep")
        self.visits[path] += 1
        if guard:
            if self.macros.get(guard) is not None:
                return
            decisions |= self.rests_on.get(guard, NOTHING)
        if guard == path:
            self.macros[path] = None, ""
        record = Pass(dict(self.macros), dict(self.rests_on)) if path == self.target else None
        self.stack.append(OpenFile(path, [0], record))
        FileReader(self, file, path, decisions, record).read()
        self.stack.pop()
        if record:
            self.passes.append(record)

    def guard(self, path):
        """The macro that keeps a file from being read twice. For #pragma once that is its path."""
        return self.includes.guards.get(path) or self.files[path].is_once and path

    def define(self, name, macro, decisions):
        if macro and name in self.includes.guard_names:
            macro = None, "__value_of_" + name
        self.macros[name] = macro
        if not decisions:
            self.rests_on.pop(name, None)
        for open_file in self.stack:
            if open_file.record:
                open_file.record.changes.append((open_file.line[0], name, macro))

    def note(self, names, decisions):
        """These names may be defined or not by these decisions."""
        if decisions:
            for rests_on in [self.rests_on] + [open_file.record.rests_on for open_file in self.stack if open_file.record]:
                rests_on.update({name: rests_on.get(name, NOTHING) | decisions for name in names})

    def after_include(self, path, i, was_found, decisions):
        """At an #include of the main file: what the unit read by unknown ways is read before its own code, or in the place of a
        file that isn't known."""
        if path != self.primary:
            return
        is_last = not any(keyword.startswith("include") for _, keyword, _ in self.files[path].directives[i + 1:])
        if not was_found or is_last:
            self.read_unreached()
            if i == self.place_of_target:
                self.place_of_target = None
                self.follow(self.target, decisions)

    def is_taken(self, path, i):
        """(whether this branch is compiled if no earlier one of its group was, the decisions that this rests on)"""
        condition, shown = self.files[path].condition(i), self.unit_files.shown.get((path, i))
        if i == 0 and path in self.includes.guards:
            return True, NOTHING
        is_read_once = self.usual_visits[path] <= 1 and self.visits[path] == 1
        if shown is not None and (self.guard(path) or is_read_once):
            if condition is not None:
                self.correct(condition, shown)
            return shown, NOTHING
        if condition is None:
            return True, NOTHING
        tree, looked_up = self.unit_files.expressions.tree(condition, self.macros)
        decisions = NOTHING.union(*(self.rests_on[name] for name in looked_up if name in self.rests_on))
        evaluation = Evaluation(tree, self.facts)
        if evaluation.outcome is not None:
            return evaluation.outcome, decisions | evaluation.decisions
        # what was read more than once was compiled as shown at least once
        guess = self.unit_files.likely.get((path, i), Evaluation(tree, self.facts, is_guess=True).outcome) if shown is None else shown
        return self.decide(tree, decisions, guess)

    def decide(self, tree, decisions, outcome):
        plain, plain_outcome = without_not(tree, outcome)
        text = text_of(plain)
        self.decisions[text] = plain, plain_outcome
        self.facts.add_decision(plain, plain_outcome)
        return outcome, decisions | {text}

    def correct(self, condition, outcome):
        """If the macros collected so far say otherwise than the debug info, they are wrong."""
        tree, _ = self.unit_files.expressions.tree(condition, {})
        shown = Facts()
        shown.add_shown(tree, outcome)
        for text, (is_defined, _) in shown.outcomes.items():
            name = text.replace("defined ", "", 1)
            if text == name or not IDENTIFIER.fullmatch(name) or is_defined is None:
                continue
            if is_defined != (self.macros.get(name) is not None):
                self.rests_on.pop(name, None)
                if is_defined:
                    self.macros.pop(name, None)     # but not known with which value
                    self.facts.outcomes[text] = True, NOTHING
                else:
                    self.macros[name] = None


class FileReader:
    """Follows the directives of one file for a Reading."""

    def __init__(self, reading, file, path, inherited, record):
        self.reading, self.file, self.path, self.inherited, self.record = reading, file, path, inherited, record
        self.groups = []            # for each open #if: [was a branch taken, is this one compiled, the decisions that rests on]
        self.skipped_from = None

    def is_live(self):
        return all(is_compiled for _, is_compiled, _ in self.groups)

    def decisions(self):
        """Those that the current line's being compiled rests on."""
        return self.inherited.union(*(decisions for _, _, decisions in self.groups))

    def read(self):
        for i, (line, keyword, rest) in enumerate(self.file.directives):
            self.reading.steps -= 1
            if self.reading.steps < 0:
                raise Unreadable("its unit has too many directives")
            self.reading.stack[-1].line[0] = line
            was_live = self.is_live()
            if keyword in IFS:
                self.open_group(i, line, was_live)
            elif keyword in ELSES and self.groups:
                self.next_branch(i, line)
            elif keyword == "endif" and self.groups:
                self.groups.pop()
            elif keyword in ("define", "undef"):
                self.define(keyword, rest, was_live)
            elif keyword.startswith("include"):
                self.include(i, rest, keyword == "include_next", was_live)
            if self.record:
                self.note_skipped(line, was_live)
        if self.record and not self.is_live():
            self.record.skipped.update(range(self.skipped_from, len(self.file.code) + 1))

    def note_skipped(self, line, was_live):
        is_live = self.is_live()
        if was_live and not is_live:
            self.skipped_from = line
        elif not was_live and is_live:
            self.record.skipped.update(range(self.skipped_from, line + 1))

    def open_group(self, i, line, is_live):
        is_compiled, decisions = self.reading.is_taken(self.path, i) if is_live else (False, NOTHING)
        self.groups.append([is_compiled, is_compiled, decisions])
        self.note_decisions(line, decisions)

    def next_branch(self, i, line):
        group = self.groups[-1]
        is_reached = all(is_compiled for _, is_compiled, _ in self.groups[:-1]) and not group[0]
        is_compiled, decisions = self.reading.is_taken(self.path, i) if is_reached else (False, NOTHING)
        group[:] = group[0] or is_compiled, is_compiled, group[2] | decisions
        self.note_decisions(line, group[2])

    def note_decisions(self, line, decisions):
        if self.record and decisions:
            self.record.decisions[line] = self.record.decisions.get(line, NOTHING) | decisions

    def define(self, keyword, rest, is_live):
        found = definition(rest)
        if not found:
            return
        name, *macro = found
        decisions = self.decisions()
        if is_live:
            self.reading.define(name, tuple(macro) if keyword == "define" else None, decisions)
        self.reading.note([name], decisions)

    def include(self, i, argument, is_next, is_live):
        reading, decisions = self.reading, self.decisions()
        if not is_live and not decisions:
            return
        name = IDENTIFIER.match(argument)
        if name and reading.macros.get(name[0]) is not None:
            argument = reading.macros[name[0]][1]
            decisions |= reading.rests_on.get(name[0], NOTHING)
        found = reading.includes.resolve(self.path, argument, is_next)
        if is_live:
            for path in self.best(found):
                reading.follow(path, decisions)
            reading.after_include(self.path, i, bool(found), decisions)
        else:
            for path in found:
                guard = reading.guard(path)
                if not guard or reading.macros.get(guard) is None or guard in reading.rests_on:
                    reading.note(reading.includes.names_defined_by(path), decisions)
                    reading.note([guard] if guard else [], decisions)

    def best(self, found):
        """Of the files that an #include may mean, those that weren't read yet, or else one that isn't being read."""
        fresh = [path for path in found if not self.reading.visits[path]]
        being_read = {open_file.path for open_file in self.reading.stack}
        return fresh or [path for path in found if path not in being_read][:1] or found[:1]


class UnwantedMacros:
    """Tells which of the macros at a function can't have been in effect there, as the debug info has something else of the name."""

    def __init__(self, unit, known_names, macros, changes, function, code):
        self.known_names, self.variables, self.functions = known_names, unit.variables(function), allocation_functions()
        self.declared = {e.name for e in unit.root.children if e.name and e.tag in ("typedef", "variable", "subprogram")}
        self.tags = set(re.findall(r"\b(?:struct|union|enum)\s+([A-Za-z_]\w*)", code, re.A))
        self.definitions, self.answers = {}, {}
        for name, macro in list(macros.items()) + [change[1:] for change in changes]:
            if macro:
                self.definitions.setdefault(name, []).append(macro)

    def __call__(self, name):
        if name not in self.answers:
            self.answers[name] = self.is_unwanted(name)
        return self.answers[name]

    def is_unwanted(self, name):
        plain = [replacement for parameters, replacement in self.definitions.get(name, ()) if parameters is None]
        return name in self.variables and bool(plain) \
            or name in self.declared and self.leads_to_unknown(name) \
            or name in self.tags and any(not IDENTIFIER.fullmatch(replacement) for replacement in plain)

    def leads_to_unknown(self, name):
        todo, seen = [name], {name, "__VA_ARGS__"}
        while todo:
            for parameters, replacement in self.definitions.get(todo.pop(), ()):
                used = set(IDENTIFIER.findall(MEMBER_OR_NUMBER_OR_LITERAL.sub(" ", replacement)))
                for other in used - set(IDENTIFIER.findall(parameters or "")) - KEYWORDS - seen:
                    seen.add(other)
                    if other in self.definitions:
                        todo.append(other)
                    elif other not in self.known_names and not other.startswith("__builtin_") and other not in self.functions:
                        return True
        return False
