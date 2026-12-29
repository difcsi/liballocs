"""The C source files that a binary was built from: finding them, and reading them without a preprocessor."""

import os, re

LITERAL = re.compile(r""""(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'""", re.S)
COMMENT_OR_LITERAL = re.compile(r"/\*.*?\*/|//[^\n]*|" + LITERAL.pattern, re.S)
# a NUL is a line break inside a comment, which doesn't end a directive
DIRECTIVE = re.compile(r"^[ \t\f\0]*#((?:[^\n]*\\\n)*[^\n]*)", re.M)
IDENTIFIER = re.compile(r"[A-Za-z_]\w*", re.A)
DEFINITION = re.compile(r"([A-Za-z_]\w*)(?:\(([^)]*)\))?\s*(.*)", re.A | re.S)
PARAMETERS_THEN_DECLARATION = re.compile(r"\w\s*\([\w\s,]*\)\s*[A-Za-z_]")


def find(name, comp_dir, root):
    """The path of a source file that the debug info names, or None. It is the longest ending of the name that exists in root.

    The file name alone is enough only in the tree that the unit was built in: elsewhere it can be another file's."""
    if not name.startswith(comp_dir + "/"):
        name = os.path.join(comp_dir, name)
    parts = os.path.normpath(name).split("/")
    if parts[0] == "..":
        return None
    shortest = 1 if is_in_build_tree("/".join(parts), comp_dir, root) else 2
    for i in range(len(parts) - shortest + 1):
        path = os.path.join(root, *parts[i:])
        if is_file_in(path, root):
            return path
    return None


def is_in_build_tree(name, comp_dir, root):
    """The build tree is what root stands for: the build directory without its longest ending that exists in root."""
    if not os.path.isabs(name) or not os.path.isabs(comp_dir):
        return not os.path.isabs(name)
    parts = os.path.normpath(comp_dir).split("/")
    endings = (i for i in range(1, len(parts)) if os.path.isdir(os.path.join(root, *parts[i:])))
    tree = "/".join(parts[:next(endings, len(parts))]) or "/"
    return os.path.commonpath([name, tree]) == tree


def is_file_in(path, root):
    """Whether this is a file in root, also after following links."""
    real_root = os.path.realpath(root)
    return os.path.isfile(path) and os.path.commonpath([real_root, os.path.realpath(path)]) == real_root


def separate(text):
    """The code, with spaces in the place of comments and directives, and the directives as (line, keyword, rest)."""
    hidden = COMMENT_OR_LITERAL.sub(lambda m: blank(m[0]).replace("\n", "\0") if m[0][0] == "/" else m[0], text.replace("\0", " "))
    directives, line, end = [], 1, 0
    for found in DIRECTIVE.finditer(hidden):
        line += len(re.findall(r"[\n\0]", hidden[end:found.start(1)]))
        end = found.start(1)
        directive = re.match(r"\s*(\w*)\s*(.*)", re.sub(r"\\\n|\0", " ", found[1]), re.S)
        directives.append((line, directive[1], directive[2].strip()))
    return DIRECTIVE.sub(lambda m: blank(m[0]), hidden).replace("\0", "\n"), directives


def blank(text, filler=" "):
    return re.sub(r"[^\n\0]", filler, text)


def blank_literals(code):
    return LITERAL.sub(lambda m: blank(m[0], "x"), code)


def cut(text, line):
    """The first block in braces at top level that this line is in, normally a function, as (first line, header, body)."""
    return next(blocks_at(text, line), None)


def blocks_at(text, line):
    """The blocks in braces at top level that this line is in, each as (first line, header, body)."""
    code = blank_literals(separate(text)[0])
    depth = start = opened = 0
    earlier = []    # where the declarations since the last block start
    for token in re.finditer("[{};]", code):
        at = token.start()
        if token[0] == ";" and depth == 0:
            earlier.append(start)
            start = at + 1
        elif token[0] == "{":
            if depth == 0:
                opened = at
                if not code[start:at].strip():
                    # f (a, b) int a; int b; { ... }
                    while earlier and not PARAMETERS_THEN_DECLARATION.search(code, start, at):
                        start = earlier.pop()
            depth += 1
        elif token[0] == "}" and depth == 0:
            # the branches of an #if can close a block more than once
            start, earlier = at + 1, []
        elif token[0] == "}":
            depth -= 1
            if depth == 0:
                if code.count("\n", 0, opened) < line <= code.count("\n", 0, at) + 1:
                    start += len(code[start:]) - len(code[start:].lstrip())
                    yield code.count("\n", 0, start) + 1, text[start:opened], text[opened:at + 1]
                start, earlier = at + 1, []


def definition(text):
    """(name, parameters or None, replacement) of what follows a #define, or None"""
    found = DEFINITION.match(text)
    return found and found.groups()


def macros_in(directives):
    """name -> [(parameters or None, replacement)], whatever #if the definitions are in"""
    macros = {}
    for _, keyword, rest in directives:
        found = definition(rest) if keyword == "define" else None
        if found:
            macros.setdefault(found[0], []).append(found[1:])
    return macros


class SourceFile:
    """The directives of a file, and line by line its code without them and without comments.

    groups: for each #if with its #elif and #else, [(index of the directive, its line, line of the group's next directive)].
    impossible: the branches that have an #error directly in them. guard: the name that keeps the file from being read twice."""

    def __init__(self, text):
        code, self.directives = separate(text)
        self.code = code.split("\n")
        self.defines = set(macros_in(self.directives))
        self.is_once = any(keyword == "pragma" and rest == "once" for _, keyword, rest in self.directives)
        self.groups, self.impossible, self.guard = [], set(), None
        self.follow_conditions()

    def follow_conditions(self):
        open_groups = []
        for i, (line, keyword, _) in enumerate(self.directives):
            if keyword in ("if", "ifdef", "ifndef"):
                open_groups.append([i])
            elif not open_groups:
                continue
            elif keyword in ("elif", "else"):
                open_groups[-1].append(i)
            elif keyword == "error":
                self.impossible.add(open_groups[-1][-1])
            elif keyword == "endif":
                group = open_groups.pop()
                starts = [self.directives[j][0] for j in group]
                self.groups.append(list(zip(group, starts, starts[1:] + [line])))
                if group == [0] and i == len(self.directives) - 1:
                    self.guard = self.guard_name()

    def guard_name(self):
        _, keyword, condition = self.directives[0]
        found = re.fullmatch(r"(!\s*defined\s*\(?\s*)?(\w+)\s*\)?", condition)
        is_guard = found and found[2] in self.defines and (keyword == "ifndef" or found[1])
        return found[2] if is_guard else None

    def condition(self, i):
        """The expression of a branch, as #if would have it. None for #else."""
        _, keyword, rest = self.directives[i]
        return None if keyword == "else" else {"ifdef": "defined ", "ifndef": "! defined "}.get(keyword, "") + rest
