"""#if expressions whose names aren't all known. What can't be known has the value None."""

import re
from gcc import expand as expand_with_gcc
from source import IDENTIFIER

EXPRESSION_TOKEN = re.compile(r"""\s*(\d[\w.]*|[A-Za-z_]\w*|'(?:\\.|[^'\\])+'|"(?:\\.|[^"\\])*"|&&|\|\||==|!=|<=|>=|<<|>>|\#\#|\.\.\.|\S)""", re.A)
INTEGER = re.compile(r"(0[xX][0-9a-fA-F]+|\d+)([uUlL]*)", re.A)
PRECEDENCE = {"||": 1, "&&": 2, "|": 3, "^": 4, "&": 5, "==": 6, "!=": 6, "<": 7, ">": 7, "<=": 7, ">=": 7, "<<": 8, ">>": 8,
    "+": 9, "-": 9, "*": 10, "/": 10, "%": 10}
UNARY = {"-": lambda a: -a, "~": lambda a: ~a, "+": lambda a: a}
COMPARISONS = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b, "<": lambda a, b: a < b, ">": lambda a, b: a > b,
    "<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b}
ARITHMETIC = {"|": lambda a, b: a | b, "^": lambda a, b: a ^ b, "&": lambda a, b: a & b, "+": lambda a, b: a + b,
    "-": lambda a, b: a - b, "*": lambda a, b: a * b, "/": lambda a, b: divide(a, b), "%": lambda a, b: a - b * divide(a, b)}
TOKENS_LIMIT = 10000
MODULUS = 1 << 64
# asking about files, which is left to nobody
FILE_OPERATORS = re.compile(r"__has_(?:include|embed)\w*")


class Number(int):
    """An intmax_t or a uintmax_t, which wrap around."""
    is_unsigned = False

    def __new__(cls, value, is_unsigned=False):
        value %= MODULUS
        number = super().__new__(cls, value if is_unsigned or value < MODULUS // 2 else value - MODULUS)
        number.is_unsigned = is_unsigned
        return number


def divide(a, b):
    return abs(a) // abs(b) * (1 if (a < 0) == (b < 0) else -1)


def tokenize(text):
    return EXPRESSION_TOKEN.findall(text)


class Expansion:
    """The tokens of an expression after macro expansion. Names that are left aren't known. looked_up: name -> its definition, or False
    if it has none. is_exact: whether this could be done here; gcc has to do the rest."""

    def __init__(self, tokens, macros):
        self.macros, self.looked_up, self.is_exact = macros, {}, True
        self.tokens = [token for token, _ in self.expand([(token, frozenset()) for token in tokens])]

    def look_up(self, name):
        self.looked_up[name] = self.macros.get(name, False)
        return self.looked_up[name]

    def expand(self, tokens):
        """tokens: (token, the macros it comes from, which aren't expanded in it again), as in the standard's algorithm"""
        done, rest, steps = [], tokens[::-1], 0
        while rest:
            steps += 1
            if steps > TOKENS_LIMIT:
                raise ValueError("too long")
            token, hidden = rest.pop()
            if token == "defined":
                done.append((self.is_defined(rest), hidden))
                self.is_exact &= not hidden
                continue
            if not IDENTIFIER.fullmatch(token):
                done.append((token, hidden))
                continue
            macro = self.look_up(token)
            if macro is False:
                done.append((token, hidden))
            elif macro is None or token in hidden or macro[0] is not None and (not rest or rest[-1][0] != "("):
                done.append(("0", hidden))
            else:
                rest += self.replace(token, macro, hidden, rest)[::-1]
        return done

    def is_defined(self, rest):
        in_parentheses = rest and rest[-1][0] == "("
        operand = [rest.pop()[0] for _ in range(min(3 if in_parentheses else 1, len(rest)))]
        name = operand[1] if len(operand) == 3 and operand[2] == ")" else operand[0] if len(operand) == 1 else ""
        if not IDENTIFIER.fullmatch(name):
            raise ValueError("bad defined")
        macro = self.look_up(name)
        return "defined " + name if macro is False else str(int(macro is not None))

    def replace(self, name, macro, hidden, rest):
        parameters, replacement = macro
        tokens = tokenize(replacement)
        if parameters is None:
            hidden = hidden | {name}
            return [(token, hidden) for token in tokens]
        names = [parameter.strip() for parameter in parameters.split(",")] if parameters.strip() else []
        arguments, end_hidden = take_arguments(rest)
        if "#" in tokens or "##" in tokens or "..." in parameters or len(arguments) != max(len(names), 1):
            self.is_exact = False
        given = dict(zip(names, map(self.expand, arguments)))
        hidden = hidden & end_hidden | {name}
        return [(token, before | hidden) for part in tokens for token, before in given.get(part, [(part, frozenset())])]


def take_arguments(rest):
    """Takes the arguments of a call from the reversed tokens. Returns them and what is hidden in the last parenthesis."""
    rest.pop()
    arguments, depth = [[]], 0
    while rest:
        token, hidden = rest.pop()
        if token == ")" and depth == 0:
            return arguments, hidden
        depth += {"(": 1, ")": -1}.get(token, 0)
        if token == "," and depth == 0:
            arguments.append([])
        else:
            arguments[-1].append((token, hidden))
    raise ValueError("no closing parenthesis")


class Parser:
    """Turns the tokens of an expression into nested tuples: ("number", 1), ("name", N), ("defined", N), ("call", N, its arguments' text),
    ("unary", operator, a), ("binary", operator, a, b), ("?", condition, a, b)."""

    def __init__(self, tokens):
        self.tokens, self.at = tokens + [""], 0

    def next(self):
        return self.tokens[self.at]

    def take(self, wanted=None):
        token = self.next()
        if wanted is not None and token != wanted or not token and wanted != "":
            raise ValueError("unexpected " + token)
        self.at += 1
        return token

    def parse(self):
        tree = self.conditional()
        self.take("")
        return tree

    def conditional(self):
        condition = self.binary(1)
        if self.next() != "?":
            return condition
        self.take()
        first = self.conditional()
        self.take(":")
        return "?", condition, first, self.conditional()

    def binary(self, lowest):
        tree = self.unary()
        while PRECEDENCE.get(self.next(), 0) >= lowest:
            operator = self.take()
            tree = "binary", operator, tree, self.binary(PRECEDENCE[operator] + 1)
        return tree

    def unary(self):
        token = self.take()
        if token == "!" or token in UNARY:
            return "unary", token, self.unary()
        if token == "(":
            tree = self.conditional()
            self.take(")")
            return tree
        if token[0].isdigit():
            return "number", integer(token)
        if token[0] == "'" and len(token) == 3:
            return "number", Number(ord(token[1]))
        if token.startswith("defined "):
            return "defined", token[len("defined "):]
        if not IDENTIFIER.fullmatch(token):
            raise ValueError("unexpected " + token)
        return ("call", token, self.arguments()) if self.next() == "(" else ("name", token)

    def arguments(self):
        start, depth = self.at, 0
        while True:
            depth += {"(": 1, ")": -1}.get(self.take(), 0)
            if depth == 0:
                return " ".join(self.tokens[start:self.at])


def integer(token):
    digits = INTEGER.fullmatch(token)
    if not digits:
        raise ValueError(token)
    base = 16 if digits[1][:2] in ("0x", "0X") else 8 if digits[1][0] == "0" else 10
    value = int(digits[1], base)
    return Number(value, "u" in digits[2].lower() or value >= MODULUS // 2)


def text_of(tree):
    """The same for expressions that are spelled the same but for spaces and parentheses. Facts about them have it as their key."""
    kind = tree[0]
    if kind == "defined":
        return "defined " + tree[1]
    if kind == "call":
        return "%s %s" % tree[1:]
    if kind == "unary":
        return "%s %s" % (tree[1], text_of(tree[2]))
    if kind == "binary":
        return "( %s %s %s )" % (text_of(tree[2]), tree[1], text_of(tree[3]))
    if kind == "?":
        return "( %s ? %s : %s )" % tuple(map(text_of, tree[1:]))
    return str(tree[1])


def without_not(tree, outcome):
    """The same statement about an expression that doesn't begin with a !"""
    while tree[:2] == ("unary", "!"):
        tree, outcome = tree[2], not outcome
    return tree, outcome


def implied(tree, outcome):
    """What the outcome of an #if says about its parts, as (text, outcome)."""
    tree, outcome = without_not(tree, outcome)
    yield text_of(tree), outcome
    if tree[:2] == ("binary", "&&" if outcome else "||"):
        yield from implied(tree[2], outcome)
        yield from implied(tree[3], outcome)
    elif tree[0] == "name" and outcome:
        yield "defined " + tree[1], True
    elif tree[0] == "defined" and not outcome:
        yield tree[1], False


class Facts:
    """The outcomes of expressions with names that aren't known. Each rests on some decisions, which are a frozenset of texts.
    An outcome is None if what the debug info shows contradicts itself."""

    def __init__(self, outcomes=()):
        self.outcomes = dict(outcomes)

    def add_shown(self, tree, outcome):
        """What the debug info shows."""
        for text, shown in implied(tree, outcome):
            if self.outcomes.setdefault(text, (shown, frozenset()))[0] != shown:
                self.outcomes[text] = None, frozenset()

    def add_decision(self, tree, outcome):
        for text, decided in implied(tree, outcome):
            if self.outcomes.get(text, (None,))[0] is None:
                self.outcomes[text] = decided, frozenset([text_of(tree)])


class Evaluation:
    """The value of a tree by some facts. decisions: those that it rests on. As a guess, names that aren't known are undefined."""

    def __init__(self, tree, facts, is_guess=False):
        self.facts, self.is_guess, self.decisions = facts.outcomes, is_guess, set()
        try:
            self.outcome = self.truth(tree)
        except (ArithmeticError, RecursionError):
            self.outcome = False if is_guess else None

    def fact(self, text):
        if text not in self.facts:
            return None
        outcome, decisions = self.facts[text]
        self.decisions |= decisions
        return outcome

    def truth(self, tree):
        """True, False or None"""
        if tree[0] == "number":
            return tree[1] != 0
        known = self.fact(text_of(tree))
        if known is not None:
            return known
        if tree[:2] == ("unary", "!"):
            outcome = self.truth(tree[2])
            return None if outcome is None else not outcome
        if tree[0] == "binary" and tree[1] in ("&&", "||"):
            decides = tree[1] == "||"
            outcomes = [self.truth(part) for part in tree[2:]]
            return decides if decides in outcomes else None if None in outcomes else not decides
        if tree[0] == "defined":
            return False if self.is_guess else None
        value = self.number(tree)
        return None if value is None else value != 0

    def number(self, tree):
        """A Number or None"""
        kind = tree[0]
        if kind == "number":
            return tree[1]
        if kind == "defined" or tree[:2] == ("unary", "!") or tree[1] in ("&&", "||"):
            outcome = self.truth(tree)
            return None if outcome is None else Number(outcome)
        if kind in ("name", "call"):
            is_zero = self.fact(text_of(tree)) is False or self.is_guess
            return Number(0) if is_zero else None
        if kind == "unary":
            value = self.number(tree[2])
            return None if value is None else Number(UNARY[tree[1]](int(value)), value.is_unsigned)
        if kind == "?":
            condition, values = self.truth(tree[1]), [self.number(part) for part in tree[2:]]
            if condition is None or None in values:
                return None
            return Number(values[0 if condition else 1], values[0].is_unsigned or values[1].is_unsigned)
        return self.binary(tree[1], self.number(tree[2]), self.number(tree[3]))

    def binary(self, operator, a, b):
        if a is None or b is None:
            return None
        if operator in ("<<", ">>"):
            shift = int(b) if operator == "<<" else -int(b)
            shifted = int(a) << min(shift, 64) if shift >= 0 else int(a) >> min(-shift, 64)
            return Number(shifted, a.is_unsigned)
        is_unsigned = a.is_unsigned or b.is_unsigned
        a, b = int(Number(a, is_unsigned)), int(Number(b, is_unsigned))
        if operator in COMPARISONS:
            return Number(COMPARISONS[operator](a, b))
        return Number(ARITHMETIC[operator](a, b), is_unsigned)


class Expressions:
    """Parses the #if expressions of a unit, and remembers the trees for the macro definitions that they were made with."""

    def __init__(self, language):
        self.language, self.trees = language, {}

    def tree(self, text, macros):
        """(the expression's tree after macro expansion, the names that it depends on). An expression that isn't one is a name itself."""
        known = self.trees.setdefault(text, [])
        for looked_up, tree in known:
            if all(macros.get(name, False) == macro for name, macro in looked_up.items()):
                return tree, looked_up
        looked_up, tree = self.make_tree(text, macros)
        known.append((looked_up, tree))
        return tree, looked_up

    def make_tree(self, text, macros):
        looked_up = {}
        try:
            expansion = Expansion(tokenize(text), macros)
            looked_up = expansion.looked_up
            if not expansion.is_exact:
                looked_up, tokens = self.ask_gcc(text, macros)
            else:
                tokens = expansion.tokens
            return looked_up, Parser(tokens).parse()
        except (ValueError, RecursionError):
            return looked_up or {name: macros.get(name, False) for name in IDENTIFIER.findall(text)}, ("name", " ".join(tokenize(text)))

    def ask_gcc(self, text, macros):
        """Has gcc expand the macros. The operands of defined aren't expanded, so they get numbers for names."""
        if FILE_OPERATORS.search(text):
            raise ValueError("asks about a file")
        operands = []
        def number(m):
            operands.append(m[1] or m[2])
            return " __operand_%d__ " % (len(operands) - 1)
        text = re.sub(r"\bdefined\s*(?:\(\s*([A-Za-z_]\w*)\s*\)|([A-Za-z_]\w*))", number, text, flags=re.A)
        looked_up, todo = {name: macros.get(name, False) for name in operands}, IDENTIFIER.findall(text)
        while todo:
            name = todo.pop()
            if name not in looked_up or name in operands:
                looked_up[name] = macros.get(name, False)
                if looked_up[name]:
                    todo += [other for other in IDENTIFIER.findall(looked_up[name][1]) if other not in looked_up]
        if any(macro and (FILE_OPERATORS.search(macro[1]) or re.search(r"\bdefined\b", macro[1])) for macro in looked_up.values()):
            raise ValueError("defined comes from a macro")
        used = {name: macro for name, macro in looked_up.items() if macro is not False}
        tokens = []
        for token in tokenize(expand_with_gcc(text, 1, used, [], self.language)):
            operand = re.fullmatch(r"__operand_(\d+)__", token)
            name = operands[int(operand[1])] if operand else token
            macro = macros.get(name, False) if IDENTIFIER.fullmatch(name) else False
            looked_up.setdefault(name, macro)
            if operand:
                tokens.append("defined " + name if macro is False else str(int(macro is not None)))
            else:
                tokens.append(token if macro is False else "0")
        return looked_up, tokens
