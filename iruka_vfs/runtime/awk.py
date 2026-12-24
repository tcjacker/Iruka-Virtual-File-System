"""awk for the virtual shell: a small interpreter that can only compute and print.

It covers the language models write in one-liners: patterns and ranges, BEGIN/END, variables,
arrays, arithmetic, if/while/do/for, print/printf and the string and number functions. Left out
on purpose, each refused by name: anything that would reach outside the program (``print > file``,
``| cmd``, ``getline``, ``system``), functions of its own, and changing ``RS``.

A pure function over text like the ones in ``text_tools``: no filesystem, no workspace. It runs
under the workspace lock, so a program cannot run on or grow without end: loops look at the
search time budget, and no string and no output may pass ``VFS_MAX_FILE_BYTES``.
"""
from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

from iruka_vfs import constants
from iruka_vfs.limits import WorkspaceLimitError, check_search_deadline, check_search_pattern
from iruka_vfs.runtime.char_classes import expand_char_classes
from iruka_vfs.runtime.text_tools import ToolUsageError

AWK_HELP = (
    "Supported: awk [-F sep] [-v name=value] 'pattern {action} ...' [file...] with BEGIN/END, $N, $NF, NR, FNR, NF, "
    "FILENAME, FS, OFS, ORS, variables, arrays, if/else, for, while, print, printf, and length, substr, index, split, "
    "sub, gsub, match, sprintf, tolower, toupper, int, sqrt, exp, log, sin, cos, atan2. Not supported: output to a file "
    "or command inside the program, getline, system, own functions, RS."
)

_FUNCTIONS = {  # name -> (fewest, most) arguments
    "length": (0, 1), "substr": (2, 3), "index": (2, 2), "split": (2, 3), "sub": (2, 3), "gsub": (2, 3),
    "match": (2, 2), "sprintf": (1, 99), "tolower": (1, 1), "toupper": (1, 1), "int": (1, 1), "sqrt": (1, 1),
    "exp": (1, 1), "log": (1, 1), "sin": (1, 1), "cos": (1, 1), "atan2": (2, 2),
}
_KEYWORDS = {"BEGIN", "END", "if", "else", "while", "for", "do", "break", "continue", "next", "exit", "delete", "in", "print", "printf"}
_REFUSED = {
    "getline": "getline is not supported: give the files as arguments",
    "system": "system() is not supported: a program cannot run commands",
    "function": "own functions are not supported",
    "func": "own functions are not supported",
    "close": "close() is not supported",
    "nextfile": "nextfile is not supported",
    "rand": "rand() is not supported",
    "srand": "srand() is not supported",
    "gensub": "gensub() is not supported: use gsub()",
    "asort": "asort() is not supported: pipe the output to sort",
    "asorti": "asorti() is not supported: pipe the output to sort",
    "strftime": "strftime() is not supported",
    "systime": "systime() is not supported",
    "ENVIRON": "ENVIRON is not supported: use -v name=value",
}
_NUMBER = re.compile(r"\s*[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_TOKEN = re.compile(
    r"""(?P<number>(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)|(?P<name>[A-Za-z_]\w*)|(?P<string>"(?:[^"\\\n]|\\[\s\S])*")"""
    r"""|(?P<op>\*\*=|\*\*|\+\+|--|&&|\|\||[-+*/%^=!<>]=|!~|[-+*/%^=!<>~?:,;(){}\[\]$|])"""
)
_REGEX = re.compile(r"/((?:[^/\\\[\n]|\\.|\[\^?\]?(?:\[:\w+:\]|\\.|[^\]\\\n])*\]|\[)*)/")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "/": "/", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}
_FORMAT = re.compile(r"%(?:%|([-+ #0]*)(\*|\d+)?(?:\.(\*|\d+)?)?([a-zA-Z]))")


class _Input(str):
    """Text that came from the input: compared as a number when it looks like one."""


class _Unset(str):
    """A variable never assigned: both "" and 0."""


_UNSET = _Unset("")


class _Next(Exception):
    pass


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _Exit(Exception):
    pass


@dataclass(frozen=True)
class AwkResult:
    text: str
    exit_code: int


def _error(message: str) -> ToolUsageError:
    return ToolUsageError(f"{message}. {AWK_HELP}")


# --- program text to tokens ------------------------------------------------------------


def _unescape(text: str) -> str:
    def one(found: re.Match[str]) -> str:
        if found.group(1):
            return chr(int(found.group(1), 8))
        following = found.group(2)
        return "" if following == "\n" else _ESCAPES.get(following, "\\" + following)

    return re.sub(r"\\(?:([0-7]{1,3})|([\s\S]))", one, text)


def _tokens(source: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    index = 0
    while index < len(source):
        char = source[index]
        if char in " \t\r":
            index += 1
        elif source.startswith("\\\n", index):
            index += 2
        elif char == "#":
            while index < len(source) and source[index] != "\n":
                index += 1
        elif char == "\n":
            out.append(("op", "\n"))
            index += 1
        else:
            kind, text = out[-1] if out else ("", "")
            operand = kind in ("number", "string", "regex") or (kind == "name" and text not in _KEYWORDS) or text in (")", "]", "$", "++", "--")
            if char == "/" and not operand:
                found = _REGEX.match(source, index)
                if not found:
                    raise _error("unterminated /regex/")
                out.append(("regex", found.group(1).replace("\\/", "/")))
            else:
                found = _TOKEN.match(source, index)
                if not found:
                    raise _error(f"unsupported awk syntax near {source[index:index + 30]!r}")
                name = found.lastgroup or ""
                text = found.group()
                if text in _REFUSED and name == "name":
                    raise _error(_REFUSED[text])
                out.append((name, _unescape(text[1:-1]) if name == "string" else text))
                if name == "name" and source.startswith("(", found.end()):
                    out[-1] = ("call", text) if text in _FUNCTIONS else out[-1]
                    if out[-1][0] == "name" and text not in _KEYWORDS:
                        raise _error(f"unknown function {text}()")
                elif name == "name" and text in _FUNCTIONS:
                    out[-1] = ("call", text)
            index = found.end()
    out.append(("end", ""))
    return out


# --- tokens to a tree of tuples ----------------------------------------------------------


class _Parser:
    def __init__(self, source: str) -> None:
        self.tokens = _tokens(source)
        self.at = 0
        self.loops = 0
        self.plain_greater = True  # False inside `print ...`, where > would be a redirect
        self.allow_in = True

    def peek(self, *texts: str) -> bool:
        kind, text = self.tokens[self.at]
        return kind in ("op", "name") and text in texts

    def take(self, *texts: str) -> bool:
        if self.peek(*texts):
            self.at += 1
            return True
        return False

    def need(self, text: str) -> None:
        if not self.take(text):
            found = self.tokens[self.at][1] or "the end of the program"
            raise _error(f"unsupported awk syntax: expected {text!r}, found {found!r}")

    def newlines(self) -> None:
        while self.take("\n"):
            pass

    def separators(self) -> None:
        while self.take("\n", ";"):
            pass

    def program(self) -> list[tuple]:
        rules: list[tuple] = []
        self.separators()
        while self.tokens[self.at][0] != "end":
            if self.peek("BEGIN", "END"):
                kind = self.tokens[self.at][1]
                self.at += 1
                rules.append((kind, None, None, self.block()))
            else:
                first = last = None
                if not self.peek("{"):
                    first = self.expression()
                    if self.take(","):
                        self.newlines()
                        last = self.expression()
                rules.append(("line", first, last, self.block() if self.peek("{") else ("print", [])))
            if self.tokens[self.at][0] != "end" and not self.peek("\n", ";", "{") and self.tokens[self.at - 1] != ("op", "}"):
                raise _error(f"unsupported awk syntax near {self.tokens[self.at][1]!r}")
            self.separators()
        if not rules:
            raise _error("empty awk program")
        return rules

    def block(self) -> tuple:
        self.need("{")
        body: list[tuple] = []
        self.separators()
        while not self.take("}"):
            if self.tokens[self.at][0] == "end":
                raise _error("missing } in the awk program")
            body.append(self.statement())
            self.separators()
        return ("block", body)

    def end_statement(self) -> None:
        if self.peek("}") or self.tokens[self.at][0] == "end":
            return
        if self.peek(">", "|"):
            raise _error("output to a file or command inside the program is not supported: put > or | after the awk command")
        if not self.take(";", "\n"):
            raise _error(f"unsupported awk syntax near {self.tokens[self.at][1]!r}")

    def body(self) -> tuple:
        self.newlines()
        return ("block", []) if self.take(";") else self.statement()

    def loop_body(self) -> tuple:
        self.loops += 1
        body = self.body()
        self.loops -= 1
        return body

    def statement(self) -> tuple:
        if self.peek("{"):
            return self.block()
        if self.take("if"):
            self.need("(")
            condition = self.expression()
            self.need(")")
            then = self.body()
            back = self.at
            self.separators()
            if self.take("else"):
                return ("if", condition, then, self.body())
            self.at = back
            return ("if", condition, then, None)
        if self.take("while"):
            self.need("(")
            condition = self.expression()
            self.need(")")
            return ("while", condition, self.loop_body())
        if self.take("do"):
            body = self.loop_body()
            self.separators()
            self.need("while")
            self.need("(")
            condition = self.expression()
            self.need(")")
            self.end_statement()
            return ("do", condition, body)
        if self.take("for"):
            return self.for_loop()
        statement = self.simple()
        self.end_statement()
        return statement

    def for_loop(self) -> tuple:
        self.need("(")
        ahead = self.tokens[self.at : self.at + 4]
        if [kind for kind, _ in ahead[:3]] == ["name"] * 3 and ahead[1][1] == "in" and ahead[3] == ("op", ")"):
            self.at += 4
            return ("forin", ahead[0][1], ahead[2][1], self.loop_body())
        start = None if self.peek(";") else self.simple()
        self.need(";")
        self.newlines()
        condition = None if self.peek(";") else self.expression()
        self.need(";")
        self.newlines()
        step = None if self.peek(")") else self.simple()
        self.need(")")
        return ("for", start, condition, step, self.loop_body())

    def simple(self) -> tuple:
        if self.peek("break", "continue"):
            if not self.loops:
                raise _error(f"{self.tokens[self.at][1]} outside a loop")
            self.at += 1
            return (self.tokens[self.at - 1][1],)
        if self.take("next"):
            return ("next",)
        if self.take("exit"):
            return ("exit", None if self.at_end() else self.expression())
        if self.take("delete"):
            name = self.name()
            if not self.take("["):
                return ("clear", name)
            return ("delete", name, self.subscript())
        if self.peek("print", "printf"):
            kind = self.tokens[self.at][1]
            self.at += 1
            items = self.print_items()
            if kind == "printf" and not items:
                raise _error("printf needs a format")
            return (kind, items)
        return ("expression", self.expression())

    def at_end(self) -> bool:
        return self.tokens[self.at][0] == "end" or self.peek(";", "\n", "}")

    def print_items(self) -> list[tuple]:
        if self.at_end() or self.peek(">", "|"):
            return []
        if self.peek("("):  # print (a, b) - unless the parenthesis only starts an expression
            back = self.at
            self.at += 1
            items = self.list(")")
            if self.at_end() or self.peek(">", "|"):
                return items
            self.at = back
        self.plain_greater = False
        try:
            items = [self.expression()]
            while self.take(","):
                self.newlines()
                items.append(self.expression())
        finally:
            self.plain_greater = True
        return items

    def list(self, closing: str) -> list[tuple]:
        saved, self.plain_greater = self.plain_greater, True
        items: list[tuple] = []
        self.newlines()
        while not self.take(closing):
            items.append(self.expression())
            self.newlines()
            if not self.peek(closing):
                self.need(",")
                self.newlines()
        self.plain_greater = saved
        return items

    def name(self) -> str:
        kind, text = self.tokens[self.at]
        if kind != "name" or text in _KEYWORDS:
            raise _error(f"unsupported awk syntax near {text!r}")
        self.at += 1
        return text

    def subscript(self) -> list[tuple]:
        items = self.list("]")
        if not items:
            raise _error("an array needs an index")
        return items

    def expression(self) -> tuple:
        left = self.either()
        if self.take("?"):
            self.newlines()
            yes = self.expression()
            self.newlines()
            self.need(":")
            self.newlines()
            return ("?", left, yes, self.expression())
        if self.peek("=", "+=", "-=", "*=", "/=", "%=", "^=", "**="):
            operator = self.tokens[self.at][1]
            if left[0] not in ("variable", "field", "element"):
                raise _error(f"cannot assign with {operator} here")
            self.at += 1
            self.newlines()
            return ("assign", operator[:-1].replace("**", "^"), left, self.expression())
        return left

    def either(self) -> tuple:
        left = self.both()
        while self.take("||"):
            self.newlines()
            left = ("||", left, self.both())
        return left

    def both(self) -> tuple:
        left = self.member()
        while self.take("&&"):
            self.newlines()
            left = ("&&", left, self.member())
        return left

    def member(self) -> tuple:
        left = self.matching()
        while self.take("in"):
            left = ("in", [left], self.name())
        return left

    def matching(self) -> tuple:
        left = self.comparison()
        while self.peek("~", "!~"):
            operator = self.tokens[self.at][1]
            self.at += 1
            left = (operator, left, self.comparison())
        return left

    def comparison(self) -> tuple:
        left = self.joined()
        if self.peek("<", "<=", "==", "!=", ">=") or (self.plain_greater and self.peek(">")):
            operator = self.tokens[self.at][1]
            self.at += 1
            return ("compare", operator, left, self.joined())
        return left

    def joined(self) -> tuple:
        left = self.sum()
        while True:
            kind, text = self.tokens[self.at]
            if kind in ("number", "string", "call", "regex") or (kind == "name" and text not in _KEYWORDS) or self.peek("$", "(", "++", "--"):
                left = ("join", left, self.sum())
            else:
                return left

    def sum(self) -> tuple:
        left = self.product()
        while self.peek("+", "-"):
            self.at += 1
            left = ("math", self.tokens[self.at - 1][1], left, self.product())
        return left

    def product(self) -> tuple:
        left = self.unary()
        while self.peek("*", "/", "%"):
            self.at += 1
            left = ("math", self.tokens[self.at - 1][1], left, self.unary())
        return left

    def unary(self) -> tuple:
        if self.take("!"):
            operand = self.unary()
            if self.peek("~", "!~"):  # ! $1 ~ /x/ reads as !($1 ~ /x/)
                self.at += 1
                operand = (self.tokens[self.at - 1][1], operand, self.comparison())
            return ("not", operand)
        if self.take("-"):
            return ("minus", self.unary())
        if self.take("+"):
            return ("plus", self.unary())
        return self.power()

    def power(self) -> tuple:
        base = self.postfix()
        if self.take("^", "**"):
            if self.take("-"):
                return ("math", "^", base, ("minus", self.power()))
            return ("math", "^", base, self.power())
        return base

    def postfix(self) -> tuple:
        value = self.primary()
        if value[0] in ("variable", "field", "element") and self.peek("++", "--"):
            self.at += 1
            return ("after", self.tokens[self.at - 1][1], value)
        return value

    def primary(self) -> tuple:
        kind, text = self.tokens[self.at]
        if kind == "number":
            self.at += 1
            return ("constant", float(text))
        if kind == "string":
            self.at += 1
            return ("constant", text)
        if kind == "regex":
            self.at += 1
            return ("regex", text)
        if kind == "call":
            self.at += 1
            fewest, most = _FUNCTIONS[text]
            arguments = self.list(")") if self.take("(") else []
            if not fewest <= len(arguments) <= most:
                raise _error(f"{text}() has the wrong number of arguments")
            return ("call", text, arguments)
        if self.take("$"):
            if self.peek("++", "--"):
                return ("field", self.primary())
            if self.take("-"):
                return ("field", ("minus", self.primary()))
            return ("field", self.primary())
        if self.peek("++", "--"):
            self.at += 1
            target = self.primary()
            if target[0] not in ("variable", "field", "element"):
                raise _error(f"cannot use {text} here")
            return ("before", text, target)
        if self.take("("):
            items = self.list(")")
            if len(items) > 1 and self.take("in"):
                return ("in", items, self.name())
            if len(items) != 1:
                raise _error("unsupported awk syntax: a list in parentheses")
            return ("group", items[0])
        name = self.name()
        if self.take("["):
            return ("element", name, self.subscript())
        return ("variable", name)


# --- values --------------------------------------------------------------------------------


def _number(value) -> float:
    if isinstance(value, float):
        return value
    found = _NUMBER.match(value)
    return float(found.group()) if found else 0.0


def _numeric(value) -> bool:
    """Whether a comparison treats the value as a number."""
    if isinstance(value, (float, _Unset)):
        return True
    return isinstance(value, _Input) and bool(value.strip()) and bool(re.fullmatch(_NUMBER.pattern + r"\s*", value))


def _text(value) -> str:
    if not isinstance(value, float):
        return str(value)
    if math.isfinite(value) and value == int(value) and abs(value) < 1e16:
        return str(int(value))
    return "%.6g" % value


def _true(value) -> bool:
    return _number(value) != 0 if _numeric(value) else value != ""


@lru_cache(maxsize=256)
def _regex(source: str) -> re.Pattern[str]:
    try:
        pattern = expand_char_classes(source)
        check_search_pattern(pattern)
        return re.compile(pattern)
    except WorkspaceLimitError:
        raise
    except (re.error, ValueError) as exc:
        raise ToolUsageError(f"invalid regular expression {source!r}: {exc}") from None


def _math(operator: str, left: float, right: float) -> float:
    try:
        if operator == "+":
            return left + right
        if operator == "-":
            return left - right
        if operator == "*":
            return left * right
        if operator == "/":
            return left / right
        if operator == "%":
            return math.fmod(left, right)
        result = left**right
        return result if isinstance(result, float) else math.nan
    except ZeroDivisionError:
        raise ToolUsageError("division by zero") from None
    except OverflowError:
        return math.inf
    except ValueError:
        return math.nan


def _split(text: str, separator: str) -> list[str]:
    if text == "":
        return []
    if separator == " ":
        return text.split()
    if separator == "":
        return list(text)
    return text.split(separator) if len(separator) == 1 else _regex(separator).split(text) if not _regex(separator).groups else _cut(text, separator)


def _cut(text: str, separator: str) -> list[str]:
    parts, last = [], 0  # re.split would add what the groups matched
    for found in _regex(separator).finditer(text):
        if found.end() > found.start():
            parts.append(text[last : found.start()])
            last = found.end()
    return [*parts, text[last:]]


def _bounded(text: str) -> str:
    limit = int(constants.VFS_MAX_FILE_BYTES)
    if limit > 0 and len(text) > limit:
        raise WorkspaceLimitError(f"awk stopped: a text grew past {limit} characters (VFS_MAX_FILE_BYTES)")
    return text


def _format(template: str, values: list) -> str:
    rest = iter(values)

    def one(found: re.Match[str]) -> str:
        flags, width, precision, kind = found.groups()
        if kind is None:
            return "%"
        width = str(int(_number(next(rest, 0.0)))) if width == "*" else width or ""
        if precision == "*":
            precision = str(int(_number(next(rest, 0.0))))
        elif precision is None and "." in found.group():
            precision = "0"
        if len(width) > 6 or len(precision or "") > 3:
            raise ToolUsageError(f"the width in {found.group()} is too large")
        if width.startswith("-"):
            flags, width = flags + "-", width[1:]
        spec = f"%{flags}{width}" + (f".{precision}" if precision is not None and not precision.startswith("-") else "")
        value = next(rest, _UNSET)
        if kind == "s":
            return (spec + "s") % _text(value)
        if kind == "c":
            char = chr(int(value)) if isinstance(value, float) and 0 <= value < 0x110000 else _text(value)[:1]
            return f"%{flags.replace('0', '')}{width}s" % char
        number = _number(value)
        if kind in "diouxX":
            if not math.isfinite(number):
                return f"%{flags.replace('0', '')}{width}s" % _text(number)
            return (spec + ("d" if kind in "iu" else kind)) % int(number)
        if kind in "eEfFgG":
            return (spec + kind) % number
        raise ToolUsageError(f"unsupported printf format {found.group()}")

    return _bounded(_FORMAT.sub(one, template))


# --- the tree to Python functions, and the run --------------------------------------------


class _Machine:
    def __init__(self, separator: str, assigned: dict[str, str]) -> None:
        self.variables: dict[str, object] = {
            "FS": separator, "OFS": " ", "ORS": "\n", "SUBSEP": "\x1c", "NR": 0.0, "FNR": 0.0, "FILENAME": "",
            "RSTART": 0.0, "RLENGTH": -1.0,
        }
        for name, value in assigned.items():
            self.variables[name] = _Input(value)
        self.arrays: dict[str, dict[str, object]] = {}
        self.line = ""
        self.fields: list[str] = []
        self.out: list[str] = []
        self.written = 0
        self.steps = 0
        self.exit_code = 0

    def tick(self) -> None:
        self.steps += 1
        if self.steps % 512 == 0:
            check_search_deadline()

    def write(self, text: str) -> None:
        self.written += len(text)
        limit = int(constants.VFS_MAX_FILE_BYTES)
        if 0 < limit < self.written:
            raise WorkspaceLimitError(f"awk stopped: its output grew past {limit} characters (VFS_MAX_FILE_BYTES)")
        self.out.append(text)

    # fields

    def read_line(self, line: str) -> None:
        self.line = line
        self.fields = _split(line, _text(self.variables["FS"]))

    def get_field(self, number: int):
        if number < 0:
            raise ToolUsageError(f"there is no field ${number}")
        if number == 0:
            return _Input(self.line)
        return _Input(self.fields[number - 1]) if number <= len(self.fields) else _UNSET

    def resize(self, count: int) -> None:
        if not 0 <= count <= 100_000:
            raise ToolUsageError(f"a line cannot have {count} fields")
        del self.fields[count:]
        self.fields.extend([""] * (count - len(self.fields)))

    def set_field(self, number: int, value) -> None:
        if number == 0:
            self.read_line(_text(value))
            return
        if number < 0:
            raise ToolUsageError(f"there is no field ${number}")
        if number > len(self.fields):
            self.resize(number)
        self.fields[number - 1] = _text(value)
        self.join_fields()

    def join_fields(self) -> None:
        self.line = _bounded(_text(self.variables["OFS"]).join(self.fields))

    # variables

    def array(self, name: str) -> dict[str, object]:
        if name in self.variables or name in ("NF",):
            raise ToolUsageError(f"{name} is used both as a variable and as an array")
        return self.arrays.setdefault(name, {})

    def get_variable(self, name: str):
        if name == "NF":
            return float(len(self.fields))
        if name in self.arrays:
            raise ToolUsageError(f"{name} is an array: use {name}[key]")
        return self.variables.get(name, _UNSET)

    def set_variable(self, name: str, value) -> None:
        if name == "RS":
            raise _error("changing RS is not supported: a record is always one line")
        if name in self.arrays:
            raise ToolUsageError(f"{name} is an array: use {name}[key]")
        if name == "NF":
            self.resize(int(_number(value)))
            self.join_fields()
        else:
            self.variables[name] = value

    def key(self, items: list[Callable]) -> str:
        return _text(self.variables["SUBSEP"]).join(_text(item()) for item in items)

    # expressions

    def compile(self, node: tuple) -> Callable:
        return getattr(self, f"_e_{_NODE_NAMES.get(node[0], node[0])}")(*node[1:])

    def compile_all(self, nodes: list[tuple]) -> list[Callable]:
        return [self.compile(node) for node in nodes]

    def _e_constant(self, value):
        return lambda: value

    def _e_group(self, node):
        return self.compile(node)

    def _e_regex(self, source):
        search = _regex(source).search
        return lambda: 1.0 if search(self.line) else 0.0

    def _e_variable(self, name):
        return lambda: self.get_variable(name)

    def _e_field(self, node):
        number = self.compile(node)
        return lambda: self.get_field(int(_number(number())))

    def _e_element(self, name, items):
        keys = self.compile_all(items)
        return lambda: self.array(name).setdefault(self.key(keys), _UNSET)

    def reference(self, node: tuple) -> Callable[[], tuple[Callable, Callable]]:
        """A function that works out where the target is, once, and returns its getter and setter."""
        kind = node[0]
        if kind == "variable":
            pair = (lambda: self.get_variable(node[1]), lambda value: self.set_variable(node[1], value))
            return lambda: pair
        if kind == "field":
            number = self.compile(node[1])

            def field_pair():
                position = int(_number(number()))
                return (lambda: self.get_field(position)), (lambda value: self.set_field(position, value))

            return field_pair
        if kind != "element":
            raise _error("cannot assign to this expression")
        keys = self.compile_all(node[2])

        def element_pair():
            key, array = self.key(keys), self.array(node[1])
            return (lambda: array.get(key, _UNSET)), (lambda value: array.__setitem__(key, value))

        return element_pair

    def _e_assign(self, operator, target, node):
        where, value = self.reference(target), self.compile(node)

        def run():
            new = value()
            get, put = where()
            if operator:
                new = _math(operator, _number(get()), _number(new))
            elif isinstance(new, _Unset):
                new = _UNSET
            put(new)
            return new

        return run

    def step(self, operator, target, before):
        where, amount = self.reference(target), 1.0 if operator == "++" else -1.0

        def run():
            get, put = where()
            old = _number(get())
            put(old + amount)
            return old + amount if before else old

        return run

    def _e_before(self, operator, target):
        return self.step(operator, target, True)

    def _e_after(self, operator, target):
        return self.step(operator, target, False)

    def _e_ternary(self, condition, yes, no):
        condition, yes, no = self.compile(condition), self.compile(yes), self.compile(no)
        return lambda: yes() if _true(condition()) else no()

    def _e_or(self, left, right):
        left, right = self.compile(left), self.compile(right)
        return lambda: 1.0 if _true(left()) or _true(right()) else 0.0

    def _e_and(self, left, right):
        left, right = self.compile(left), self.compile(right)
        return lambda: 1.0 if _true(left()) and _true(right()) else 0.0

    def _e_not(self, node):
        value = self.compile(node)
        return lambda: 0.0 if _true(value()) else 1.0

    def _e_minus(self, node):
        value = self.compile(node)
        return lambda: 0.0 - _number(value())

    def _e_plus(self, node):
        value = self.compile(node)
        return lambda: _number(value())

    def _e_in(self, items, name):
        keys = self.compile_all(items)
        return lambda: 1.0 if self.key(keys) in self.array(name) else 0.0

    def pattern(self, node: tuple) -> Callable[[], re.Pattern[str]]:
        if node[0] == "regex":
            compiled = _regex(node[1])
            return lambda: compiled
        value = self.compile(node)
        return lambda: _regex(_text(value()))

    def _e_match(self, left, right):
        value, pattern = self.compile(left), self.pattern(right)
        return lambda: 1.0 if pattern().search(_text(value())) else 0.0

    def _e_nomatch(self, left, right):
        hit = self._e_match(left, right)
        return lambda: 1.0 - hit()

    def _e_compare(self, operator, left, right):
        left, right = self.compile(left), self.compile(right)

        def run():
            one, two = left(), right()
            if _numeric(one) and _numeric(two):
                one, two = _number(one), _number(two)
            else:
                one, two = _text(one), _text(two)
            if operator == "==":
                result = one == two
            elif operator == "!=":
                result = one != two
            elif operator == "<":
                result = one < two
            elif operator == "<=":
                result = one <= two
            else:
                result = one > two if operator == ">" else one >= two
            return 1.0 if result else 0.0

        return run

    def _e_join(self, left, right):
        left, right = self.compile(left), self.compile(right)

        def run():
            first = _text(left())
            return _bounded(first + _text(right()))

        return run

    def _e_math(self, operator, left, right):
        left, right = self.compile(left), self.compile(right)

        def run():
            first = _number(left())
            return _math(operator, first, _number(right()))

        return run

    # functions

    def _e_call(self, name, arguments):
        if name in ("sub", "gsub"):
            return self.substitute(arguments, everywhere=name == "gsub")
        if name == "split":
            return self.split_call(arguments)
        if name == "match":
            return self.match_call(arguments)
        if name == "length":
            if not arguments:
                return lambda: float(len(self.line))
            if arguments[0][0] == "variable":
                known = arguments[0][1]
                return lambda: float(len(self.arrays[known]) if known in self.arrays else len(_text(self.get_variable(known))))
        given = self.compile_all(arguments)
        if name == "sprintf":
            return lambda: (lambda values: _format(_text(values[0]), values[1:]))([item() for item in given])
        function = _PLAIN_FUNCTIONS[name]
        return lambda: function(*[item() for item in given])

    def split_call(self, arguments):
        text = self.compile(arguments[0])
        if arguments[1][0] != "variable":
            raise _error("the second argument of split() must be an array")
        name = arguments[1][1]
        if len(arguments) < 3:
            separate = lambda value: _split(value, _text(self.variables["FS"]))  # noqa: E731
        elif arguments[2][0] == "regex":
            source = arguments[2][1]
            separate = lambda value: _cut(value, source) if value else []  # noqa: E731
        else:
            separator = self.compile(arguments[2])
            separate = lambda value: _split(value, _text(separator()))  # noqa: E731

        def run():
            parts = separate(_text(text()))
            array = self.array(name)
            array.clear()
            array.update((str(number), _Input(part)) for number, part in enumerate(parts, start=1))
            return float(len(parts))

        return run

    def match_call(self, arguments):
        text, pattern = self.compile(arguments[0]), self.pattern(arguments[1])

        def run():
            found = pattern().search(_text(text()))
            self.variables["RSTART"] = float(found.start() + 1) if found else 0.0
            self.variables["RLENGTH"] = float(found.end() - found.start()) if found else -1.0
            return self.variables["RSTART"]

        return run

    def substitute(self, arguments, *, everywhere: bool):
        pattern, replacement = self.pattern(arguments[0]), self.compile(arguments[1])
        where = self.reference(arguments[2] if len(arguments) > 2 else ("field", ("constant", 0.0)))

        def run():
            pieces = re.split(r"(\\\\|\\&|&)", _text(replacement()))

            def fill(found: re.Match[str]) -> str:
                return "".join(found.group() if piece == "&" else "&" if piece == "\\&" else "\\" if piece == "\\\\" else piece for piece in pieces)

            get, put = where()
            text, count = pattern().subn(fill, _text(get()), count=0 if everywhere else 1)
            if count:
                put(_bounded(text))
            return float(count)

        return run

    # statements

    def statement(self, node: tuple) -> Callable[[], None]:
        return getattr(self, f"_s_{node[0]}")(*node[1:])

    def _s_block(self, nodes):
        steps = [self.statement(node) for node in nodes]

        def run():
            for step in steps:
                step()

        return run

    def _s_expression(self, node):
        return self.compile(node)

    def _s_print(self, nodes):
        items = self.compile_all(nodes)

        def run():
            text = _text(self.variables["OFS"]).join([_text(item()) for item in items]) if items else self.line
            self.write(text + _text(self.variables["ORS"]))

        return run

    def _s_printf(self, nodes):
        items = self.compile_all(nodes)

        def run():
            values = [item() for item in items]
            self.write(_format(_text(values[0]), values[1:]))

        return run

    def _s_if(self, condition, then, other):
        condition, then = self.compile(condition), self.statement(then)
        other = self.statement(other) if other else lambda: None
        return lambda: then() if _true(condition()) else other()

    def loop(self, condition: Callable[[], bool], body: Callable, step: Callable | None = None, *, first: bool = False):
        def run():
            skip = first
            while skip or condition():
                skip = False
                self.tick()
                try:
                    body()
                except _Break:
                    return
                except _Continue:
                    pass
                if step:
                    step()

        return run

    def _s_while(self, condition, body):
        condition = self.compile(condition)
        return self.loop(lambda: _true(condition()), self.statement(body))

    def _s_do(self, condition, body):
        condition = self.compile(condition)
        return self.loop(lambda: _true(condition()), self.statement(body), first=True)

    def _s_for(self, start, condition, step, body):
        begin = self.statement(start) if start else lambda: None
        test = self.compile(condition) if condition else lambda: 1.0
        run = self.loop(lambda: _true(test()), self.statement(body), self.statement(step) if step else None)

        def both():
            begin()
            run()

        return both

    def _s_forin(self, name, array, body):
        inner = self.statement(body)

        def run():
            for key in list(self.array(array)):
                self.tick()
                self.set_variable(name, _Input(key))
                try:
                    inner()
                except _Break:
                    return
                except _Continue:
                    pass

        return run

    def _s_delete(self, name, items):
        keys = self.compile_all(items)
        return lambda: self.array(name).pop(self.key(keys), None)

    def _s_clear(self, name):
        return lambda: self.array(name).clear()

    def raising(self, signal: type[Exception]):
        def run():
            raise signal

        return run

    def _s_break(self):
        return self.raising(_Break)

    def _s_continue(self):
        return self.raising(_Continue)

    def _s_next(self):
        return self.raising(_Next)

    def _s_exit(self, node):
        value = self.compile(node) if node else None

        def run():
            if value:
                self.exit_code = int(_number(value())) & 255
            raise _Exit

        return run

    # the run

    def run(self, rules: list[tuple], inputs: list[tuple[str, str]]) -> AwkResult:
        actions: dict[str, list[Callable]] = {"BEGIN": [], "END": [], "line": []}
        for kind, first, last, body in rules:
            action = self.statement(body)
            actions[kind].append(self.guarded(first, last, action) if kind == "line" else action)
        try:
            for action in actions["BEGIN"]:
                action()
            if actions["line"] or actions["END"]:
                self.read_all(inputs, actions["line"])
        except _Exit:
            pass
        try:
            for action in actions["END"]:
                action()
        except _Exit:
            pass
        return AwkResult("".join(self.out), self.exit_code)

    def guarded(self, first, last, action):
        if first is None:
            return action
        starts = self.compile(first)
        if last is None:
            return lambda: action() if _true(starts()) else None
        ends, inside = self.compile(last), False

        def run():
            nonlocal inside
            if not inside and not _true(starts()):
                return
            inside = not _true(ends())
            action()

        return run

    def read_all(self, inputs: list[tuple[str, str]], actions: list[Callable]) -> None:
        for name, text in inputs:
            self.variables["FILENAME"] = name
            self.variables["FNR"] = 0.0
            lines = text.split("\n")
            if lines[-1] == "":
                lines.pop()
            for line in lines:
                self.tick()
                self.variables["NR"] = _number(self.variables["NR"]) + 1
                self.variables["FNR"] = _number(self.variables["FNR"]) + 1
                self.read_line(line)
                try:
                    for action in actions:
                        action()
                except _Next:
                    pass


_NODE_NAMES = {"?": "ternary", "||": "or", "&&": "and", "~": "match", "!~": "nomatch"}


def _substr(value, start, length=None) -> str:
    text, begin = _text(value), _number(start)
    stop = math.inf if length is None else begin + _number(length)
    if math.isnan(begin) or math.isnan(stop):
        return ""
    first = max(1, round(begin)) if math.isfinite(begin) else (1 if begin < 0 else len(text) + 1)
    end = len(text) + 1 if stop == math.inf else round(stop) if math.isfinite(stop) else 1
    return text[first - 1 : max(first, end) - 1]


def _float_function(function: Callable[..., float]) -> Callable[..., float]:
    def run(*values) -> float:
        try:
            return float(function(*[_number(value) for value in values]))
        except OverflowError:
            return math.inf
        except ValueError:
            return -math.inf if function is math.log and _number(values[0]) == 0 else math.nan

    return run


_PLAIN_FUNCTIONS: dict[str, Callable] = {
    "length": lambda value: float(len(_text(value))),
    "substr": _substr,
    "index": lambda text, part: float(_text(text).find(_text(part)) + 1),
    "tolower": lambda value: _text(value).lower(),
    "toupper": lambda value: _text(value).upper(),
    "int": lambda value: float(int(_number(value))) if math.isfinite(_number(value)) else _number(value),
    "sqrt": _float_function(math.sqrt),
    "exp": _float_function(math.exp),
    "log": _float_function(math.log),
    "sin": _float_function(math.sin),
    "cos": _float_function(math.cos),
    "atan2": _float_function(math.atan2),
}


def run_awk(
    program: str, inputs: list[tuple[str, str]], *, separator: str | None = None, variables: dict[str, str] | None = None
) -> AwkResult:
    """Run ``program`` over ``inputs``, pairs of file name and text."""
    try:
        rules = _Parser(program).program()
        chosen = " " if separator is None else "\t" if separator == "t" else _unescape(separator)
        assigned: dict[str, str] = {}
        for name, value in (variables or {}).items():
            if name in ("RS", "NF"):
                raise _error(f"-v {name}=... is not supported")
            assigned[name] = _unescape(value)
        return _Machine(chosen, assigned).run(rules, inputs)
    except RecursionError:
        raise ToolUsageError("the awk program is nested too deeply") from None
