"""Which source files a unit was compiled from, and what the debug info shows about the #ifs in them."""

import bisect, fcntl, functools, os, pickle, re
from collections import Counter
from expressions import Expressions, Facts
from gcc import language_option, predefined_macros
from source import COMMENT_OR_LITERAL, IDENTIFIER, SourceFile, find, blank_literals, is_file_in, macros_in, separate
from tokens import TOKEN, TYPE_KEYWORDS, is_name

FILES_LIMIT = 3000          # files searched for #includes
INCLUDE = re.compile(r'(["<])(.*?)[">]')
ANY_DEFINITION = re.compile(r"(?:#|%:|\?\?=)\s*(?:/\*.*?\*/\s*)*define\b", re.S)
FUNCTION_OR_BRACE = re.compile(r"[{}]|(\*|\b[A-Za-z_]\w*)\s*\b([A-Za-z_]\w*)\s*\(", re.A)
PLAIN_DEFINITION = re.compile(r"^[ \t]*#[ \t]*define[ \t]+((?:[^\n]*\\\n)*[^\n]*)", re.M)


class Unreadable(Exception):
    """A call, or the unit that it is in, can't be read. Its text is the reason."""


class SourceTree:
    """The files in the source directory, each read once. folder: where processes share what takes long."""

    def __init__(self, root, folder):
        self.root, self.folder = os.path.abspath(root), folder

    @functools.lru_cache(maxsize=None)
    def find(self, name, comp_dir):
        return find(name, comp_dir, self.root)

    @functools.lru_cache(maxsize=None)
    def read(self, path):
        return SourceFile(self.text(path))

    def text(self, path):
        with open(path, encoding="utf-8", errors="replace") as file:
            return file.read()

    def has(self, path):
        return is_file_in(path, self.root)

    @functools.cached_property
    def paths_by_name(self):
        """file name -> the paths of the files that are called so"""
        paths = {}
        for directory, _, names in os.walk(self.root):
            for name in names:
                paths.setdefault(name, []).append(os.path.join(directory, name))
        return paths

    @functools.cached_property
    def definitions(self):
        """name -> [(parameters or None, replacement)] of the macros in all files, whether a unit includes them or not. Only the first process
        that asks reads them."""
        with open(self.folder + "/definitions", "a+b") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            file.seek(0)
            try:
                return pickle.load(file)
            except (EOFError, pickle.UnpicklingError):
                file.truncate(0)
                definitions = self.read_definitions()
                pickle.dump(definitions, file)
                return definitions

    def read_definitions(self):
        definitions = {}
        for path in (path for paths in self.paths_by_name.values() for path in paths if self.has(path)):
            for name, macros in definitions_in(self.text(path)).items():
                definitions.setdefault(name, []).extend(macros)
        return definitions

    @functools.lru_cache(maxsize=None)
    def functions(self, path):
        """The names that this file declares or defines as functions at top level, by the look of it."""
        code = blank_literals("\n".join(self.read(path).code))
        depth, names = 0, set()
        for found in FUNCTION_OR_BRACE.finditer(code):
            if found[0] == "{":
                depth += 1
            elif found[0] == "}":
                depth = max(depth - 1, 0)
            elif depth == 0 and (found[1] == "*" or is_name(found[1]) or found[1] in TYPE_KEYWORDS):
                names.add(found[2])
        return names

    @functools.lru_cache(maxsize=None)
    def directories_with(self, argument):
        """The directories where an #include with this argument would find a file."""
        end = "/" + argument
        return [path[:-len(end)] for path in self.paths_by_name.get(os.path.basename(argument), ()) if path.endswith(end) and self.has(path)]


def definitions_in(text):
    """What macros_in gives, but faster for the many files that are simple."""
    plain = PLAIN_DEFINITION.findall(text)
    if len(plain) != len(ANY_DEFINITION.findall(text)) or any("/*" in COMMENT_OR_LITERAL.sub("", rest) for rest in plain):
        return macros_in(separate(text)[1])
    return macros_in([(0, "define", COMMENT_OR_LITERAL.sub(lambda m: " " if m[0][0] == "/" else m[0], rest.replace("\\\n", " "))) for rest in plain])


class Evidence:
    """What the debug info of a unit says about source files. lines: path -> the lines that it mentions, for each file that exists."""

    def __init__(self, unit, tree):
        self.tree, self.primary = tree, tree.find(unit.root.name or "", unit.comp_dir)
        self.producer = unit.root.attributes.get("producer", "")
        self.lines = {self.primary: set()} if self.primary else {}
        for name, lines in unit.lines.items():
            self.add(tree.find(name, unit.comp_dir), lines)
        for entry in unit.entries.values():
            for file, line in ("decl_file", "decl_line"), ("call_file", "call_line"):
                name = unit.files.get(entry.number(file))
                if name and entry.number(line) is not None:
                    self.add(tree.find(name, unit.comp_dir), {entry.number(line)})

    def add(self, path, lines):
        if path:
            self.lines.setdefault(path, set()).update(lines)


class Includes:
    """Which files the #includes of a unit mean.

    The line table names only files with code or declarations in them. Those and the #includes that led to them show in which
    directories the compiler looked, and which of two it looked in first: there the headers are that hold only macros.

    guards: path -> the name that keeps the file from being read twice. Its macro has no value, or a number that nobody should ask for.
    guard_names: these, and those without a value that keep only the first part of a file from being read twice."""

    def __init__(self, evidence):
        self.tree = evidence.tree
        self.named = set(evidence.lines)
        self.files = {path: self.tree.read(path) for path in evidence.lines}
        self.arguments = {found[2] for file in self.files.values() for _, keyword, rest in file.directives
            if keyword.startswith("include") for found in [INCLUDE.match(rest)] if found}
        self.written_directories = tuple({"/" + os.path.dirname(argument) for argument in self.arguments if "/" in argument})
        self.found = {}         # (path of the file with the #include, its argument, is it #include_next) -> path
        self.directories = self.search_directories()
        self.first = self.search_order()
        self.find_unnamed()
        self.defined_names = set().union(*(file.defines for file in self.files.values()))
        self.functions = set().union(*(self.tree.functions(path) for path in self.files)) - self.defined_names
        first_names = {path: first_guard_name(file) for path, file in self.files.items()}
        self.guards = {path: name for path, name in first_names.items() if name and name == self.files[path].guard}
        self.guard_names = set(first_names.values()) - {None}

    def search_directories(self):
        ends = ["/" + argument for argument in sorted(self.arguments) if not argument.startswith(".")]
        return list(dict.fromkeys(path[:-len(end)] for end in ends for path in sorted(self.named) if path.endswith(end)))

    def search_order(self):
        """The pairs of directories of which the first comes before the second: both have the file, and it was read there."""
        pairs = set()
        for argument in self.arguments:
            directories = self.tree.directories_with(argument)
            used = [d for d in directories if d + "/" + argument in self.named]
            if len(used) == 1:
                pairs.update((used[0], d) for d in directories if d != used[0])
        while True:
            more = {(a, d) for a, b in pairs for c, d in pairs if b == c and a != d} - pairs
            if not more:
                return pairs
            pairs |= more

    def find_unnamed(self):
        todo = sorted(self.named)
        for _ in range(FILES_LIMIT):
            if not todo:
                return
            path = todo.pop()
            for _, keyword, rest in self.files[path].directives:
                found = INCLUDE.match(rest) if keyword.startswith("include") else None
                is_next = keyword == "include_next"
                if not found or self.resolve(path, rest, is_next):
                    continue
                header = self.search(path, found[1] == '"' and keyword == "include", found[2])
                if header:
                    self.found[path, found[2], is_next] = header
                    if header not in self.files:
                        self.files[header] = self.tree.read(header)
                        todo.append(header)
        raise Unreadable("its unit includes too many files")

    def search(self, path, looks_beside, argument):
        """The file in the search directories, or None if there is another of its name in the source, which could be the one."""
        beside = os.path.normpath(os.path.join(os.path.dirname(path), argument))
        if looks_beside and self.tree.has(beside):
            return beside
        # x/sys isn't searched itself if #includes have to write <sys/b.h>
        others = [d for d in self.tree.directories_with(argument) if not d.endswith(self.written_directories)]
        paths = {d: os.path.normpath(d + "/" + argument) for d in self.directories + others}
        hits = [d for d, candidate in paths.items() if candidate != path and self.tree.has(candidate)]
        hits = [d for d in hits if not any((other, d) in self.first for other in hits)]
        known = [d for d in hits if d in self.directories]
        return paths[known[0]] if known and len({self.tree.text(paths[d]) for d in hits}) == 1 else None

    def resolve(self, path, argument, is_next=False):
        """The files that this #include may mean."""
        found = INCLUDE.match(argument)
        if not found:
            return []
        if (path, found[2], is_next) in self.found:
            return [self.found[path, found[2], is_next]]
        beside = os.path.normpath(os.path.join(os.path.dirname(path), found[2]))
        if found[1] == '"' and beside in self.named and not is_next:
            return [beside]
        end = "/" + re.sub(r"^(\.\.?/)+", "", os.path.normpath(found[2]))
        hits = [p for p in self.files if p in self.named and p.endswith(end) and p != path]
        # a/b.h isn't what <b.h> means if somebody has to write <a/b.h> to get it
        longer = tuple("/" + other for other in self.arguments if len(other) >= len(end))
        return [p for p in hits if not p.endswith(longer)] or hits

    @functools.lru_cache(maxsize=None)
    def names_defined_by(self, path):
        """What reading the file may define or undefine, by way of its own #includes too."""
        names, seen, todo = set(), {path}, [path]
        while todo:
            path = todo.pop()
            file = self.files[path]
            names |= file.defines | {rest.split()[0] for _, keyword, rest in file.directives if keyword == "undef" and rest}
            for _, keyword, rest in file.directives:
                if keyword.startswith("include"):
                    new = set(self.resolve(path, rest, keyword == "include_next")) - seen
                    seen |= new
                    todo += new
        return names


def first_guard_name(file):
    """The name if the file begins with #ifndef NAME and #define NAME. The latter may have a number if this goes for the whole file. Then it
    can still be an option with a default, but nothing tells the two apart."""
    if len(file.directives) < 3 or any(group[0][0] == 0 and len(group) > 1 for group in file.groups):
        return None
    (_, test, condition), (_, keyword, rest) = file.directives[:2]
    found = re.fullmatch(r"(!\s*defined\s*\(?\s*)?(\w+)\s*\)?", condition, re.A)
    is_test = found and (test == "ifndef" and not found[1] or test == "if" and found[1])
    if not is_test or keyword != "define" or not re.fullmatch(re.escape(found[2]) + (r"(\s+\d+)?" if found[2] == file.guard else ""), rest):
        return None
    return found[2]


class UnitFiles:
    """The files of a unit, and how the #ifs in them went, as far as the debug info shows.

    shown: (path, index of the directive) -> was this branch compiled. The debug info has a line in one of the group's branches.
    likely: the same, from a branch having the only #include of a file that was read.
    facts: what the shown outcomes say about names that no file of the unit defines."""

    def __init__(self, unit, tree):
        evidence = Evidence(unit, tree)
        self.primary, self.producer = evidence.primary, evidence.producer
        self.predefined, self.language = predefined_macros(self.producer), language_option(self.producer)
        self.expressions = Expressions(self.language)
        self.includes = Includes(evidence)
        self.shown, self.likely, self.facts = {}, {}, Facts()
        times_included = Counter(path for file_path, file in self.includes.files.items() for _, keyword, rest in file.directives
            if keyword.startswith("include") for path in self.includes.resolve(file_path, rest))
        for path, file in self.includes.files.items():
            lines = sorted(evidence.lines.get(path, ()))
            only_includes = sorted(line for line, keyword, rest in file.directives if keyword.startswith("include")
                for targets in [self.includes.resolve(path, rest)] if len(targets) == 1 and times_included[targets[0]] == 1)
            for group in file.groups:
                self.find_shown(path, file, group, lines)
                self.find_likely(path, file, group, only_includes)
                if not (path in self.includes.guards and group[0][0] == 0):
                    self.collect_facts(path, file, group)
        self.facts.outcomes = {text: fact for text, fact in self.facts.outcomes.items()
            if not self.includes.defined_names.intersection(IDENTIFIER.findall(text))}

    @functools.cached_property
    def definitions(self):
        """name -> the tokens of each replacement that a file has for it"""
        definitions = {}
        for file in self.includes.files.values():
            for name, macros in macros_in(file.directives).items():
                definitions.setdefault(name, []).extend(TOKEN.findall(replacement) for _, replacement in macros)
        return definitions

    def find_shown(self, path, file, group, lines):
        possible = [i for i, _, _ in group if i not in file.impossible]
        compiled = branches_with(lines, group, possible)
        if not compiled and len(group) > 1 and len(possible) == 1 and file.directives[group[-1][0]][1] == "else":
            compiled = possible
        for i, _, _ in group:
            if len(compiled) == 1:
                self.shown[path, i] = i == compiled[0]
            elif i in file.impossible:
                self.shown[path, i] = False

    def find_likely(self, path, file, group, only_includes):
        compiled = branches_with(only_includes, group, [i for i, _, _ in group if i not in file.impossible])
        if len(compiled) == 1:
            self.likely.update({(path, i): i == compiled[0] for i, _, _ in group})

    def collect_facts(self, path, file, group):
        for i, _, _ in group:
            outcome, condition = self.shown.get((path, i)), file.condition(i)
            if outcome is not None and condition is not None:
                self.facts.add_shown(self.expressions.tree(condition, {})[0], outcome)
            if outcome is not False:
                return      # the later conditions weren't evaluated, or it isn't known


def branches_with(lines, group, possible):
    """The branches that have one of these lines in them."""
    return [i for i, start, end in group if i in possible and bisect.bisect_left(lines, end) > bisect.bisect_right(lines, start)]
