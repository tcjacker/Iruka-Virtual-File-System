"""grep and rg.

One implementation for both names. Directories are normally searched recursively. A match is
printed as ``path:line:text`` (with the line number, asked for or not), a context line as
``path-line-text``. When the only target is one file, or the input is piped, there is no
path, and a line number only with ``-n``, as in a shell; ``-H`` brings the path back.
``command grep`` omits the convenience defaults, including implicit recursion.
"""
from __future__ import annotations

import fnmatch
import re

from sqlalchemy.orm import Session

from iruka_vfs.limits import WorkspaceLimitError, check_search_deadline, check_search_pattern
from iruka_vfs.models import VirtualCommandResult
from iruka_vfs.runtime.char_classes import expand_char_classes
from iruka_vfs.runtime.search import collect_files_for_search, find_paths, search_display_path

_FLAGS = set("lLcnvirRwoEFhHqxsINSUb")
_VALUED = {"A": "after", "B": "before", "C": "context", "m": "max_count", "e": "pattern", "g": "glob", "t": "type", "d": "directories"}
_LONG = {
    "--ignore-case": "i", "--line-number": "n", "--count": "c", "--files-with-matches": "l", "--files-without-match": "L",
    "--invert-match": "v", "--word-regexp": "w", "--only-matching": "o", "--extended-regexp": "E", "--fixed-strings": "F",
    "--recursive": "r", "--no-filename": "h", "--with-filename": "H", "--quiet": "q", "--line-regexp": "x",
    "--no-messages": "s", "--hidden": "", "--no-heading": "", "--no-line-number": "", "--smart-case": "S", "--no-ignore": "",
    "--byte-offset": "b", "--text": "", "--binary-files=text": "",
}
_LONG_VALUED = {
    "--include": "include", "--exclude": "exclude", "--glob": "glob", "--type": "type", "--max-count": "max_count",
    "--after-context": "after", "--before-context": "before", "--context": "context", "--regexp": "pattern",
    "--exclude-dir": "exclude_dir", "--color": None, "--colour": None, "--directories": "directories",
}
_TYPES = {
    "py": ["*.py"], "python": ["*.py"], "js": ["*.js", "*.mjs", "*.cjs", "*.jsx"], "ts": ["*.ts", "*.tsx"], "md": ["*.md", "*.markdown"],
    "markdown": ["*.md", "*.markdown"], "json": ["*.json"], "yaml": ["*.yaml", "*.yml"], "toml": ["*.toml"], "txt": ["*.txt"],
    "html": ["*.html", "*.htm"], "css": ["*.css"], "sh": ["*.sh"], "go": ["*.go"], "rust": ["*.rs"], "java": ["*.java"],
    "c": ["*.c", "*.h"], "cpp": ["*.cpp", "*.cc", "*.hpp", "*.h"], "sql": ["*.sql"], "xml": ["*.xml"], "csv": ["*.csv"],
}


def _supported(name: str) -> str:
    if name == "rg":
        return "-i -n -l -c -v -w -o -b -F -e -m N -A/-B/-C N -g GLOB -t TYPE --files"
    return "-i -n -l -L -c -v -w -o -b -x -E -F -h -q -r -d read|skip|recurse -e -m N -A/-B/-C N --include=GLOB --exclude=GLOB"


def _unsupported(name: str, flag: str) -> VirtualCommandResult:
    return VirtualCommandResult(
        "",
        f"{name}: unsupported option: {flag}. Supported options: {_supported(name)}. "
        f"Try: {name} -l PATTERN /workspace to locate files or {name} -c PATTERN <paths> to count matches.",
        1,
        {},
    )


def _parse(name: str, args: list[str]):
    flags: set[str] = set()
    values: dict[str, list[str]] = {}
    positional: list[str] = []
    list_files = False
    index = 0
    while index < len(args):
        arg = str(args[index])
        if arg == "--":
            positional.extend(str(item) for item in args[index + 1 :])
            break
        if arg == "--files" and name == "rg":
            list_files = True
        elif arg.startswith("--"):
            key, separator, attached = arg.partition("=")
            if arg in _LONG:
                flags.update(_LONG[arg])
                if arg == "--recursive":
                    values.setdefault("directories", []).append("recurse")
            elif key in _LONG_VALUED:
                if key == "--directories" and name != "grep":
                    return None, _unsupported(name, key)
                if not separator:
                    index += 1
                    if index >= len(args):
                        return None, _unsupported(name, f"{arg} (it needs a value)")
                    attached = str(args[index])
                if _LONG_VALUED[key]:
                    values.setdefault(_LONG_VALUED[key], []).append(attached)
            else:
                return None, _unsupported(name, arg)
        elif arg.startswith("-") and len(arg) > 1:
            position = 1
            while position < len(arg):
                flag = arg[position]
                if flag in _VALUED and not (flag == "d" and name == "rg"):
                    value = arg[position + 1 :]
                    if not value:
                        index += 1
                        if index >= len(args):
                            return None, _unsupported(name, f"-{flag} (it needs a value)")
                        value = str(args[index])
                    values.setdefault(_VALUED[flag], []).append(value)
                    break
                if flag.isdigit():  # -3 is -C 3
                    values.setdefault("context", []).append(arg[position:])
                    break
                if flag not in _FLAGS or (name == "rg" and flag in "rRh") or (name == "grep" and flag in "NSU"):
                    return None, _unsupported(name, f"-{flag}")
                flags.add(flag)
                if flag in "rR":
                    values.setdefault("directories", []).append("recurse")
                position += 1
        else:
            positional.append(arg)
        index += 1
    return (flags, values, positional, list_files), None


def _number(values: dict[str, list[str]], key: str, name: str):
    if key not in values:
        return 0, None
    raw = values[key][-1]
    if not raw.isdigit():
        return 0, VirtualCommandResult("", f"{name}: {raw!r} is not a number", 1, {})
    return int(raw), None


def _name_filter(values: dict[str, list[str]]):
    include = list(values.get("include", []))
    exclude = list(values.get("exclude", []))
    exclude_dirs = list(values.get("exclude_dir", []))
    unknown_type = None
    for glob in values.get("glob", []):
        (exclude if glob.startswith("!") else include).append(glob.lstrip("!"))
    for file_type in values.get("type", []):
        if file_type not in _TYPES:
            unknown_type = file_type
        include.extend(_TYPES.get(file_type, []))

    def matches(glob: str, path: str) -> bool:
        base = path.rsplit("/", 1)[-1]
        return fnmatch.fnmatchcase(base, glob) or fnmatch.fnmatchcase(path, glob) or fnmatch.fnmatchcase(path, f"*/{glob.lstrip('/')}")

    def accept(path: str) -> bool:
        if include and not any(matches(glob, path) for glob in include):
            return False
        if any(matches(glob, path) for glob in exclude):
            return False
        parts = path.split("/")[:-1]
        return not any(fnmatch.fnmatchcase(part, glob) for part in parts for glob in exclude_dirs)

    return accept, unknown_type


def exec_grep(
    db: Session, session, name: str, args: list[str], *, input_text: str = "", agent_defaults: bool = True
) -> VirtualCommandResult:
    from iruka_vfs.cache.ops import get_node_content
    from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error
    from iruka_vfs.pathing.resolution import resolve_path

    parsed, failure = _parse(name, args)
    if failure:
        if not agent_defaults:
            failure.exit_code = 2
        return failure
    flags, values, positional, list_files = parsed
    directory_modes = values.get("directories", [])
    if any(mode not in {"read", "skip", "recurse"} for mode in directory_modes):
        return VirtualCommandResult("", "grep: --directories must be read, skip or recurse", 2, {})
    # Only explicit recursion supplies an implicit "." when no path was
    # given. The agent preset still reads stdin when a pipeline omits paths.
    recursive = bool(directory_modes and directory_modes[-1] == "recurse")
    directory_mode = directory_modes[-1] if directory_modes else ("recurse" if agent_defaults else "read")
    shown_flags = sorted(f"-{flag}" for flag in flags)
    accept, unknown_type = _name_filter(values)
    if unknown_type:
        return VirtualCommandResult("", f"{name}: unknown file type: {unknown_type}. Use -g '*.ext' instead.", 1, {})

    if list_files:
        return _list_files(db, session, positional, accept)

    patterns = list(values.get("pattern", []))
    if not patterns:
        if not positional:
            return VirtualCommandResult("", f"{name}: missing pattern", 1 if agent_defaults else 2, {})
        patterns.append(positional.pop(0))
    targets = positional
    if "l" in flags and "c" in flags:
        return VirtualCommandResult("", f"{name}: use either -l or -c, not both", 1, {})
    before, failure = _number(values, "before", name)
    after, failure = (_number(values, "after", name) if not failure else (0, failure))
    context, failure = (_number(values, "context", name) if not failure else (0, failure))
    max_count, failure = (_number(values, "max_count", name) if not failure else (0, failure))
    if failure:
        return failure
    before, after = max(before, context), max(after, context)

    pattern = patterns[0] if len(patterns) == 1 else "|".join(f"(?:{item})" for item in patterns)
    for item in patterns:
        try:
            check_search_pattern(item if "F" in flags else expand_char_classes(item), literal="F" in flags)
        except WorkspaceLimitError:
            raise
        except ValueError as exc:
            return VirtualCommandResult("", f"{name}: {exc}", 2, {})
    if "F" in flags:
        source = "|".join(re.escape(item) for item in patterns)
    elif name == "grep" and "E" not in flags and len(patterns) == 1:
        # Basic syntax: \| \( \) \+ \? are the operators. A bare | is still read as "or", as before.
        source = re.sub(r"\\([|()+?{}])", r"\1", pattern) if "\\" in pattern else pattern
        if source != pattern:
            # A repetition like \(a\+\)\+ only becomes visible to Python's
            # regex parser after basic grep syntax has been converted.
            check_search_pattern(expand_char_classes(source))
    else:
        source = pattern
    if "F" not in flags:
        source = expand_char_classes(source)
    if "w" in flags:
        source = rf"\b(?:{source})\b"
    if "x" in flags:
        source = rf"^(?:{source})$"
    ignore_case = "i" in flags or ("S" in flags and pattern == pattern.lower())
    try:
        regex: re.Pattern[str] | None = re.compile(source, re.IGNORECASE if ignore_case else 0)
    except (RecursionError, OverflowError):
        return VirtualCommandResult("", f"{name}: pattern too deeply nested or repeat count too large", 2, {})
    except re.error as exc:
        if not agent_defaults:
            return VirtualCommandResult("", f"grep: {exc}", 2, {})
        regex = None  # not a regular expression: matched as text, ignoring case (as before)
    needle = pattern.lower()
    invert = "v" in flags

    def hit(line: str) -> bool:
        check_search_deadline()
        found = bool(regex.search(line)) if regex else needle in line.lower()
        return found != invert

    def parts(line: str) -> list[tuple[int, str]]:
        if regex is None:
            return [(max(0, line.lower().find(needle)), pattern)]
        return [(found.start(), found.group(0)) for found in regex.finditer(line) if found.group(0)]

    if not targets and (input_text or name == "grep" and not recursive):
        return _search_stdin(input_text, flags, hit, parts, before, after, max_count, shown_flags, agent_defaults)
    if not targets:
        targets = ["."]

    seen: set[str] = set()
    outputs: list[str] = []
    errors: list[str] = []
    match_count = 0
    for target in targets:
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
        if not node:
            if not agent_defaults:
                errors.append(f"grep: {target}: No such file or directory")
                continue
            if "s" in flags:
                continue
            return VirtualCommandResult(
                "", format_missing_path_error(name, target, directory_style=True, db=db, session=session), 1, {}
            )
        if node.node_type == "dir" and directory_mode != "recurse":
            if directory_mode == "read":
                errors.append(f"grep: {target}: Is a directory")
            continue
        with_path = "h" not in flags and ("H" in flags or len(targets) > 1 or node.node_type != "file")
        root = search_display_path(db, node).rstrip("/") if not agent_defaults and node.node_type == "dir" else ""
        # grep -c names the files without a match too, with a 0; rg leaves them out.
        count_zero = name == "grep" and "c" in flags
        prefilter = regex if not invert and not count_zero and "L" not in flags and "w" not in flags and "x" not in flags and "F" not in flags else None
        candidates = collect_files_for_search(db, session.workspace_id, node, pattern=pattern if prefilter else "", regex=prefilter or re.compile(""))
        for item in candidates:
            path = search_display_path(db, item)
            if (agent_defaults and path in seen) or (node.node_type != "file" and not accept(path)):
                continue
            if agent_defaults:
                seen.add(path)
            else:
                path = target if node.node_type == "file" else target.rstrip("/") + path[len(root):]
            content = get_node_content(db, item)
            lines = content.splitlines()
            matched = [number for number, line in enumerate(lines, start=1) if hit(line)]
            if max_count:
                matched = matched[:max_count]
            match_count += len(matched)
            if not agent_defaults and "q" in flags:
                if matched:
                    return _grep_result([], errors, 0, {"match_count": match_count}, flags, agent_defaults)
                continue
            if "L" in flags:
                if not matched:
                    outputs.append(path)
                continue
            if not matched and not count_zero:
                continue
            if "l" in flags:
                outputs.append(path)
            elif "c" in flags:
                if "q" not in flags:
                    outputs.append(f"{path}:{len(matched)}" if with_path else str(len(matched)))
            elif "q" not in flags:
                label = path if with_path else ""
                starts = _line_starts(content) if "b" in flags else None
                outputs.extend(
                    _render(lines, matched, label, "n" in flags or (agent_defaults and bool(label)), "o" in flags,
                            parts, before, after, bool(outputs), starts)
                )
    artifacts = {"match_count": match_count, "pattern": pattern, "flags": shown_flags, "targets": list(targets)}
    success = bool(outputs) if "L" in flags and agent_defaults else bool(match_count)
    status = 2 if errors else (0 if success else 1)
    if agent_defaults and not match_count and "L" not in flags:
        artifacts = {"match_count": 0}
    return _grep_result(outputs, errors, status, artifacts, flags, agent_defaults)


def _grep_result(outputs, errors, status, artifacts, flags, agent_defaults) -> VirtualCommandResult:
    stdout = "\n".join(outputs)
    if not agent_defaults and outputs:
        # An empty matching line is still one line. Preserve it through pipes.
        stdout += "\n"
        artifacts["no_trailing_newline"] = True
    return VirtualCommandResult(stdout, "" if "s" in flags else "\n".join(errors), status, artifacts)


def _line_starts(content: str) -> list[int]:
    """The byte offset of every line, for -b."""
    starts, offset = [], 0
    for line in content.splitlines(keepends=True):
        starts.append(offset)
        offset += len(line.encode("utf-8"))
    return starts


def _render(lines, matched, label, numbered, only_matching, parts, before, after, separate, starts=None) -> list[str]:
    def prefix(number: int, mark: str, column: int = 0) -> str:
        head = f"{label}{mark}" if label else ""
        if numbered:
            head += f"{number}{mark}"
        if starts is not None:  # with -o the offset is that of the match, else that of the line
            head += f"{starts[number - 1] + len(lines[number - 1][:column].encode('utf-8'))}{mark}"
        return head

    if only_matching:
        return [f"{prefix(number, ':', column)}{piece}" for number in matched for column, piece in parts(lines[number - 1])]
    if not before and not after:
        return [f"{prefix(number, ':')}{lines[number - 1]}" for number in matched]
    wanted: dict[int, str] = {}
    for number in matched:
        for near in range(max(1, number - before), min(len(lines), number + after) + 1):
            wanted.setdefault(near, "-")
        wanted[number] = ":"
    out: list[str] = []
    previous = None
    for number in sorted(wanted):
        if (previous is not None and number != previous + 1) or (previous is None and separate):
            out.append("--")
        out.append(f"{prefix(number, wanted[number])}{lines[number - 1]}")
        previous = number
    return out


def _search_stdin(input_text, flags, hit, parts, before, after, max_count, shown_flags, agent_defaults) -> VirtualCommandResult:
    lines = input_text.splitlines()
    matched = [number for number, line in enumerate(lines, start=1) if hit(line)]
    if max_count:
        matched = matched[:max_count]
    artifacts = {"match_count": len(matched), "source": "stdin", "flags": shown_flags}
    status = 0 if matched else 1
    source = "stdin" if agent_defaults else "(standard input)"
    label = source if "H" in flags and not agent_defaults else ""
    if "q" in flags and not agent_defaults:
        output = []
    elif "c" in flags:
        output = [f"{label}:{len(matched)}" if label else str(len(matched))]
    elif "L" in flags:
        output = [] if matched else [source]
        if agent_defaults:
            status = 1 if matched else 0
    elif "l" in flags and matched:
        output = [source]
        artifacts["match_count"] = 1
    elif "q" in flags:
        output = []
    else:
        output = _render(lines, matched, label, "n" in flags, "o" in flags, parts, before, after, False,
                         _line_starts(input_text) if "b" in flags else None)
    return _grep_result(output, [], status, artifacts, flags, agent_defaults)


def _list_files(db: Session, session, targets: list[str], accept) -> VirtualCommandResult:
    from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error
    from iruka_vfs.pathing.resolution import resolve_path

    paths: list[str] = []
    for target in targets or ["."]:
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
        if not node:
            return VirtualCommandResult(
                "", format_missing_path_error("rg", target, directory_style=True, db=db, session=session), 1, {}
            )
        for path in find_paths(db, session.workspace_id, node, node_type="file"):
            if accept(path) and path not in paths:
                paths.append(path)
    paths.sort()
    return VirtualCommandResult("\n".join(paths), "", 0 if paths else 1, {"match_count": len(paths), "files_listed": True})
