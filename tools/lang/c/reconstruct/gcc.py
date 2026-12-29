"""Running gcc: as a preprocessor of code whose macros are known, and to ask for the macros that it defines itself.

A definition is None if the macro is known to be undefined, and otherwise (parameters or None, replacement)."""

import functools, re, subprocess
from debuginfo import ENV
from source import COMMENT_OR_LITERAL

TOOL_TIME_LIMIT = 120       # seconds

DEFINE = re.compile(r"^#define (\w+)(?:\(([^)]*)\))? ?(.*)$", re.M | re.A)
STANDARD = re.compile(r"(?<!\S)-std=(?:c|gnu|iso9899:)\w+(?!\S)", re.A)
# the options that change which macros gcc defines
MACRO_OPTION = re.compile(r"""(?<!\S)-(?:O\w*|pthread|m[\w-]+(?:=[\w.+-]+)?|f(?:no-)?(?:pic|PIC|pie|PIE|openmp|openacc|gnu-tm|fast-math
    |finite-math-only|math-errno|signaling-nans|rounding-math|trapping-math|unsigned-char|signed-char|short-enums|short-wchar|exceptions
    |stack-protector[\w-]*|cf-protection(?:=\w+)?|sanitize=[\w,-]+|gnu89-inline|leading-underscore|strict-flex-arrays(?:=\w+)?))(?!\S)""", re.X | re.A)
GNU_PRODUCER = re.compile(r"GNU C(\d\w)? (\d+)\.(\d+)\.(\d+)", re.A)
# what another compiler says of itself is unknown, except for what follows from the target
TARGET_MACRO = re.compile(r"__(?:SIZEOF_|(?:U?INT|FLT|DBL|LDBL|SCHAR|SHRT|LONG|WCHAR|WINT|SIZE|PTRDIFF|CHAR|SIG|ELF|LP64|BYTE_ORDER|ORDER_|x86_64|amd64"
    r"|linux|unix|gnu_linux))\w*|_LP64|linux|unix")
STANDARD_HEADERS = "float", "limits", "stdarg", "stddef", "stdbool", "stdint", "stdalign", "stdnoreturn"
# what gcc could take for the start of a directive: # and its other spellings, also with a line continuation in them
DIRECTIVE_MARK = re.compile(r"#|%(?=(?:\\[ \t\f\v\r]*\n)*:)|\?(?=\?)")
LINE_MARKER = re.compile(r'# (\d+) "([^"]*)"')
FUNCTION_FILE, END_FILE = "function", "end"


def run(text, options):
    """The caller sees to it that the text has no #include."""
    result = subprocess.run(["gcc", *options, "-w", "-E", "-xc", "-"], input=text, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=ENV, encoding="utf-8", errors="replace", timeout=TOOL_TIME_LIMIT)
    if result.returncode < 0:
        raise subprocess.CalledProcessError(result.returncode, "gcc")
    return result


def preprocess(text, *options):
    output = run(text + '\n# 1 "%s"\n' % END_FILE, options).stdout
    if '# 1 "%s"' % END_FILE not in output:
        raise subprocess.SubprocessError("gcc -E didn't finish")
    return output


@functools.lru_cache(maxsize=None)
def compiler_macros(*options, text=""):
    """name -> definition"""
    macros = {m[1]: (m[2], m[3]) for m in DEFINE.finditer(run(text, (*options, "-dM")).stdout)}
    if not macros:
        raise subprocess.SubprocessError("gcc doesn't say which macros it defines")
    return macros


@functools.lru_cache(maxsize=None)
def takes(option):
    return run("", (option,)).returncode == 0


@functools.lru_cache(maxsize=None)
def language_option(producer):
    """The C standard that the unit was compiled for. gcc 10 has no name yet for the last ones."""
    named, compiler = STANDARD.search(producer), GNU_PRODUCER.match(producer)
    options = [named[0]] if named else ["-std=gnu" + compiler[1]] if compiler and compiler[1] else []
    options += [option.replace("23", "2x") for option in options]
    return next((option for option in options if takes(option)), "-std=gnu17")


@functools.lru_cache(maxsize=None)
def predefined_macros(producer):
    """The macros that the unit's compiler defined itself, as far as the debug info tells: those of the gcc here, with the options, the
    standard and the version of the unit. Of another compiler only a few are known."""
    compiler = GNU_PRODUCER.match(producer)
    language = language_option(producer)
    if not compiler:
        macros = {name: macro for name, macro in compiler_macros(language).items() if TARGET_MACRO.fullmatch(name)}
    else:
        macros = dict(compiler_macros(language, *(option for option in MACRO_OPTION.findall(producer) if takes(option))))
        macros.update(zip(("__GNUC__", "__GNUC_MINOR__", "__GNUC_PATCHLEVEL__"), ((None, number) for number in compiler.groups()[1:])))
        macros["__clang__"] = None
    macros.update(dict.fromkeys(("__cplusplus", "__ASSEMBLER__", "__OBJC__")))
    return macros


def standard_macros():
    """The macros of the headers that every C compiler has. They are for names that nothing else defines."""
    headers = "".join("#include <%s.h>\n" % name for name in STANDARD_HEADERS)
    own = compiler_macros("-ffreestanding")
    return {name: macro for name, macro in compiler_macros("-ffreestanding", text=headers).items() if name not in own}


@functools.lru_cache(maxsize=None)
def builtin_functions(names):
    """Those of these functions, as a frozenset, that gcc knows, and so may call without their being in the source, or the other way round."""
    lines = ["#if __has_builtin(__builtin_%s)\n%s\n#endif\n" % (name, name) for name in names]
    return names.intersection(preprocess("#ifndef __has_builtin\n#define __has_builtin(name) 1\n#endif\n" + "".join(lines)).split())


@functools.lru_cache(maxsize=None)
def built_ins(names):
    """Those of these functions, as a frozenset, that are the compiler's own, such as __atomic_load_n."""
    names = [name for name in names if name.startswith("__")]
    if not names:
        return frozenset()
    lines = ["#if __has_builtin(%s)\nis_%s\n#endif\n" % (name, name) for name in names]
    found = preprocess("#ifdef __has_builtin\n" + "".join(lines) + "#endif\n").split()
    return frozenset(name for name in names if "is_" + name in found)


def is_built_in(name):
    return name in built_ins(frozenset([name]))


def without_directives(code):
    """The code, changed so that gcc finds no directive in it, whatever it takes for a comment or a literal. Literals keep their value."""
    pieces, end = [], 0
    for literal in COMMENT_OR_LITERAL.finditer(code):
        if literal[0][0] != "/":
            pieces.append(DIRECTIVE_MARK.sub(" ", code[end:literal.start()]))
            pieces.append(DIRECTIVE_MARK.sub(lambda m: "\\%03o" % ord(m[0]), literal[0]))
            end = literal.end()
    return "".join(pieces) + DIRECTIVE_MARK.sub(" ", code[end:])


def directive(name, macro):
    if macro is None:
        return "#undef " + name
    parameters, replacement = macro
    # a backslash at the end would take in the next line
    return "#define %s%s %s" % (name, "" if parameters is None else "(%s)" % parameters, replacement.rstrip("\\ \t\f\v"))


def expand(code, first_line, macros, changes, option):
    """The code after preprocessing, with every token on the line it was on. changes: [(line, name, definition)] for the directives in it."""
    own = compiler_macros(option)
    lines = [directive(name, macro) for name, macro in macros.items() if own.get(name) != macro]
    # _Pragma can make gcc open a file
    lines += ["#undef _Pragma", "#define _Pragma(text)", '# %d "%s"' % (first_line, FUNCTION_FILE)]
    changed = {}
    for line, name, macro in changes:
        if name != "_Pragma":
            changed.setdefault(line, []).append(directive(name, macro))
    for number, line in enumerate(without_directives(code).split("\n"), first_line):
        lines.append(line)
        if number in changed:
            lines += changed[number] + ['# %d "%s"' % (number + 1, FUNCTION_FILE)]
    return lines_of_function(preprocess("\n".join(lines), option), first_line, code.count("\n") + 1)


def lines_of_function(output, first_line, count):
    found, is_function, number = {}, False, 0
    for line in output.split("\n"):
        marker = LINE_MARKER.match(line)
        if marker:
            is_function, number = marker[2] == FUNCTION_FILE, int(marker[1])
        elif is_function:
            if line.strip() and not line.startswith("#"):
                found[number] = found.get(number, "") + " " + line
            number += 1
    return "\n".join(found.get(number, "") for number in range(first_line, first_line + count))
