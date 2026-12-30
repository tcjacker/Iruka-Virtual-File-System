"""Parse find's tests and one final action before visiting any files."""
from __future__ import annotations

import fnmatch
import re
from collections.abc import Callable
from dataclasses import dataclass

from iruka_vfs.runtime.char_classes import expand_char_classes


@dataclass
class _Entry:
    path: str
    node_type: str
    is_empty: Callable[[], bool]
    action_reached: bool = False


_Test = Callable[[_Entry], bool]
_OR = {"-o", "-or"}
_AND = {"-a", "-and"}
_ACTIONS = {"-delete", "-print", "-print0", "-printf", "-exec"}


def _select(entry: _Entry) -> bool:
    entry.action_reached = True
    return True


def _glob_pattern(token: str, raw: str) -> str:
    """Translate only syntax fnmatch can represent, before any action can run.

    A pattern that silently matches nothing becomes a match for every file under !.
    """
    if "\\" in raw:
        if "[" in raw or re.search(r"\\(?![*?])", raw):
            raise ValueError(f"unsupported escape in {token} pattern {raw!r}. Use [*] or [?] for literal wildcards")
        return raw.replace(r"\*", "[*]").replace(r"\?", "[?]")
    if token == "-iname" and ("[:upper:]" in raw or "[:lower:]" in raw):
        raise ValueError("use -name for case-specific character classes")
    pattern = expand_char_classes(raw)
    # Simple ranges such as [0-9] work. fnmatch cannot interpret the regex
    # escapes some named classes expand to, or POSIX collating elements.
    if any(marker in pattern for marker in ("\\", "[:", "[^", "[[.", "[[=")):
        raise ValueError(f"unsupported character class in {token} pattern {raw!r}. Use ranges like [0-9] or [!a-z]")
    return pattern


class FindExpression:
    """Compile an expression with find's precedence: NOT, then AND, then OR.

    Each test runs only if the previous ones did not short-circuit it. The action
    is a test too: in `-name a -o -name b -delete` only b reaches the deletion.
    With no explicit action, print every entry for which the expression is true.
    """

    def __init__(self, args: list[str]) -> None:
        self._args = args
        self._index = 0
        self.target = "."
        self.max_depth: int | None = None
        self.min_depth = 0
        self.action: str | None = None
        self.printf_format: str | None = None
        self.exec_tokens: list[str] | None = None
        self.exec_batch = False
        self.name_patterns: list[str] = []
        self.type_filter: str | None = None
        self.sort_paths = False
        self._simple_filter = True
        if args and not args[0].startswith("-") and args[0] not in {"!", "(", ")"}:
            self.target = args[0]
            self._index += 1
        self._test = self._disjunction(0) if self._peek() is not None else None
        if self._peek() is not None:
            raise ValueError("unmatched ')'")
        if not self._simple_filter:
            self.type_filter = None  # no single type describes the expression

    def matches(self, path: str, node_type: str, is_empty: Callable[[], bool]) -> bool:
        if self._test is None:
            return True
        entry = _Entry(path, node_type, is_empty)
        result = self._test(entry)
        return entry.action_reached if self.action else result

    def _peek(self) -> str | None:
        return self._args[self._index] if self._index < len(self._args) else None

    def _take(self, error: str) -> str:
        token = self._peek()
        if token is None:
            raise ValueError(error)
        self._index += 1
        return token

    def _disjunction(self, depth: int) -> _Test:
        branches = [self._conjunction(depth)]
        while self._peek() in _OR:
            self._simple_filter = False
            self._index += 1
            branches.append(self._conjunction(depth))
        if len(branches) == 1:
            return branches[0]
        return lambda entry: any(test(entry) for test in branches)

    def _conjunction(self, depth: int) -> _Test:
        tests = [self._unary(depth)]
        while self._peek() not in (None, ")") and self._peek() not in _OR:
            if self._peek() in _AND:
                self._index += 1
            tests.append(self._unary(depth))
        if len(tests) == 1:
            return tests[0]
        return lambda entry: all(test(entry) for test in tests)

    def _unary(self, depth: int) -> _Test:
        negations = 0
        while self._peek() in {"!", "-not"}:
            self._index += 1
            negations += 1
        token = self._take("expected a test after the operator")
        if token == "(":
            if depth >= 64:
                raise ValueError("expression nested too deeply")
            test = self._disjunction(depth + 1)
            if self._take("missing ')'") != ")":
                raise ValueError("expected ')'")
        elif token == ")" or token in _AND or token in _OR:
            raise ValueError(f"expected a test before '{token}'")
        elif token in _ACTIONS:
            self._action(token)
            test = _select
        else:
            test = self._predicate(token)
        if negations:
            self._simple_filter = False
            if self.action:
                raise ValueError("an action cannot be negated")
        if negations % 2:
            return lambda entry: not test(entry)
        return test

    def _predicate(self, token: str) -> _Test:
        if token in {"-name", "-iname", "-path", "-wholename"}:
            raw = self._take(f"missing pattern after {token}")
            pattern = _glob_pattern(token, raw)
            self.sort_paths = True
            if token in {"-path", "-wholename"}:
                return lambda entry: fnmatch.fnmatchcase(entry.path, pattern)
            if token == "-name":
                self.name_patterns.append(raw)

            def match_name(entry: _Entry) -> bool:
                name = entry.path.rstrip("/").rsplit("/", 1)[-1] or "/"
                if token == "-iname":
                    return fnmatch.fnmatchcase(name.lower(), pattern.lower())
                return fnmatch.fnmatchcase(name, pattern)

            return match_name
        if token == "-empty":
            return lambda entry: entry.is_empty()
        if token == "-type":
            raw_type = self._take("missing type after -type")
            wanted = set(raw_type.split(","))
            if not wanted <= set("fdlpsbc"):
                raise ValueError(f"unsupported -type value: {raw_type}")
            # There are no links or devices in the VFS. Their tests are always false.
            types = {kind for code, kind in (("f", "file"), ("d", "dir")) if code in wanted}
            self.type_filter = next(iter(types)) if len(types) == 1 else None
            return lambda entry: entry.node_type in types
        if token in {"-mindepth", "-maxdepth"}:
            error = f"{token} needs a number"
            number = self._take(error)
            if not number.isdecimal():
                raise ValueError(error)
            if token == "-mindepth":
                self.min_depth = int(number)
            else:
                self.max_depth = int(number)
            return lambda entry: True  # depth options apply to the whole traversal
        if not token.startswith("-"):
            raise ValueError("only a single search root before the expression is supported")
        raise ValueError(f"unsupported option: {token}")

    def _action(self, token: str) -> None:
        self.action = token
        if token == "-printf":
            self.printf_format = self._take("missing format after -printf")
            for code in re.findall(r"%(.?)", self.printf_format):
                if code not in {"p", "f", "P", "h", "%"}:
                    raise ValueError(
                        f"unsupported -printf directive %{code}. Supported: "
                        "%p (path), %P (path below the start), %f (name), %h (directory)"
                    )
        if token == "-exec":
            start = self._index
            while self._peek() not in {None, ";", "+"}:
                self._index += 1
            self.exec_tokens = self._args[start:self._index]
            self.exec_batch = self._take("missing ';' terminator for -exec. Example: find . -exec cat {} \\;") == "+"
            if not self.exec_tokens:
                raise ValueError("missing command after -exec")
            if self.exec_batch:
                command, placeholder = self.exec_tokens[:-1], self.exec_tokens[-1]
                if not command or placeholder != "{}" or any("{}" in word for word in command):
                    raise ValueError("batch -exec needs exactly one standalone {} immediately before +")
            elif not any("{}" in word for word in self.exec_tokens):
                raise ValueError("-exec command must include {}")
        if any(word != ")" for word in self._args[self._index:]):
            raise ValueError("only one action is supported, at the end of the expression")
