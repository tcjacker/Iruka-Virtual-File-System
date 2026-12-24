"""Text processing behind sort, uniq, cut, tr, sed, diff, wc, cat -n and nl.

Pure functions over text: no filesystem, no workspace. Each takes the lines (or the text) and
the options the command line gave, and raises ``ToolUsageError`` for a form it does not
support, with a message that says what is supported. awk is in ``awk.py``. The commands in ``text_commands.py``
read the files and turn the error into exit code 1.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

from iruka_vfs.runtime.char_classes import bracket_end, expand_char_classes


class ToolUsageError(ValueError):
    """The command line asks for something this implementation does not do."""


# --- sort / uniq ---------------------------------------------------------------------


def _leading_number(text: str) -> float:
    found = re.match(r"\s*[-+]?(?:\d+\.?\d*|\.\d+)", text)
    return float(found.group(0)) if found else 0.0


def sort_lines(
    lines: list[str],
    *,
    reverse: bool = False,
    numeric: bool = False,
    unique: bool = False,
    ignore_case: bool = False,
    key_field: int | None = None,
    separator: str | None = None,
) -> list[str]:
    def key_text(line: str) -> str:
        if key_field is None:
            return line
        parts = line.split(separator) if separator else line.split()
        return (separator or " ").join(parts[key_field - 1 :]) if len(parts) >= key_field else ""

    def sort_key(line: str):
        text = key_text(line)
        if numeric:
            return (_leading_number(text), line)
        return (text.lower(), line) if ignore_case else (text, line)

    ordered = sorted(lines, key=sort_key, reverse=reverse)
    if not unique:
        return ordered
    kept: list[str] = []
    seen: set = set()
    for line in ordered:
        text = key_text(line)
        identity = _leading_number(text) if numeric else text.lower() if ignore_case else text
        if identity in seen:
            continue
        seen.add(identity)
        kept.append(line)
    return kept


def uniq_lines(lines: list[str], *, count: bool = False, repeated: bool = False, unique: bool = False, ignore_case: bool = False) -> list[str]:
    """Collapse runs of equal adjacent lines, as uniq does (sort first to collapse all repeats)."""
    groups: list[tuple[str, int]] = []
    for line in lines:
        same = groups and (groups[-1][0].lower() == line.lower() if ignore_case else groups[-1][0] == line)
        if same:
            groups[-1] = (groups[-1][0], groups[-1][1] + 1)
        else:
            groups.append((line, 1))
    out: list[str] = []
    for line, times in groups:
        if repeated and times < 2:
            continue
        if unique and times > 1:
            continue
        out.append(f"{times:>4} {line}" if count else line)
    return out


# --- cut / tr ------------------------------------------------------------------------


def _parse_ranges(spec: str, what: str) -> list[tuple[int, int | None]]:
    ranges: list[tuple[int, int | None]] = []
    for part in spec.split(","):
        found = re.fullmatch(r"(\d*)(-?)(\d*)", part.strip())
        if not found or not (found.group(1) or found.group(3)):
            raise ToolUsageError(f"invalid {what} list: {spec}. Examples: 2  1,3  2-4  3-")
        start = int(found.group(1)) if found.group(1) else 1
        if not found.group(2):
            end: int | None = start
        else:
            end = int(found.group(3)) if found.group(3) else None
        if start < 1:
            raise ToolUsageError(f"{what} numbers start at 1")
        ranges.append((start, end))
    return ranges


def _pick(items: list[str], ranges: list[tuple[int, int | None]]) -> list[str]:
    wanted = [
        index for index in range(1, len(items) + 1) if any(start <= index and (end is None or index <= end) for start, end in ranges)
    ]
    return [items[index - 1] for index in wanted]


def cut_lines(lines: list[str], *, delimiter: str | None = None, fields: str | None = None, chars: str | None = None, only_delimited: bool = False) -> list[str]:
    if (fields is None) == (chars is None):
        raise ToolUsageError("give either -f <fields> (with -d <delimiter>) or -c <characters>")
    if chars is not None:
        ranges = _parse_ranges(chars, "character")
        return ["".join(_pick(list(line), ranges)) for line in lines]
    ranges = _parse_ranges(fields or "", "field")
    separator = "\t" if delimiter is None else delimiter
    if len(separator) != 1:
        raise ToolUsageError("the delimiter must be a single character")
    out: list[str] = []
    for line in lines:
        if separator not in line:
            if not only_delimited:
                out.append(line)
            continue
        out.append(separator.join(_pick(line.split(separator), ranges)))
    return out


_TR_CLASSES = {
    "[:upper:]": "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "[:lower:]": "abcdefghijklmnopqrstuvwxyz",
    "[:digit:]": "0123456789",
    "[:space:]": " \t\n\r\x0b\x0c",
    "[:blank:]": " \t",
    "[:punct:]": "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~",
}
_TR_CLASSES["[:alpha:]"] = _TR_CLASSES["[:upper:]"] + _TR_CLASSES["[:lower:]"]
_TR_CLASSES["[:alnum:]"] = _TR_CLASSES["[:alpha:]"] + _TR_CLASSES["[:digit:]"]
_TR_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\"}


def _tr_set(spec: str) -> list[str]:
    out: list[str] = []
    index = 0
    while index < len(spec):
        named = next((name for name in _TR_CLASSES if spec.startswith(name, index)), None)
        if named:
            out.extend(_TR_CLASSES[named])
            index += len(named)
            continue
        char = spec[index]
        if char == "\\" and index + 1 < len(spec):
            char = _TR_ESCAPES.get(spec[index + 1], spec[index + 1])
            index += 1
        if index + 2 < len(spec) and spec[index + 1] == "-":
            last = spec[index + 2]
            if ord(last) < ord(char):
                raise ToolUsageError(f"range {char}-{last} runs backwards")
            out.extend(chr(code) for code in range(ord(char), ord(last) + 1))
            index += 3
            continue
        out.append(char)
        index += 1
    return out


def tr_text(text: str, set1: str, set2: str | None = None, *, delete: bool = False, squeeze: bool = False) -> str:
    source = _tr_set(set1)
    if delete:
        doomed = set(source)
        text = "".join(char for char in text if char not in doomed)
        squeeze_set = set(_tr_set(set2)) if squeeze and set2 else set()
    else:
        if set2 is None:
            if not squeeze:
                raise ToolUsageError("give two sets, or -d <set> to delete, or -s <set> to squeeze repeats")
            squeeze_set = set(source)
        else:
            target = _tr_set(set2)
            if not target:
                raise ToolUsageError("the second set is empty")
            target = target + [target[-1]] * (len(source) - len(target))
            table = {ord(char): target[position] for position, char in enumerate(source)}
            text = text.translate(table)
            squeeze_set = set(target) if squeeze else set()
    if squeeze_set:
        squeezed: list[str] = []
        for char in text:
            if squeezed and squeezed[-1] == char and char in squeeze_set:
                continue
            squeezed.append(char)
        text = "".join(squeezed)
    return text


# --- wc / cat -n / nl ----------------------------------------------------------------


def count_text(text: str) -> dict[str, int]:
    return {"lines": text.count("\n"), "words": len(text.split()), "bytes": len(text.encode("utf-8")), "chars": len(text)}


def number_lines(lines: list[str], *, skip_blank: bool = False) -> list[str]:
    out: list[str] = []
    number = 0
    for line in lines:
        if skip_blank and not line.strip():
            out.append("")
            continue
        number += 1
        out.append(f"{number:>6}\t{line}")
    return out


def show_line_ends(text: str) -> str:
    """cat -A: a ``$`` where each line ends, so a missing final newline can be seen."""
    return text.replace("\t", "^I").replace("\n", "$\n")


# --- diff ----------------------------------------------------------------------------


def unified_diff(before: str, after: str, *, before_name: str, after_name: str, context: int = 3) -> str:
    lines = list(
        difflib.unified_diff(
            before.splitlines(), after.splitlines(), fromfile=before_name, tofile=after_name, lineterm="", n=context
        )
    )
    if lines and before and not before.endswith("\n"):
        lines.append(f"\\ {before_name}: no newline at end of file")
    if lines and after and not after.endswith("\n"):
        lines.append(f"\\ {after_name}: no newline at end of file")
    if not lines and before != after:
        lines = [f"--- {before_name}", f"+++ {after_name}", "the files differ only in the newline at the end"]
    return "\n".join(lines)


def normal_diff(before: str, after: str) -> str:
    """What plain `diff a b` prints: only the lines that differ, `<` from the first file, `>` from the second."""
    old, new = before.splitlines(), after.splitlines()

    def span(start: int, end: int) -> str:
        return str(start + 1) if end - start <= 1 else f"{start + 1},{end}"

    out: list[str] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if tag == "delete":
            out.append(f"{span(i1, i2)}d{j1}")
        elif tag == "insert":
            out.append(f"{i1}a{span(j1, j2)}")
        else:
            out.append(f"{span(i1, i2)}c{span(j1, j2)}")
        out.extend(f"< {line}" for line in old[i1:i2])
        if tag == "replace":
            out.append("---")
        out.extend(f"> {line}" for line in new[j1:j2])
    if not out and before != after:
        out.append("the files differ only in the newline at the end")
    return "\n".join(out)


# --- sed -----------------------------------------------------------------------------


def basic_to_extended(pattern: str) -> str:
    """A POSIX basic regex (sed, grep without -E) as the extended form Python understands."""
    out: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\" and index + 1 < len(pattern):
            following = pattern[index + 1]
            out.append(following if following in "(){}|+?" else char + following)
            index += 2
            continue
        if char == "[":  # a bracket expression is copied as it is
            end = bracket_end(pattern, index)
            if end != -1:
                out.append(pattern[index:end])
                index = end
                continue
        out.append("\\" + char if char in "(){}|+?" else char)
        index += 1
    return "".join(out)


def _named_classes(pattern: str) -> str:
    try:
        return expand_char_classes(pattern)
    except ValueError as exc:
        raise ToolUsageError(f"invalid regular expression {pattern!r}: {exc}") from None


def _compile(pattern: str, *, extended: bool, ignore_case: bool = False) -> re.Pattern[str]:
    source = _named_classes(pattern)
    if not extended:
        source = basic_to_extended(source)
    try:
        return re.compile(source, re.IGNORECASE if ignore_case else 0)
    except re.error as exc:
        raise ToolUsageError(f"invalid regular expression {pattern!r}: {exc}") from None


def _sed_replacement(text: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            following = text[index + 1]
            if following.isdigit():
                out.append(f"\\g<{following}>")
            elif following == "n":
                out.append("\n")
            elif following == "t":
                out.append("\t")
            elif following == "\\":
                out.append("\\\\")
            else:
                out.append(following)
            index += 2
            continue
        out.append("\\g<0>" if char == "&" else char)
        index += 1
    return "".join(out)


@dataclass
class _SedOp:
    kind: str  # s, d, p, a, i, c, q
    start: int | str | re.Pattern[str] | None = None  # line number, "$", or a regex
    end: int | str | re.Pattern[str] | None = None
    has_range: bool = False
    negate: bool = False
    pattern: re.Pattern[str] | None = None
    replacement: str = ""
    count: int = 1  # 0 = every match on the line
    nth: int = 0  # s/a/b/N: start at the Nth match
    print_changed: bool = False
    text: str = ""
    in_range: bool = field(default=False, compare=False)


_SED_HELP = (
    "Supported: s/old/new/[g][i], Nd, N,Md, /re/d, Np, N,Mp, /re/p, Na text, Ni text, Nc text, $ for the last line; "
    "options -n, -i, -E, -e. For a plain text replacement, `edit FILE --find OLD --replace NEW [--all]` is simpler."
)


def _sed_address(script: str, index: int, extended: bool) -> tuple[int | str | re.Pattern[str] | None, int]:
    if index < len(script) and script[index].isdigit():
        end = index
        while end < len(script) and script[end].isdigit():
            end += 1
        return int(script[index:end]), end
    if index < len(script) and script[index] == "$":
        return "$", index + 1
    if index < len(script) and script[index] == "/":
        end = index + 1
        while end < len(script) and script[end] != "/":
            end += 2 if script[end] == "\\" else 1
        if end >= len(script):
            raise ToolUsageError("unterminated /regex/ address")
        return _compile(script[index + 1 : end].replace("\\/", "/"), extended=extended), end + 1
    return None, index


def parse_sed(scripts: list[str], *, extended: bool = False) -> list[_SedOp]:
    ops: list[_SedOp] = []
    for script in scripts:
        index = 0
        while index < len(script):
            if script[index] in " \t\n;":
                index += 1
                continue
            op = _SedOp(kind="")
            op.start, index = _sed_address(script, index, extended)
            if op.start is not None and index < len(script) and script[index] == ",":
                op.end, index = _sed_address(script, index + 1, extended)
                if op.end is None:
                    raise ToolUsageError("missing second address after ','")
                op.has_range = True
            while index < len(script) and script[index] in " \t":
                index += 1
            if index < len(script) and script[index] == "!":
                op.negate = True
                index += 1
            if index >= len(script):
                raise ToolUsageError(f"missing command in sed expression {script!r}. {_SED_HELP}")
            command = script[index]
            index += 1
            if command == "s":
                if index >= len(script):
                    raise ToolUsageError("unterminated s command")
                delimiter = script[index]
                parts: list[str] = []
                current: list[str] = []
                index += 1
                while index < len(script) and len(parts) < 2:
                    char = script[index]
                    if char == "\\" and index + 1 < len(script):
                        current.append(script[index + 1] if script[index + 1] == delimiter else char + script[index + 1])
                        index += 2
                        continue
                    if char == delimiter:
                        parts.append("".join(current))
                        current = []
                    else:
                        current.append(char)
                    index += 1
                if len(parts) < 2:
                    raise ToolUsageError(f"unterminated s command in {script!r}: expected s{delimiter}old{delimiter}new{delimiter}")
                flags_end = index
                while flags_end < len(script) and script[flags_end] not in ";\n}#":
                    flags_end += 1
                flags = script[index:flags_end].strip()
                index = flags_end
                if index < len(script) and script[index] == "#":  # a comment runs to the end of the line
                    index = script.find("\n", index) if "\n" in script[index:] else len(script)
                unknown = [flag for flag in flags if flag not in "giIp" and not flag.isdigit()]
                if unknown:
                    raise ToolUsageError(f"unsupported s flag: {unknown[0]}. {_SED_HELP}")
                op.kind = "s"
                op.pattern = _compile(parts[0], extended=extended, ignore_case="i" in flags or "I" in flags)
                op.replacement = _sed_replacement(parts[1])
                op.count = 0 if "g" in flags else 1
                digits = "".join(flag for flag in flags if flag.isdigit())
                op.nth = int(digits) if digits else 0  # s/a/b/2: the second match only; 2g: from the second on
                op.print_changed = "p" in flags
            elif command in "dpq":
                op.kind = command
            elif command in "aic":
                end = script.find("\n", index)
                end = len(script) if end == -1 else end
                text = script[index:end].lstrip()
                if text.startswith("\\"):
                    text = text[1:].lstrip(" \t")
                if not text and end < len(script):  # GNU two-line form: a\<newline>text
                    following = script.find("\n", end + 1)
                    following = len(script) if following == -1 else following
                    text = script[end + 1 : following]
                    end = following
                op.kind = command
                op.text = text.replace("\\n", "\n").replace("\\t", "\t")
                index = end
            else:
                raise ToolUsageError(f"unsupported sed command: {command!r} in {script!r}. {_SED_HELP}")
            ops.append(op)
    if not ops:
        raise ToolUsageError(f"empty sed expression. {_SED_HELP}")
    return ops


def _address_hit(address, number: int, line: str, last: bool) -> bool:
    if isinstance(address, int):
        return number == address
    if address == "$":
        return last
    return bool(address.search(line))


def _sed_selected(op: _SedOp, number: int, line: str, last: bool) -> bool:
    if op.start is None:
        selected = True
    elif not op.has_range:
        selected = _address_hit(op.start, number, line, last)
    elif op.in_range:
        selected = True
        if isinstance(op.end, int):
            op.in_range = number < op.end
        else:
            op.in_range = not _address_hit(op.end, number, line, last)
    else:
        selected = _address_hit(op.start, number, line, last)
        if selected:
            op.in_range = not (isinstance(op.end, int) and op.end <= number)
    return selected != op.negate


def apply_sed(text: str, ops: list[_SedOp], *, quiet: bool = False) -> str:
    """Run the parsed script over ``text``; a final newline is kept as the input had it."""
    lines = text.split("\n")
    ended_with_newline = text.endswith("\n")
    if ended_with_newline:
        lines.pop()
    if not text:
        lines = []
    for op in ops:
        op.in_range = False
    out: list[str] = []
    stop = False
    for position, original in enumerate(lines):
        number = position + 1
        last = number == len(lines)
        line = original
        deleted = False
        after: list[str] = []
        for op in ops:
            if not _sed_selected(op, number, line, last):
                continue
            if op.kind == "d":
                deleted = True
                break
            if op.kind == "p":
                out.append(line)
            elif op.kind == "s":
                assert op.pattern is not None
                if op.nth:
                    seen = 0

                    def from_nth(found: re.Match[str], op: _SedOp = op) -> str:
                        nonlocal seen
                        seen += 1
                        wanted = seen >= op.nth if op.count == 0 else seen == op.nth
                        return found.expand(op.replacement) if wanted else found.group(0)

                    changed = op.pattern.sub(from_nth, line)
                    times = 1 if changed != line or seen >= op.nth else 0
                else:
                    changed, times = op.pattern.subn(op.replacement, line, count=op.count)
                if times:
                    line = changed
                    if op.print_changed:
                        out.append(line)
            elif op.kind == "a":
                after.append(op.text)
            elif op.kind == "i":
                out.append(op.text)
            elif op.kind == "c":
                out.append(op.text)
                deleted = True
                break
            elif op.kind == "q":
                stop = True
        if not deleted and not quiet:
            out.append(line)
        out.extend(after)
        if stop:
            break
    if not out:
        return ""
    return "\n".join(out) + ("\n" if ended_with_newline else "")
