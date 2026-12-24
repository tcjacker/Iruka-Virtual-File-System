"""POSIX character classes (``[[:space:]]``) for Python's ``re``, which does not know them.

``re`` compiles ``[[:space:]]`` without an error, as a set of the letters in it followed by
``]``, so a search quietly finds nothing. A leaf module: grep, sed and awk all come through
``expand_char_classes`` before they compile a pattern.
"""
from __future__ import annotations

import re
from functools import lru_cache

# What each class is inside a Python bracket expression. Letters are the ASCII ones, as in `tr`.
_CLASSES = {
    "alnum": "a-zA-Z0-9",
    "alpha": "a-zA-Z",
    "blank": r" \t",
    "cntrl": r"\x00-\x1f\x7f",
    "digit": "0-9",
    "graph": r"!-~\u00a1-\U0010ffff",
    "lower": "a-z",
    "print": r" -~\u00a0-\U0010ffff",
    "punct": r"!-/:-@\[-`{-~",
    "space": r" \t\n\r\x0b\x0c",
    "upper": "A-Z",
    "xdigit": "0-9A-Fa-f",
}
_CLASS = re.compile(r"\[:(\w*):\]")


def bracket_end(pattern: str, start: int) -> int:
    """Index after the bracket expression that opens at ``start``, or -1 if it is not closed."""
    index = start + 1
    if pattern[index : index + 1] == "^":
        index += 1
    if pattern[index : index + 1] == "]":  # in first place it is an ordinary character
        index += 1
    while index < len(pattern):
        named = _CLASS.match(pattern, index)
        if named:
            index = named.end()
        elif pattern[index] == "\\":
            index += 2
        elif pattern[index] == "]":
            return index + 1
        else:
            index += 1
    return -1


@lru_cache(maxsize=256)
def expand_char_classes(pattern: str) -> str:
    """The pattern with every named class spelled out. Raises ValueError for one that does not exist."""
    if "[:" not in pattern:
        return pattern

    def spelled_out(found: re.Match[str]) -> str:
        if found.group(1) not in _CLASSES:
            raise ValueError(f"unknown character class {found.group(0)}. Supported: {', '.join(_CLASSES)}")
        return _CLASSES[found.group(1)]

    out: list[str] = []
    index = 0
    while index < len(pattern):
        end = index + 1
        if pattern[index] == "\\":
            end = index + 2
        elif pattern[index] == "[":
            closed = bracket_end(pattern, index)
            if closed != -1:
                end = closed
                expression = pattern[index:end]
                alone = _CLASS.fullmatch(expression)
                if alone and alone.group(1) in _CLASSES:
                    raise ValueError(f"write [{expression}], with two pairs of brackets, not {expression}")
                out.append(expression[0] + _CLASS.sub(spelled_out, expression[1:]))
                index = end
                continue
        out.append(pattern[index:end])
        index = end
    return "".join(out)
