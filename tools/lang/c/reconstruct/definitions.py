"""What the definitions in the source directory show of a macro, if it isn't known which of them holds, or whether they are all: that it
can only stand for a number, or what it can change."""

import functools, re
from debuginfo import standard_types
from gcc import builtin_functions, built_ins, compiler_macros, standard_macros
from source import IDENTIFIER
from tokens import ASM_KEYWORDS, ASSIGNMENTS, CLOSING, KEYWORDS, SIZEOF_KEYWORDS, TOKEN, TYPE_KEYWORDS, is_name, is_word, touched_names, \
    variables_given

PASTE = re.compile(r"\w+(?:\s*##\s*\w+)+", re.A)
# these say something about a type, or can change something
TELLING = SIZEOF_KEYWORDS | ASSIGNMENTS | {*ASM_KEYWORDS, "offsetof", "__builtin_offsetof", "++", "--"}
STATEMENT_KEYWORDS = frozenset(("if", "else", "for", "while", "do", "switch"))
# gcc doesn't list these with its macros
ALWAYS_THERE = {"__FILE__", "__LINE__", "__DATE__", "__TIME__", "__COUNTER__", "__BASE_FILE__", "__INCLUDE_LEVEL__", "__TIMESTAMP__"}


class Definitions:
    """tree: the SourceTree, for the definitions in all of its files. declared: the names that the debug info of the unit has at top level.
    types: those of them that are types. functions: the names that the unit's files declare as functions."""

    def __init__(self, tree, declared, types, functions):
        self.functions = functions | {"assert"}     # standard C has it, and it changes nothing
        self.tree, self.types = tree, TYPE_KEYWORDS | types | set(standard_types())
        self.declared = declared | self.types | set(standard_macros()) | set(compiler_macros("-std=gnu17"))

    @functools.cached_property
    def all_names(self):
        return "\n".join(self.tree.definitions)

    def unexplained(self, names):
        """Those of these names that are neither the unit's nor C's own."""
        names = frozenset(name for name in names if not name.startswith("__builtin_")) - self.declared - self.functions - ALWAYS_THERE
        return names - built_ins(names) - builtin_functions(names) if names else names

    @functools.lru_cache(maxsize=None)
    def is_function(self, name):
        """Whether it is a function, though the debug info doesn't have it, and no file defines a macro of the name. gcc leaves out what isn't
        called, and without optimization everything that isn't in the unit."""
        return (name in self.functions or bool(builtin_functions(frozenset([name])))) and name not in self.tree.definitions

    def may_have_macro(self, names):
        """Whether one of these names, which no variable of the function has, may be a macro."""
        return bool(self.unexplained(names)) or any(name in self.tree.definitions for name in names - self.declared)

    @functools.lru_cache(maxsize=None)
    def is_count(self, name):
        """Whether the source directory defines this macro, and every definition is without a type size, an assignment, asm and names
        that nothing explains. The same must hold for the macros that they use."""
        definitions = self.tree.definitions
        if name not in definitions:
            return False
        seen, todo = {name}, [name]
        while todo:
            for parameters, replacement in definitions[todo.pop()]:
                names = self.names_used(parameters, replacement)
                if names is None:
                    return False
                todo += (other for other in names - seen if other in definitions)
                seen |= names
        return not self.unexplained(seen.difference(definitions))

    @functools.lru_cache(maxsize=None)
    def reached_from(self, name):
        """The macros that the definitions of this one lead to, with itself."""
        reached, todo = {name}, [name]
        while todo:
            for parameters, replacement in self.tree.definitions[todo.pop()]:
                tokens, parameters = TOKEN.findall(replacement), parameter_names(parameters)
                names = {token for i, token in enumerate(tokens) if is_name(token) and tokens[i - 1:i] not in (["."], ["->"])} - parameters
                names = names.union(*(self.names_pasted(paste, parameters) for paste in PASTE.findall(replacement)))
                names = {name for name in names if name in self.tree.definitions and name not in reached}
                todo += names
                reached |= names
        return frozenset(reached)

    @functools.lru_cache(maxsize=None)
    def is_head(self, name):
        """Whether this macro, which the source defines, can decide about the statement after it."""
        return any(not STATEMENT_KEYWORDS.isdisjoint(TOKEN.findall(replacement))
            for macro in self.reached_from(name) for _, replacement in self.tree.definitions[macro])

    @functools.lru_cache(maxsize=None)
    def changed_by(self, name):
        """The names that this macro can give another value, besides its arguments, or None if the source has no definition of it. What a
        name in one does that isn't a macro in the source isn't known. It can change what it is given; more isn't taken into account."""
        definitions = self.tree.definitions
        if name not in definitions:
            return None
        texts = [(TOKEN.findall(replacement), parameter_names(parameters))
            for macro in self.reached_from(name) for parameters, replacement in definitions[macro]]
        calls = [[(token, variables_given(tokens, i + 1)) for i, token in enumerate(tokens) if is_name(token) and tokens[i + 1:i + 2] == ["("]]
            for tokens, _ in texts]
        unexplained = self.unexplained({token for (_, parameters), its_calls in zip(texts, calls) for token, variables in its_calls
            if variables and token not in definitions and token not in parameters})
        changed, changes_arguments = set(), False
        for (tokens, parameters), its_calls in zip(texts, calls):
            touched = touched_names(tokens).union(*(variables for token, variables in its_calls if token in unexplained - parameters))
            changed |= touched
            changes_arguments |= not touched.isdisjoint(parameters) or takes_address(tokens, parameters)
        given = {variable for its_calls in calls for _, variables in its_calls for variable in variables}
        return frozenset(changed | given if changes_arguments else changed)

    @functools.lru_cache(maxsize=None)
    def names_pasted(self, paste, parameters):
        """The macros in the source whose name this can make. If all of it comes from parameters, that isn't known, and there are none."""
        pieces = re.split(r"\s*##\s*", paste)
        if parameters.issuperset(pieces):
            return frozenset()
        pattern = "".join(r"\w*" if piece in parameters else re.escape(piece) for piece in pieces)
        return frozenset(re.findall("^%s$" % pattern, self.all_names, re.A | re.M))

    def names_used(self, parameters, replacement):
        """The names in one definition that aren't its parameters, or None if it isn't harmless by itself."""
        tokens = TOKEN.findall(replacement)
        parameters = parameter_names(parameters)
        words = [token for token in tokens if is_word(token)]
        is_type = words and all(word in self.types for word in words) and not any(token[0].isdigit() for token in tokens)
        if is_type or "##" in replacement or not TELLING.isdisjoint(tokens) or takes_address(tokens, parameters):
            return None
        return {token for i, token in enumerate(tokens) if is_name(token) and token not in parameters
            and tokens[i - 1:i] not in (["."], ["->"])}


def parameter_names(parameters):
    return frozenset(IDENTIFIER.findall(parameters or "")) | {"__VA_ARGS__"}


def takes_address(tokens, parameters):
    """Whether the address of a parameter is taken, or a member of a null pointer, which is an offsetof."""
    for i, token in enumerate(tokens):
        if tokens[i:i + 3] == ["0", ")", "->"]:
            return True
        is_operator = i and (tokens[i - 1] in CLOSING or is_word(tokens[i - 1]) and tokens[i - 1] not in KEYWORDS or tokens[i - 1][0].isdigit())
        if token == "&" and not is_operator:
            operand = i + 1
            while tokens[operand:operand + 1] == ["("]:
                operand += 1
            if tokens[operand:operand + 1] and tokens[operand] in parameters:
                return True
    return False


class Count(str):
    """What stands for the value of such a macro. variables: those in its arguments, on which it rests."""

    def __new__(cls, text, variables):
        count = super().__new__(cls, text)
        count.variables = variables
        return count
