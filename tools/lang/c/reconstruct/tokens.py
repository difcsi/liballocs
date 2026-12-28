"""C as a list of tokens, without parsing it: what a statement declares, and what it may change."""

import re

KEYWORDS = frozenset("""auto break case char const continue default do double else enum extern float for goto if inline int
    long register restrict return short signed sizeof static struct switch typedef union unsigned void volatile while
    typeof __typeof __typeof__ __extension__ __attribute__ __attribute asm __asm__ __asm _Alignof __alignof__ __alignof
    _Alignas _Static_assert _Generic _Bool _Complex __complex__ _Noreturn _Thread_local __thread _Atomic __inline
    __inline__ __const __const__ __volatile__ __volatile __restrict __restrict__ __signed__ __signed __label__ __real__
    __imag__ __int128 __float128 __func__ __FUNCTION__ __PRETTY_FUNCTION__ __auto_type _Float32
    _Float64 _Float128 _Float32x _Float64x""".split())
TYPE_KEYWORDS = frozenset("""auto char const double enum extern float inline int long register restrict short signed static struct
    typedef union unsigned void volatile typeof __typeof __typeof__ __extension__ _Bool _Complex __complex__ _Atomic
    __inline __inline__ __const __const__ __volatile__ __volatile __restrict __restrict__ __signed__ __signed __int128
    __float128 _Thread_local __thread __auto_type _Float32 _Float64 _Float128 _Float32x _Float64x""".split())
TYPEOF_OR_ATTRIBUTE = "typeof", "__typeof", "__typeof__", "__attribute__", "__attribute"
ASM_KEYWORDS = "asm", "__asm__", "__asm"
HEADS = "if", "while", "for", "switch"
SIZEOF_KEYWORDS = frozenset(("sizeof", "_Alignof", "__alignof__", "__alignof"))
TAG_KEYWORDS = "struct", "union", "enum"

TOKEN = re.compile(r"""(?:L|u8|u|U)?"(?:\\.|[^"\\])*"|[LuU]?'(?:\\.|[^'\\])*'|\.?\d(?:[eEpP][+-]|[\w.])*|[A-Za-z_]\w*|\.\.\.
    |->|\+\+|--|<<=|>>=|<<|>>|[-+*/%&|^=!<>]=|&&|\|\||\S""", re.X | re.S | re.A)
MEMBER_OR_NUMBER_OR_LITERAL = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|(\.|->)\s*[A-Za-z_]\w*|\b\d\w*', re.A)
OPENING, CLOSING = frozenset("([{"), frozenset(")]}")
ASSIGNMENTS = frozenset(("=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>="))
STATEMENT_ENDS = frozenset(";{}")
SEPARATORS = (STATEMENT_ENDS, STATEMENT_ENDS | {","}, STATEMENT_ENDS | {",", "&&", "||", "?", ":"},
    STATEMENT_ENDS | {",", "&&", "||", "?", ":", "==", "!=", "<", ">", "<=", ">="})


def is_word(token):
    return token[:1].isalpha() or token[:1] == "_"


def is_name(token):
    return is_word(token) and token not in KEYWORDS and token[-1] not in "\"'"


def closing(tokens, i):
    """The index after the bracket that closes the one at i."""
    depth = 0
    for j in range(i, len(tokens)):
        depth += (tokens[j] in OPENING) - (tokens[j] in CLOSING)
        if depth == 0:
            return j + 1
    return len(tokens)


def opening(tokens, i):
    """The index of the bracket that the one at i closes."""
    depth = 0
    for j in range(i, -1, -1):
        depth += (tokens[j] in CLOSING) - (tokens[j] in OPENING)
        if depth == 0:
            return j
    return 0


def after_unit(tokens, i):
    """The index after the token at i, or after what is in its brackets."""
    return closing(tokens, i) if tokens[i] in OPENING else i + 1


def end_of_statement(tokens, i):
    while i < len(tokens) and tokens[i] not in (";", "}"):
        i = after_unit(tokens, i)
    return i


def declared_names(tokens):
    """The names that this statement declares, if it is a declaration."""
    if not is_declaration(tokens):
        return []
    names, i, is_expected = [], 0, True
    while i < len(tokens):
        token, after = tokens[i], tokens[i + 1] if i + 1 < len(tokens) else ""
        end = after_unit(tokens, i)
        if token == "(" and tokens[i - 1:i] and tokens[i - 1] in TYPEOF_OR_ATTRIBUTE:
            pass
        elif token == "(" and is_expected and after == "*":     # T (*name) (...)
            names += [t for t in tokens[i:end] if is_name(t)][:1]
            is_expected = False
        elif is_name(token) and i and is_expected and after in ("=", ";", ",", "[", "("):
            names.append(token)
            is_expected = False
        elif token == ",":
            is_expected = True
        i = end
    return names


def is_declaration(tokens):
    if not tokens or tokens[0] in TYPE_KEYWORDS:
        return bool(tokens)
    if not is_name(tokens[0]) or len(tokens) < 2:
        return False
    if tokens[1] == "*":        # a declaration, or a product?
        return bool(re.match(r"\S+ (\* )+(const |__restrict )*[A-Za-z_]\w* [=;,\[]", " ".join(tokens[:12]) + " ", re.A))
    return is_name(tokens[1])


def assigned_names(tokens):
    """The names whose value this text may change."""
    names = []
    for i, token in enumerate(tokens):
        before = tokens[i - 1] if i else ""
        after = tokens[i + 1] if i + 1 < len(tokens) else ""
        if not is_name(token) or before in (".", "->"):
            continue
        is_address_taken = before == "&" and (i < 2 or tokens[i - 2] in OPENING
            or not (is_word(tokens[i - 2]) or tokens[i - 2] in CLOSING))
        if after in ASSIGNMENTS or after in ("++", "--") or before in ("++", "--") or is_address_taken:
            names.append(token)
    for i, token in enumerate(tokens):      # (x) = 1, as macros write it
        if (token in ASSIGNMENTS or token in ("++", "--")) and tokens[i - 1:i] == [")"]:
            names += variable_in(tokens[opening(tokens, i - 1):i])
        if token in ("++", "--") and tokens[i + 1:i + 2] == ["("]:
            names += variable_in(tokens[i + 1:closing(tokens, i + 1)])
    return list(dict.fromkeys(names))


def outputs_of_asm(tokens):
    """The names in the output operands of the asm statements in this text."""
    names = []
    for i, token in enumerate(tokens):
        if token not in ASM_KEYWORDS:
            continue
        while i < len(tokens) and tokens[i] != "(":
            i += 1
        section, end = 0, closing(tokens, i)
        i += 1
        while i < end and section < 2:
            after = after_unit(tokens, i)
            section += tokens[i] == ":"
            if section == 1 and tokens[i] == "(":
                names += [name for name in tokens[i:after] if is_name(name)]
            i = after
    return names


def touched_names(tokens):
    """The variables that this text may give another value as a whole."""
    return set(declared_names(tokens) + assigned_names(tokens) + outputs_of_asm(tokens))


def calls_in(tokens, start, end, typedefs):
    """For each call in this part, the name of the function, or None if it is called through a member, an element or an expression."""
    names = []
    for i in range(max(start, 1), min(end, len(tokens) - 1)):
        token = tokens[i]
        if tokens[i + 1] != "(":
            continue
        if is_name(token):
            names.append(None if tokens[i - 1] in (".", "->") else token)
        elif token == "]":
            names.append(None)
        elif token == ")":
            first = opening(tokens, i)
            is_cast = tokens[first + 1] in TYPE_KEYWORDS or tokens[first + 1] in typedefs
            before = tokens[first - 1] if first else ""
            if not is_cast and not (is_word(before) and not is_name(before)):
                names.append(None)
    return names


def calls_around(tokens, start, end):
    """For each call that this expression is an argument of as a whole, from the inside out: (start, end) of what is before its arguments."""
    found = []
    while start > 0:
        before, first = tokens[start - 1], start - 1
        if before == ")":       # of a cast
            start = opening(tokens, first)
            continue
        while first >= 0 and tokens[first] not in STATEMENT_ENDS and tokens[first] not in OPENING:
            first = (opening(tokens, first) if tokens[first] in CLOSING else first) - 1
        if before not in ("(", ",") or tokens[end:end + 1] not in ([")"], [","]) or first < 1 or tokens[first] != "(":
            break
        is_alone = first + 1 == start and tokens[end] == ")"
        start, end = first, closing(tokens, first)
        if is_name(tokens[start - 1]) or tokens[start - 1] in CLOSING and not is_cast(tokens, start - 1):
            start = start_of_callee(tokens, first)
            found.append((start, first + 1))
        elif not is_alone:
            break
    return found


def is_cast(tokens, last):
    """Whether the parentheses that end here seem to have a type in them."""
    inside = tokens[opening(tokens, last) + 1:last]
    return tokens[last] == ")" and bool(inside) and (inside[0] in TYPE_KEYWORDS or inside[-1] == "*")


def start_of_callee(tokens, i):
    """Where the expression begins that is called with the parentheses at i."""
    while i > 0:
        i -= 1
        if tokens[i] in CLOSING:
            i = opening(tokens, i)
            if not i or not (is_name(tokens[i - 1]) or tokens[i - 1] in CLOSING):
                break
        elif tokens[i - 1:i] in (["."], ["->"]):
            i -= 1
        else:
            break
    return i


def value_names(tokens):
    """The variables that the value of this text can be made from in a way that dumpallocs follows. It doesn't follow what a function
    returns, what is read through a pointer, an element or a member. A sizeof doesn't use its operand."""
    names, i = [], 0
    while i < len(tokens):
        after = tokens[i + 1] if i + 1 < len(tokens) else ""
        if tokens[i] in SIZEOF_KEYWORDS:
            i = end_of_operand(tokens, i + 1)
        elif is_name(tokens[i]) and after == "(" and not tokens[i].startswith("__builtin_") or tokens[i] == "[":
            i = closing(tokens, i + (after == "(" and tokens[i] != "["))
        else:
            if is_name(tokens[i]) and after not in (".", "->", "[") and (not i or tokens[i - 1] not in (".", "->")):
                names.append(tokens[i])
            i += 1
    return names


def variables_given(tokens, i):
    """The variables that a macro with its arguments in the parentheses at i can change: those that are an argument, or whose address is."""
    names, start, end = [], i + 1, closing(tokens, i) - 1
    while start <= end:
        after = start
        while after < end and tokens[after] != ",":
            after = after_unit(tokens, after)
        names += variable_in(tokens[start:after])
        start = after + 1
    return names


def variable_in(argument):
    while argument and (argument[0] == "&" or argument[0] == "("):
        end = after_unit(argument, 0)
        # a cast, or parentheses around it all
        argument = argument[end:] or argument[1:-1]
    return argument if len(argument) == 1 and is_name(argument[0]) else []


def sizeof_operands(tokens, keywords=SIZEOF_KEYWORDS):
    """(start, end) of the operand of each sizeof in this text, or of these other keywords"""
    return [(i + 1, end_of_operand(tokens, i + 1)) for i, token in enumerate(tokens) if token in keywords]


def end_of_operand(tokens, i):
    """The end of the operand of a sizeof, which begins at i."""
    while i < len(tokens) and tokens[i] in ("*", "&", "-", "+", "~", "!", "++", "--"):
        i += 1
    if i < len(tokens):
        i = after_unit(tokens, i)
    while i < len(tokens) and tokens[i] in ("[", ".", "->", "("):
        i = i + 2 if tokens[i] in (".", "->") else closing(tokens, i)
    return i


def names_declared_in(tokens):
    """The names that a function's body itself seems to declare. Too many is fine, as CIL reports the rest."""
    names = set()
    for i, token in enumerate(tokens):
        before = tokens[i - 1] if i else "{"
        if before in ("{", ";", "}", ":") or before == "(" and tokens[max(i - 2, 0):i - 1] == ["for"]:
            names.update(declared_names(tokens[i:end_of_statement(tokens, i)] + [";"]))
            if is_name(token) and tokens[i + 1:i + 2] == [":"]:
                names.add(token)
        if before in TAG_KEYWORDS + ("goto", "__label__") and is_name(token):
            names.add(token)
        if token == "enum" and "{" in tokens[i:i + 3]:
            start = tokens.index("{", i)
            names.update(t for t in tokens[start:closing(tokens, start)] if is_name(t))
    return names
