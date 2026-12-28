"""Changing a C function until CIL can parse it.

Whatever is replaced leaves its variables behind with unknown values. What is made up has the type __undeclared. An answer must not rest on
either: see Mender.is_size_known."""

import re
from debuginfo import allocation_functions, standard_types
from definitions import Count
from gcc import is_built_in
from tokens import CLOSING, HEADS, OPENING, SEPARATORS, SIZEOF_KEYWORDS, STATEMENT_ENDS, TAG_KEYWORDS, TYPE_KEYWORDS, TYPEOF_OR_ATTRIBUTE, \
    after_unit, assigned_names, closing, declared_names, end_of_statement, is_name, is_word, names_declared_in, opening, sizeof_operands, \
    touched_names, value_names, variables_given

UNDECLARED = "__undeclared"
UNKNOWN, UNKNOWN_FUNCTION = "(*__unknown ())", "__unknownf"
STAND_INS = [
    "enum __undeclared { __undeclared_0 = -1, __undeclared_1 = 1 };",
    "extern enum __undeclared *__unknown ();",
    "extern enum __undeclared __unknownf ();"]
SCALARS = "base_type", "pointer_type", "enumeration_type"
UNUSED_CASE = 7000001
# a bound that dumpallocs doesn't know
UNSURE_BOUND = re.compile(r"__ARR0_|\(array_type \[type = \(array_type")
LOOPS = frozenset(("for", "while", "do", "goto"))


class Piece:
    """A statement, or the head of one. It gets a line of its own, so that CIL's messages name it.

    kind: brace, word (else, do), head (if (...) and so on), loop (a macro that is one), case, label or statement.
    call: the index of the call in its tokens, or None. step: how much of it is replaced; 0 is nothing."""

    def __init__(self, kind, tokens, call):
        self.kind, self.tokens, self.call, self.step = kind, tokens, call, 0


def split_pieces(tokens, call, unknown_macros):
    """The Pieces of a function's body, given from its { to its }."""
    pieces, i = [], 0
    while i < len(tokens):
        kind, end = next_piece(tokens, i, unknown_macros)
        text = tokens[i:end]
        if kind == "statement" and text[-1:] != [";"]:
            text = text + [";"]
        pieces.append(Piece(kind, text, call - i if i <= call < end else None))
        i = end
    return pieces


def next_piece(tokens, i, unknown_macros):
    """(kind, end) of the piece that starts at i"""
    token, after = tokens[i], tokens[i + 1] if i + 1 < len(tokens) else ""
    if token in ("{", "}"):
        return "brace", i + 1
    if token in ("else", "do"):
        return "word", i + 1
    if token in HEADS and after == "(":
        end = closing(tokens, i + 1)
        return "head", end + (token == "while" and tokens[end:end + 1] == [";"])
    if token in ("case", "default"):
        return "case", end_of_case(tokens, i)
    if is_name(token) and after == ":":
        return "label", i + 2
    if is_name(token) and after == "(" and token in unknown_macros:
        end = closing(tokens, i + 1)
        following = tokens[end] if end < len(tokens) else "}"
        if following == "{":
            return "loop", end
        if following == "}" or is_word(following):
            return "statement", end
    end = end_of_statement(tokens, i)
    return "statement", end + (tokens[end:end + 1] == [";"])


def end_of_case(tokens, i):
    conditionals = 0
    for j in range(i + 1, len(tokens)):
        if tokens[j] == ":" and not conditionals:
            return j + 1
        conditionals += {"?": 1, ":": -1}.get(tokens[j], 0)
    return len(tokens)


def names_with_unsure_bounds(pieces):
    """The names that are declared with a stand-in for the bound of an array, or by way of such a name."""
    names, count = set(), -1
    while len(names) > count:
        count = len(names)
        for piece in pieces:
            brackets = [closing(piece.tokens, i) for i, token in enumerate(piece.tokens) if token == "["]
            starts = [i for i, token in enumerate(piece.tokens) if token == "["]
            in_bounds = {token for start, end in zip(starts, brackets) for token in piece.tokens[start:end]}
            if not in_bounds.isdisjoint((UNKNOWN, UNKNOWN_FUNCTION)) or not names.isdisjoint(piece.tokens):
                names.update(declared_names(piece.tokens))
    return names


def independent_parts(piece):
    """The parts of a statement, or of the head of a for, of which none uses the value of another."""
    tokens = piece.tokens[2:-1] if piece.kind == "head" and piece.tokens[0] == "for" else piece.tokens
    parts, start = [], 0
    while start < len(tokens):
        end = start
        while end < len(tokens) and tokens[end] not in (",", ";"):
            end = after_unit(tokens, end)
        parts.append(tokens[start:end + 1])
        start = end + 1
    return parts


def parts_with_call(piece):
    """Ever smaller parts of a statement that still have the call in them, down to the call itself, as (start, end)."""
    tokens, call = piece.tokens, piece.call
    names = declared_names(tokens) if piece.kind == "statement" else []
    brackets = []
    for i in range(call):
        if tokens[i] in OPENING:
            brackets.append(i)
        elif tokens[i] in CLOSING and brackets:
            brackets.pop()
    regions = [(i + 1, closing(tokens, i) - 1) for i in brackets]
    parts = {(call, closing(tokens, call + 1))}.union(regions)
    for start, end in [(0, len(tokens))] + regions:
        for separators in SEPARATORS:
            first, last = part_around(tokens, start, end, call, separators)
            parts.add((first, last))
            # T *p = call: the variable is declared before it, so that p = call is left
            parts.update((i - 1, last) for i in range(first + 1, call) if tokens[i] == "=" and tokens[i - 1] in names)
    parts = [part for part in parts if part[0] <= call < part[1] and part != (0, len(tokens))]
    return sorted(parts, key=lambda part: (part[0] - part[1], part))


def part_around(tokens, start, end, call, separators):
    first, last, i = start, end, start
    while i < end:
        after = after_unit(tokens, i)
        if tokens[i] in separators:
            if after <= call:
                first = after
            elif i > call:
                last = i
                break
        i = after
    return first + (tokens[first] == "return"), last


class StandIns:
    """The tokens of a function's body with stand-ins for what hangs on names that nothing declares.

    types: undeclared names that are used as types. macros: those that stand for more than an expression.
    given: the variables that undeclared macros may have changed. parameters: those of the function. definitions: the Definitions of the unit."""

    def __init__(self, unit, body, call, known_names, variables, parameters, open_names, definitions):
        self.parameters, self.measured = parameters, {i for start, end in sizeof_operands(body, SIZEOF_KEYWORDS.union(TYPEOF_OR_ATTRIBUTE))
            for i in range(start, end)}
        self.body, self.body_call, self.open_names, self.definitions = body, call, open_names, definitions
        self.is_count, self.variables = definitions.is_count, frozenset(variables) | names_declared_in(body)
        self.known_names = known_names | self.variables | set(allocation_functions())
        self.type_names = TYPE_KEYWORDS | set(unit.typedefs) | set(standard_types())
        self.tokens, self.call, self.types, self.macros, self.given = [], None, set(), set(), set()
        i = 0
        while i < len(body):
            if i == call:
                self.call = len(self.tokens)
            i = self.copy(i)

    def at(self, i):
        return self.body[i] if 0 <= i < len(self.body) else ""

    def has_call(self, start, end):
        return start <= self.body_call < end

    def is_known(self, i):
        token, before, after = self.at(i), self.at(i - 1), self.at(i + 1)
        is_operand_of_asm = before == "[" and after == "]" and self.at(i + 2)[-1:] == '"'
        is_open = token in self.open_names and token not in self.types
        return not is_name(token) or token in self.known_names and not is_open or token in self.types or token.startswith("__builtin_") \
            or before in (".", "->", "goto") + TAG_KEYWORDS or is_operand_of_asm \
            or after == "(" and not is_open and (is_built_in(token) or i not in self.measured and self.definitions.is_function(token))

    def copy(self, i):
        """Copies or replaces what starts at i. Returns where the rest starts."""
        token = self.at(i)
        if token in ("__builtin_offsetof", "__attribute__", "__attribute") and self.at(i + 1) == "(":
            end = closing(self.body, i + 1)
            if not self.has_call(i, end):
                self.tokens += self.body[i:end]
                return end
        if self.is_known(i):
            self.tokens.append(token)
            return i + 1
        if '"' in (self.at(i - 1)[-1:], self.at(i + 1)[-1:]):       # part of a string
            self.tokens.append('""')
            return i + 1
        if self.is_statement(i):
            self.given |= self.changed_by(i)
        elif self.is_count(token):
            return self.replace_value(i)
        if self.is_attribute(i):
            if is_name(self.at(i - 1)) and self.at(i - 2) != "*" and self.at(i - 2) not in self.type_names:
                self.given.add(self.at(i - 1))      # or it goes on with this value
            return i + 1
        if self.is_type(i):
            self.types.add(token)
            self.tokens.append(token)
            return i + 1
        return self.replace_value(i)

    def changed_by(self, i):
        """The variables that an undeclared name can change without getting them when it is a statement, or the head of one: every one,
        unless its definitions show which."""
        name, is_head = self.at(i), self.at(self.after_arguments(i)) not in (";", "}")
        changed = self.definitions.changed_by(name)
        return self.variables if changed is None or is_head and self.definitions.is_head(name) else self.variables & changed

    def after_arguments(self, i):
        return closing(self.body, i + 1) if self.at(i + 1) == "(" else i + 1

    def is_statement(self, i):
        """Whether it is used as a statement or as the head of one: with or without arguments, and nothing goes on with its value."""
        before, end = self.at(i - 1), self.after_arguments(i)
        is_start = before in ("{", ";", "}", "else", "do") or before == ")" and self.at(opening(self.body, i - 1) - 1) in HEADS \
            or before == ":" and self.ends_label(i - 1)
        after = self.at(end)
        if not is_start or self.is_in_parentheses(i) or not (after in (";", "{", "}", "(", "*", "++", "--") or is_word(after)):
            return False
        # T x = 1; T *x; and x is declared nowhere else
        name = self.after_stars(end)
        is_declaration = end == i + 1 and is_name(self.at(name)) and self.at(name + 1) in ("=", ";", ",", "[", "(", ")")
        return not is_declaration or self.count_declarations(self.at(name)) > 1

    def is_in_parentheses(self, i):
        """As in the head of a for, but not in a statement expression."""
        depth = 0
        for j in range(i - 1, -1, -1):
            depth += (self.at(j) in CLOSING) - (self.at(j) in OPENING)
            if depth < 0:
                return self.at(j) != "{"
        return False

    def ends_label(self, i):
        start = i
        while start > 0 and self.at(start - 1) not in STATEMENT_ENDS:
            start -= 1
        return start == i - 1 or self.at(start) in ("case", "default")

    def count_declarations(self, name):
        """How often a variable is declared, with an undeclared type or not. A parameter is declared before the body."""
        starts = [0] + [i + 1 for i, token in enumerate(self.body) if token in ("{", ";", "}")]
        in_body = sum(name in declared_names(self.body[start:end_of_statement(self.body, start)] + [";"]) for start in starts)
        return in_body + (name in self.parameters)

    def after_stars(self, i):
        while self.at(i) == "*":
            i += 1
        return i

    def is_attribute(self, i):
        """Whether it can only be a macro that stands for an attribute, a qualifier or nothing."""
        before, after = self.at(i - 1), self.at(i + 1)
        end = self.after_stars(i + 1)
        if before == "*" and self.at(end) == ")" and end > i + 1:
            return True
        if after == "(":
            return False
        is_before_type = after in self.type_names and (after in TYPE_KEYWORDS or is_word(self.at(i + 2)) or self.at(i + 2) == "*")
        is_after_name = is_name(before) and before not in self.type_names and self.at(i - 2) not in TAG_KEYWORDS + ("{", ";", "}")
        return is_before_type or is_after_name

    def is_type(self, i):
        before, end = self.at(i - 1), self.after_stars(i + 1)
        if self.at(i + 1) == "(":
            return False
        is_in_declaration = is_name(self.at(end)) and self.at(end + 1) in ("=", ";", ",", "[", ")") \
            and (before in ("{", ";", "}", "(", ",", ":") or before in TYPE_KEYWORDS)
        is_cast = before == "(" and self.at(end) == ")" and (end > i + 1 or is_name(self.at(end + 1)) and self.at(i - 2) != "sizeof")
        return is_in_declaration or is_cast

    def replace_value(self, i):
        """Replaces an expression that starts with the name, as far as it reaches without the call."""
        end, is_called = i + 1, False
        while self.at(end) in ("(", "[", ".", "->"):
            after = end + 2 if self.at(end) in (".", "->") else closing(self.body, end)
            if self.at(end) == "(" and end == i + 1:
                self.given.update(assigned_names(self.body[end:after]) if self.is_count(self.at(i)) else variables_given(self.body, end))
                if self.at(after) in ("{", "}", "") or is_word(self.at(after)):
                    self.macros.add(self.at(i))
                    self.tokens.append(self.at(i))
                    return i + 1
                is_called = self.has_call(end, after) or bool(assigned_names(self.body[end:after]))
            if is_called or self.has_call(end, after):
                break
            end = after
        if is_called:       # its arguments stay
            self.tokens.append(UNKNOWN_FUNCTION)
            return end
        self.drop_dereference()
        self.tokens.append(self.stand_in(i, end))
        return end

    def stand_in(self, start, end):
        """UNKNOWN for this part of the body, or a Count if it is a number, whatever its macros stand for."""
        used = self.body[start:end]
        unknown = [self.at(i) for i in range(start, end) if not self.is_known(i)]
        says_a_type = not SIZEOF_KEYWORDS.isdisjoint(used) or not self.type_names.isdisjoint(used)
        if says_a_type or assigned_names(used) or not all(map(self.is_count, unknown)):
            return UNKNOWN
        return Count(UNKNOWN, set(value_names(self.body[start + 1:end])))

    def drop_dereference(self):
        """What an unknown pointer points to is as unknown."""
        if len(self.tokens) > 1 and self.tokens[-1] == "*":
            before = self.tokens[-2]
            is_operand = before in CLOSING or is_word(before) and before != "return" or before[0].isdigit()
            if not is_operand:
                self.tokens.pop()


class Mender:
    """One reading of a function, changed until CIL accepts it. What is changed depends only on where CIL stops.

    callee: the function whose call is asked about."""

    def __init__(self, unit, function, header, body, call, line, known_names, definitions, open_names, touched):
        """body: its tokens, of which the one at index call is the callee. known_names: those that the declarations have.
        definitions: the Definitions of the unit. open_names: those that could be macros. touched: variables that
        something changes which isn't in the body."""
        self.unit, self.line, self.header, self.callee, self.is_alone = unit, line, header, body[call], False
        self.variables = unit.variables(function)
        parameters = {e.name for e in function.children if e.tag == "formal_parameter"}
        body = StandIns(unit, body, call, known_names, self.variables, parameters, open_names, definitions)
        self.types, self.given = body.types, body.given | touched
        self.pieces = split_pieces(self.rename_other_calls(body.tokens, body.call), body.call, body.macros)
        self.all_pieces = self.pieces
        self.declared = {}      # name -> declaration, for the variables that are declared at the start of the function

    def rename_other_calls(self, tokens, call):
        functions = allocation_functions()
        return ["__other_" + token if token in functions and i != call and tokens[max(i - 1, 0)] not in (".", "->") else token
            for i, token in enumerate(tokens)]

    def text(self, declarations):
        """(C for CIL, the line of the first piece)"""
        head = declarations + ["typedef enum %s %s;" % (UNDECLARED, name) for name in sorted(self.types)] + [self.header]
        pieces = [self.show(piece) for piece in self.pieces]
        if self.is_alone:
            pieces = ["{"] + pieces + ["}"]
        pieces[0] += " " + " ".join(declaration + ";" for declaration in self.declared.values())
        return "\n".join(head + pieces) + "\n", len(head) + 1 + self.is_alone

    def call_piece(self):
        return next(piece for piece in self.pieces if piece.call is not None)

    def is_known(self, type_):
        """Whether this type, which dumpallocs gave, rests on nothing that was replaced or that nothing declares: neither the size that the
        call gets, nor the bound of an array type.

        The order of the statements isn't followed, but what comes after the call matters only if the function can go back to it."""
        call_piece, pieces = self.call_piece(), self.all_pieces
        goes_back = any(piece.kind == "loop" or not LOOPS.isdisjoint(piece.tokens) for piece in pieces)
        if not goes_back:
            pieces = pieces[:pieces.index(call_piece) + 1]
        doubtful = self.given | {name for name in self.declared if name not in self.variables}
        sized = set()       # variables that a sizeof goes into, which isn't followed through a Count
        for piece in pieces:
            if piece.step or piece not in self.pieces:
                doubtful |= touched_names(piece.tokens)
        unsure_bounds = names_with_unsure_bounds(pieces)
        if unsure_bounds and UNSURE_BOUND.search(type_):
            return False
        parts, count = [part for piece in pieces for part in independent_parts(piece)], -1
        while len(doubtful) + len(sized) > count:
            count = len(doubtful) + len(sized)
            for tokens in parts:
                if not SIZEOF_KEYWORDS.isdisjoint(tokens) or not sized.isdisjoint(value_names(tokens)):
                    sized |= touched_names(tokens)
                if self.is_doubtful(tokens, doubtful.difference(declared_names(tokens)), sized, unsure_bounds):
                    doubtful |= touched_names(tokens)
        arguments = call_piece.tokens[call_piece.call + 1:closing(call_piece.tokens, call_piece.call + 1)]
        if self.callee == "realloc":
            arguments = arguments[end_of_first_argument(arguments):]
        return not self.is_doubtful(arguments, doubtful, sized, unsure_bounds)

    def is_doubtful(self, tokens, doubtful, sized, unsure_bounds):
        measured = {i for start, end in sizeof_operands(tokens) for i in range(start, end)}
        for i, token in enumerate(tokens):
            if i in measured and token in unsure_bounds:
                return True
            if isinstance(token, Count):
                if i in measured or not (doubtful | sized).isdisjoint(token.variables):
                    return True
            elif token in (UNKNOWN, UNKNOWN_FUNCTION) or token in self.types:
                return True
        return not doubtful.isdisjoint(value_names(tokens))

    def mend(self, errors, first_line):
        """Changes the pieces that these messages, as (line, text), are about. False if nothing can be changed."""
        is_changed = False
        for line, text in errors:
            unresolved = re.search(r"Cannot resolve variable (\w+)", text, re.A)
            name = unresolved and unresolved[1]
            if name and name not in self.declared and name not in ("__unknown", "__unknownf"):
                self.declared[name] = self.declaration(name)
                is_changed = True
                continue
            if name in self.declared and is_changed:
                continue
            is_syntax_error = "syntax error" in text
            i = min(line - first_line, len(self.pieces) - 1)
            if i < 0:
                break
            while i >= 0 and not self.replace_more(self.pieces[i]):
                # the parser may only notice at the next statement
                i = i - 1 if is_syntax_error else -1
            is_changed = is_changed or i >= 0
            if is_syntax_error:
                break
        return is_changed

    def replace_more(self, piece):
        """Goes one step further in replacing this piece. False if there is no step left."""
        if piece.kind in ("brace", "word", "label"):
            return False
        last = 2 if piece.call is None else len(parts_with_call(piece))
        if piece.step >= last:
            return False
        piece.step += 1
        return True

    def keep_only_call(self):
        """Leaves a function that has the call's statement and its variables, and nothing else."""
        piece = self.call_piece()
        declared = declared_names(piece.tokens)
        self.pieces, self.is_alone, self.header = [piece], True, "void __alone (void)"
        self.declared = {name: self.declaration(name) for name in dict.fromkeys(piece.tokens)
            if name in self.variables and name not in declared}
        piece.step = 0
        if piece.kind != "statement":
            self.replace_more(piece)

    def type_of(self, name):
        """A variable's type. If there are several of the name, that of the last one declared before the call."""
        found = sorted(self.variables[name], key=lambda variable: (variable[1] <= self.line, variable[1]))
        return found[-1][0]

    def declaration(self, name):
        return self.unit.declare(self.type_of(name), name) if name in self.variables else "enum %s %s" % (UNDECLARED, name)

    def show(self, piece):
        if piece.call is not None and piece.step:
            return self.show_call(piece)
        if piece.kind == "loop":
            return "while (%s)" % UNKNOWN
        if not piece.step:
            return " ".join(piece.tokens)
        if piece.kind == "head":
            return self.show_head(piece)
        if piece.kind == "case":
            return "case %d:" % (UNUSED_CASE + self.pieces.index(piece))
        if piece.tokens[0] == "return":
            return "return;"
        return piece.step == 1 and " ".join(self.leftovers(piece.tokens)) or ";"

    def show_call(self, piece):
        """The part of the piece with the call that is left."""
        tokens = piece.tokens
        start, end = parts_with_call(piece)[piece.step - 1]
        part = " ".join(tokens[start:end])
        if piece.kind == "head":
            return with_condition(tokens, "; %s; " % UNKNOWN if tokens[0] == "for" else "", part)
        if piece.kind != "statement":
            return part + ";"
        others = tokens if declared_names(tokens) else tokens[:start] + [";"] + tokens[end:]
        return "%s %s;" % (" ".join(self.leftovers(others)), part)

    def show_head(self, piece):
        tokens, is_first_step = piece.tokens, piece.step == 1
        changes = ["%s = %s" % (name, UNKNOWN) for name in assigned_names(tokens) if name in self.variables and is_first_step]
        if tokens[0] != "for":
            return with_condition(tokens, "", ", ".join(changes + [UNKNOWN]))
        own = declared_names(tokens[2:])[:1] if is_first_step else []
        start = "%s = %s" % (self.declaration(own[0]), UNKNOWN) if own and own[0] in self.variables else ", ".join(changes)
        return with_condition(tokens, "; %s; " % UNKNOWN, start)

    def leftovers(self, tokens):
        """What stays of text that had to go: its variables, and unknown values for those that it may have changed."""
        declared = declared_names(tokens)
        kept = [self.declaration(name) + ";" for name in declared]
        for name in dict.fromkeys(declared + assigned_names(tokens)):
            if name in self.variables:
                type_ = self.unit.bare_type(self.type_of(name))
                is_scalar = type_ is not None and type_.tag in SCALARS
            else:
                is_scalar = name in declared
            if is_scalar:
                kept.append("%s = %s;" % (name, UNKNOWN))
        return kept


def end_of_first_argument(arguments):
    """arguments: with their parentheses"""
    i = 1
    while i < len(arguments) - 1 and arguments[i] != ",":
        i = after_unit(arguments, i)
    return i


def with_condition(tokens, rest, condition):
    """The head of an if, while, for or switch with another condition. rest: what comes after it in the parentheses."""
    return "%s (%s%s)%s" % (tokens[0], condition, rest, " ;" if tokens[-1] == ";" else "")
