from __future__ import annotations

import re
import shlex
from typing import Any

from iruka_vfs.parse_errors import (
    ParseErrorDetail,
    invalid_heredoc_error_detail,
    make_parse_error,
    shlex_parse_error_detail,
    unsupported_or_error_detail,
)


class GlobToken(str):
    """An argument with an unquoted ``*`` or ``?``: the executor expands it against the tree."""


# Private-use characters standing in for an unquoted *, ? and < while shlex splits the words.
_GLOB_STAR, _GLOB_ANY, _INPUT_REDIRECT = "\ue000", "\ue001", "\ue002"


def _logical_lines(raw_cmd: str) -> list[str]:
    """The command split at newlines outside quotes; a heredoc keeps its body and terminator.

    A backslash at the end of a line joins it to the next one, as in a shell.
    """
    lines: list[str] = []
    current: list[str] = []
    in_single = in_double = False
    index = 0
    text = raw_cmd.replace("\r\n", "\n")
    while index < len(text):
        char = text[index]
        if char == "\\" and not in_single and index + 1 < len(text):
            if text[index + 1] == "\n" and not in_double:
                index += 2
                continue
            current.append(text[index : index + 2])
            index += 2
            continue
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "\n" and not in_single and not in_double:
            line = "".join(current)
            current = []
            index += 1
            header, match = _heredoc_header(line)
            if match:
                delimiter = next(group for group in match.groups() if group is not None)
                end = index
                body: list[str] = []
                closed = False
                while end < len(text):
                    stop = text.find("\n", end)
                    stop = len(text) if stop == -1 else stop
                    body.append(text[end:stop])
                    end = stop + 1
                    if body[-1] == delimiter:
                        closed = True
                        break
                line = line + "\n" + "\n".join(body)
                index = end if closed else len(text)
            lines.append(line)
            continue
        current.append(char)
        index += 1
    if current:
        lines.append("".join(current))
    return [line for line in lines if line.strip()]


def split_chain(raw_cmd: str) -> list[dict[str, str]]:
    """The commands of one request, in order, each with the operator that precedes it.

    Commands on separate lines run one after another, like ``;``. A heredoc may be followed
    by more commands, and by more heredocs: each block is a command of its own.
    """
    lines = _logical_lines(raw_cmd)
    if len(lines) <= 1:
        return _split_one_line(lines[0] if lines else raw_cmd)
    pieces: list[dict[str, str]] = []
    for line in lines:
        pieces.extend(_split_one_line(line))
    return pieces


def _split_one_line(raw_cmd: str) -> list[dict[str, str]]:
    heredoc_cmd = _split_chain_with_heredoc(raw_cmd)
    if heredoc_cmd is not None:
        return heredoc_cmd

    stripped = raw_cmd.strip()
    if not stripped:
        return [{"op": ";", "cmd": ""}]

    pieces: list[dict[str, str]] = []
    current_op = ";"
    current_chars: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    idx = 0

    while idx < len(stripped):
        token = stripped[idx]
        if escaped:
            current_chars.append(token)
            escaped = False
            idx += 1
            continue
        if token == "\\":
            current_chars.append(token)
            escaped = True
            idx += 1
            continue
        if token == "'" and not in_double:
            in_single = not in_single
            current_chars.append(token)
            idx += 1
            continue
        if token == '"' and not in_single:
            in_double = not in_double
            current_chars.append(token)
            idx += 1
            continue
        if not in_single and not in_double:
            if not "".join(current_chars).strip():
                end = group_end(stripped, idx)
                if end is not None:
                    # `( a; b )` and `{ a; b; }` stay one piece; run_command_chain runs what is inside.
                    current_chars.append(stripped[idx : end + 1])
                    idx = end + 1
                    continue
            if stripped.startswith("&&", idx) or stripped.startswith("||", idx):
                segment = "".join(current_chars).strip()
                if segment:
                    pieces.append({"op": current_op, "cmd": segment})
                current_chars = []
                current_op = stripped[idx : idx + 2]
                idx += 2
                continue
            if token == ";":
                segment = "".join(current_chars).strip()
                if segment:
                    pieces.append({"op": current_op, "cmd": segment})
                current_chars = []
                current_op = ";"
                idx += 1
                continue
        current_chars.append(token)
        idx += 1

    segment = "".join(current_chars).strip()
    if segment:
        pieces.append({"op": current_op, "cmd": segment})
    return _with_compatible_or_tails(pieces) or [{"op": ";", "cmd": stripped}]


def _with_compatible_or_tails(pieces: list[dict[str, str]]) -> list[dict[str, str]]:
    """`cmd || true`, `|| :`, `|| help` and `|| echo text` stay part of the command they follow.

    They are handled inside the command (`_extract_compatible_shell_tails`), which keeps the
    artifacts hosts already read; any other `|| command` is a step of the chain.
    """
    merged: list[dict[str, str]] = []
    for piece in pieces:
        # Only after a command that starts a list: in `a && b || true` the tail covers `a && b`.
        alone = bool(merged) and merged[-1]["op"] == ";" and group_end(merged[-1]["cmd"], 0) is None
        if piece["op"] == "||" and alone and _is_compatible_or_tail(piece["cmd"]):
            merged[-1] = {"op": merged[-1]["op"], "cmd": f"{merged[-1]['cmd']} || {piece['cmd']}"}
            continue
        merged.append(piece)
    return merged


def _is_compatible_or_tail(text: str) -> bool:
    name = text.strip()
    if name in {"true", ":", "help"}:
        return True
    return bool(re.match(r"echo(\s|$)", name)) and not re.search(r"[|;&<>$`]", name)


def group_end(text: str, start: int) -> int | None:
    """Where the group that opens at ``start`` closes: `( ... )`, or `{ ...; }`. None if there is none."""
    opener = text[start : start + 1]
    if opener == "{" and not text[start + 1 : start + 2].isspace():
        return None  # `{}` of find -exec, or a word
    if opener not in {"(", "{"}:
        return None
    depth = 0
    in_single = in_double = False
    idx = start
    while idx < len(text):
        char = text[idx]
        if char == "\\" and not in_single:
            idx += 2
            continue
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if opener == "(":
                if char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if depth == 0:
                        return idx
            elif char == "}" and idx > start and (text[idx - 1].isspace() or text[idx - 1] == ";"):
                return idx
        idx += 1
    return None


def parse_pipeline_and_redirect(cmd: str) -> tuple[dict[str, Any], str | None]:
    parsed, detail = parse_pipeline_and_redirect_detailed(cmd)
    return parsed, detail.render() if detail else None


def parse_pipeline_and_redirect_detailed(cmd: str) -> tuple[dict[str, Any], ParseErrorDetail | None]:
    cmd, compat = _extract_compatible_shell_tails(cmd)
    cmd, here_string_text, here_string_error = _extract_here_string(cmd)
    if here_string_error:
        return {}, here_string_error
    unsupported_error = _detect_unsupported_shell_syntax(_text_checked_for_shell_syntax(cmd))
    if unsupported_error:
        return {}, unsupported_error
    unquoted_body_error = _unquoted_heredoc_body_error(cmd)
    if unquoted_body_error:
        return {}, unquoted_body_error

    cmd, stdin_text, heredoc_error = _extract_heredoc(cmd)
    if heredoc_error:
        return {}, heredoc_error

    try:
        tokens = list(shell_tokens(cmd))
    except ValueError as exc:
        return {}, shlex_parse_error_detail(cmd, str(exc))

    if not tokens:
        return {"pipeline": [], "redirect": None}, None

    pipeline: list[list[str]] = []
    current: list[str] = []
    redirect: dict[str, str] | None = None
    merge_stderr = False
    discard_stderr = bool(compat["discard_stderr"])
    ignore_error = bool(compat["ignore_error"])
    stdin_path: str | None = None
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if token == "2>&1":
            merge_stderr = True
            idx += 1
            continue
        if token == _INPUT_REDIRECT:
            if idx + 1 >= len(tokens) or tokens[idx + 1] in {"|", ">", ">>", ">|", _INPUT_REDIRECT}:
                return {}, make_parse_error("missing_input_redirect_source", "input redirect < is missing a file")
            if pipeline or stdin_path is not None or stdin_text or here_string_text:
                return {}, make_parse_error(
                    "unsupported_input_redirect",
                    "input redirect < is only supported once, on the first command of a pipe.",
                    suggestion="Use `cat <file> | <command>` instead.",
                )
            stdin_path = str(tokens[idx + 1])
            idx += 2
            continue
        if token == "|":
            if not current:
                return {}, make_parse_error("empty_command_before_pipe", "empty command before pipe")
            pipeline.append(current)
            current = []
            idx += 1
            continue
        if token in {">", ">>", ">|"}:
            if idx + 1 >= len(tokens):
                return {}, make_parse_error("missing_redirect_target", "redirect target is missing")
            redirect = {"op": token, "path": str(tokens[idx + 1]), "force": token == ">|"}
            idx += 2
            if idx < len(tokens) and tokens[idx] == "--force":
                redirect["force"] = True
                idx += 1
            if idx + 1 < len(tokens) and tokens[idx] == _INPUT_REDIRECT and stdin_path is None and not pipeline:
                stdin_path = str(tokens[idx + 1])  # `cmd > out < in`
                idx += 2
            if idx < len(tokens):
                return {}, make_parse_error("trailing_tokens_after_redirect", "trailing tokens after redirect target")
            break
        current.append(token)
        idx += 1

    if current:
        pipeline.append(current)
    if not pipeline:
        return {}, make_parse_error("empty_command", "empty command")
    return {
        "pipeline": pipeline,
        "redirect": redirect,
        "merge_stderr": merge_stderr,
        "discard_stderr": discard_stderr,
        "ignore_error": ignore_error,
        "or_fallback": compat["or_fallback"],
        "stdin_text": stdin_text or here_string_text,
        "stdin_path": stdin_path,
    }, None


def _mark_unquoted(cmd: str) -> str:
    """Replace each unquoted ``*``, ``?`` and ``<`` with a stand-in that survives shlex."""
    out: list[str] = []
    in_single = in_double = False
    index = 0
    while index < len(cmd):
        char = cmd[index]
        if char == "\\" and not in_single and index + 1 < len(cmd):
            out.append(cmd[index : index + 2])
            index += 2
            continue
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if char == "*":
                char = _GLOB_STAR
            elif char == "?":
                char = _GLOB_ANY
            elif char == "<":
                char = f" {_INPUT_REDIRECT} "
        out.append(char)
        index += 1
    return "".join(out)


def _restore_marked(token: str) -> str:
    plain = token.replace(_GLOB_STAR, "*").replace(_GLOB_ANY, "?")
    return GlobToken(plain) if plain != token else token


def shell_tokens(cmd: str) -> list[str]:
    lexer = shlex.shlex(_mark_unquoted(cmd), posix=True, punctuation_chars="|>&")
    lexer.whitespace_split = True
    lexer.commenters = ""
    tokens = list(lexer)
    normalized: list[str] = []
    for token in tokens:
        if token == "2>&1":
            normalized.append(token)
            continue
        if token in {"2>", "&1"}:
            normalized.append(token)
            continue
        if token == ">>":
            normalized.append(token)
            continue
        if token and set(token) <= {">"} and token != ">":
            normalized.extend(">" for _ in token)
            continue
        normalized.append(token)

    merged: list[str] = []
    i = 0
    while i < len(normalized):
        if i + 2 < len(normalized) and normalized[i] == "2" and normalized[i + 1] == ">&" and normalized[i + 2] == "1":
            merged.append("2>&1")
            i += 3
            continue
        if i + 1 < len(normalized) and normalized[i] == "2>" and normalized[i + 1] == "&1":
            merged.append("2>&1")
            i += 2
            continue
        merged.append(normalized[i])
        i += 1
    return [_restore_marked(token) for token in merged]


_VALUE_OPTIONS = frozenset({"--path", "--find", "--replace", "--unified"})
_KNOWN_OPTIONS = _VALUE_OPTIONS | {"--all"}


def parse_options(args: list[str]) -> dict[str, Any]:
    values: dict[str, Any] = {"flags": set()}
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token.startswith("--"):
            next_idx = idx + 1
            parts: list[str] = []
            # The word after an option that takes a value is that value, even when it starts
            # with "--": a unified diff begins with "--- a/file".
            if token in _VALUE_OPTIONS and next_idx < len(args) and args[next_idx] not in _KNOWN_OPTIONS:
                parts.append(args[next_idx])
                next_idx += 1
            while next_idx < len(args) and not args[next_idx].startswith("--"):
                parts.append(args[next_idx])
                next_idx += 1
            if parts:
                values[token] = " ".join(parts)
                idx = next_idx
                continue
            values["flags"].add(token)
            idx += 1
            continue
        values.setdefault("_", []).append(token)
        idx += 1
    return values


def _split_chain_with_heredoc(raw_cmd: str) -> list[dict[str, str]] | None:
    if "<<" not in raw_cmd:
        return None
    lines = raw_cmd.strip().splitlines(keepends=True)
    if not lines:
        return None
    header = lines[0].rstrip("\r\n")
    if "<<" not in header:
        return None

    tokens = re.split(r"\s*(&&|;)\s*", header.strip())
    if len(tokens) == 1:
        return [{"op": ";", "cmd": raw_cmd.strip()}]

    pieces: list[dict[str, str]] = []
    current_op = ";"
    command_tokens: list[str] = []
    for token in tokens:
        token = token.strip()
        if not token:
            continue
        if token in {"&&", ";"}:
            current_op = token
            continue
        command_tokens.append(token)
        pieces.append({"op": current_op, "cmd": token})
    if not pieces:
        return [{"op": ";", "cmd": raw_cmd.strip()}]

    pieces[-1]["cmd"] = pieces[-1]["cmd"] + ("\n" + "".join(lines[1:]) if len(lines) > 1 else "")
    return pieces


_HEREDOC_MARKER = re.compile(r"<<\s*(?:'([^']+)'|\"([^\"]+)\"|([^\s|;&>]+))")


def _heredoc_header(cmd: str) -> tuple[str, re.Match[str] | None]:
    """The first line of a command that carries a heredoc, and the ``<<DELIM`` match in it."""
    if "<<" not in cmd or "<<<" in cmd:
        return "", None
    header = cmd.splitlines()[0] if cmd.splitlines() else ""
    return header, _HEREDOC_MARKER.search(header)


def _text_checked_for_shell_syntax(cmd: str) -> str:
    """A heredoc body is file content, not shell: only the command line itself is checked.

    Checking the body rejected any file that mentions ``$(...)``, a backtick (Markdown code,
    a Python docstring) or ``||``.
    """
    header, match = _heredoc_header(cmd)
    return header if match else cmd


def _unquoted_heredoc_body_error(cmd: str) -> ParseErrorDetail | None:
    """``<<EOF`` (unquoted) asks a real shell to expand ``$(...)`` and backticks in the body.

    Nothing is expanded here, so writing the text as it stands would not be what was asked
    for. With the delimiter quoted the body is literal in a real shell too, and is accepted.
    """
    header, match = _heredoc_header(cmd)
    if not match or match.group(3) is None:
        return None
    body = cmd[len(header) :]
    if "$(" not in body and "`" not in body:
        return None
    delimiter = match.group(3)
    return make_parse_error(
        "unsupported_command_substitution",
        "the heredoc body contains $(...) or a backtick, and command substitution is not supported.",
        suggestion=f"To write that text as it is, quote the delimiter: <<'{delimiter}' instead of <<{delimiter}.",
    )


def _extract_heredoc(cmd: str) -> tuple[str, str, ParseErrorDetail | None]:
    if "<<" not in cmd:
        return cmd, "", None

    lines = cmd.splitlines(keepends=True)
    if not lines:
        return cmd, "", None
    header = lines[0].rstrip("\r\n")
    match = re.search(r"<<\s*(?:'([^']+)'|\"([^\"]+)\"|([^\s|;&>]+))", header)
    if not match:
        return "", "", invalid_heredoc_error_detail(_first_command_name(header))

    delimiter = next(group for group in match.groups() if group is not None)
    header_without_heredoc = (header[: match.start()] + header[match.end() :]).strip()
    body_lines = lines[1:]
    collected: list[str] = []
    terminator_found = False
    terminator_idx = -1
    for idx, line in enumerate(body_lines):
        if line.rstrip("\r\n") == delimiter:
            terminator_found = True
            terminator_idx = idx
            break
        collected.append(line)
    if not terminator_found:
        return "", "", make_parse_error("missing_heredoc_terminator", f"heredoc terminator not found: {delimiter}")
    if "<<" in header_without_heredoc:
        return "", "", make_parse_error("multiple_heredocs", "multiple heredocs are not supported")
    trailing = "".join(body_lines[terminator_idx + 1 :]).strip()
    if trailing and "<<" not in trailing:
        first = trailing.splitlines()[0].strip()
        return (
            "",
            "",
            make_parse_error(
                "commands_after_heredoc",
                f"nothing may follow the heredoc terminator `{delimiter}` in the same command.",
                suggestion=f"The heredoc was not written. Send it on its own, then `{first[:80]}` as a separate command.",
            ),
        )
    if trailing:
        return (
            "",
            "",
            make_parse_error(
                "multiple_heredoc_write_blocks",
                "multiple heredoc write blocks in a single raw command are not supported.",
                suggestion="Split them into two commands with `;` or `&&`.",
                example="Template: `cat <<'EOF' >| /workspace/a ... EOF ; cat <<'EOF' >| /workspace/b ... EOF`",
            ),
        )
    return header_without_heredoc, "".join(collected), None


def _extract_here_string(cmd: str) -> tuple[str, str, ParseErrorDetail | None]:
    split_idx = _top_level_here_string_index(cmd)
    if split_idx is None:
        return cmd, "", None

    primary = cmd[:split_idx].rstrip()
    raw_rhs = cmd[split_idx + 3 :].strip()
    if not primary:
        return "", "", make_parse_error("missing_here_string_command", "here-string redirect <<< is missing a command before it")
    if not raw_rhs:
        return "", "", make_parse_error("missing_here_string_input", "here-string redirect <<< is missing input text")
    if "$(" in raw_rhs or "`" in raw_rhs:
        return (
            "",
            "",
            make_parse_error(
                "unsupported_here_string_substitution",
                "here-string command substitution is not supported.",
                suggestion="Use `cat <file> | <command>`, `echo <text> | <command>`, or `cat <<'EOF' | <command>` instead.",
            ),
        )

    try:
        parts = list(shlex.split(raw_rhs, posix=True))
    except ValueError as exc:
        return "", "", make_parse_error("invalid_here_string_text", f"invalid here-string text: {exc}")
    if not parts:
        return "", "", make_parse_error("missing_here_string_input", "here-string redirect <<< is missing input text")
    return primary, " ".join(parts) + "\n", None


def _detect_unsupported_shell_syntax(cmd: str) -> ParseErrorDetail | None:
    stripped = cmd.strip()
    if not stripped:
        return None
    if "||" in stripped:
        fallback = _top_level_or_parts(stripped)
        if fallback is not None:
            _, fallback_text = fallback
            return unsupported_or_error_detail(fallback_text)
        return unsupported_or_error_detail("")
    expandable = _without_single_quoted(stripped)
    if "$(" in expandable or "`" in expandable:
        return make_parse_error(
            "unsupported_command_substitution",
            "command substitution is not supported; use plain commands only",
            suggestion="To pass $(...) or a backtick as text, put the argument in single quotes.",
        )
    variable = re.search(r"(?<!\\)\$(?:\{[^}]*\}|[A-Za-z_][A-Za-z0-9_]*)", expandable)
    if variable:
        return make_parse_error(
            "unsupported_variable",
            f"shell variables are not supported: {variable.group(0)} would be passed as that literal text.",
            suggestion="Write the value itself, or put the argument in single quotes if the text is meant literally.",
        )
    if re.search(r"[<>]\(", expandable):
        return make_parse_error(
            "unsupported_process_substitution",
            "process substitution <(...) is not supported.",
            suggestion="Write the inner command's output to a file first (sort a.txt > /workspace/a.sorted), then use that file.",
        )
    if "<<<" in stripped:
        return make_parse_error(
            "unsupported_here_string_redirect",
            "unsupported here-string redirect <<<.",
            suggestion="Use `echo <text> | <command>`, `cat <file> | <command>`, or `cat <<'EOF' | <command>` instead.",
        )
    if "&>" in stripped:
        return make_parse_error("&>_not_supported", "&> redirect is not supported; only >, >>, >|, and 2>&1 are supported")
    if re.search(r"(^|[^0-9])(?:1>|2>)", re.sub(r"2>&1", " ", stripped)):
        return make_parse_error(
            "unsupported_general_stderr_redirect",
            "general 1>/2> redirects are not supported.",
            suggestion="Use `2>/dev/null` to discard stderr, `2>&1` to merge stderr into stdout, or remove the stderr redirect tail and run the main command directly.",
        )
    return None


def _without_single_quoted(cmd: str) -> str:
    """The command with single-quoted text removed: what a shell would still expand."""
    out: list[str] = []
    in_single = in_double = False
    index = 0
    while index < len(cmd):
        char = cmd[index]
        if char == "\\" and not in_single and index + 1 < len(cmd):
            out.append(cmd[index : index + 2])
            index += 2
            continue
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
            out.append(char)
        elif not in_single:
            out.append(char)
        index += 1
    return "".join(out)


def _contains_plain_input_redirect(cmd: str) -> bool:
    idx = 0
    while idx < len(cmd):
        char = cmd[idx]
        if char != "<":
            idx += 1
            continue
        next_char = cmd[idx + 1] if idx + 1 < len(cmd) else ""
        prev_char = cmd[idx - 1] if idx > 0 else ""
        if next_char == "<":
            idx += 2
            continue
        if prev_char == "<":
            idx += 1
            continue
        return True
    return False


def _extract_compatible_shell_tails(cmd: str) -> tuple[str, dict[str, bool]]:
    stripped = cmd.strip()
    compat = {"discard_stderr": False, "ignore_error": False, "or_fallback": None}
    if not stripped:
        return cmd, compat

    if re.search(r"(?:^|\s)2>/dev/null(?:\s|$)", stripped):
        stripped = re.sub(r"(?:^|\s)2>/dev/null(?=\s|$)", " ", stripped)
        compat["discard_stderr"] = True

    or_parts = _top_level_or_parts(stripped)
    if or_parts is None:
        return stripped, compat

    primary, fallback_text = or_parts
    fallback_name = fallback_text.strip()
    if fallback_name == "true":
        compat["ignore_error"] = True
        compat["or_fallback"] = ["true"]
        return primary, compat
    if fallback_name == ":":
        compat["ignore_error"] = True
        compat["or_fallback"] = [":"]
        return primary, compat
    if fallback_name == "help":
        compat["or_fallback"] = ["help"]
        return primary, compat
    if re.match(r"echo(\s|$)", fallback_name) and not re.search(r"[|;&<>$`]", fallback_name):
        # `cat file || echo "missing"`: a plain message when the command fails.
        try:
            compat["or_fallback"] = [str(token) for token in shlex.split(fallback_name)]
        except ValueError:
            return stripped, compat
        return primary, compat

    return stripped, compat


def _top_level_or_parts(cmd: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    escaped = False
    idx = 0
    while idx < len(cmd) - 1:
        token = cmd[idx]
        if escaped:
            escaped = False
            idx += 1
            continue
        if token == "\\":
            escaped = True
            idx += 1
            continue
        if token == "'" and not in_double:
            in_single = not in_single
            idx += 1
            continue
        if token == '"' and not in_single:
            in_double = not in_double
            idx += 1
            continue
        if not in_single and not in_double and cmd.startswith("||", idx):
            return cmd[:idx].rstrip(), cmd[idx + 2 :].strip()
        idx += 1
    return None


def _top_level_here_string_index(cmd: str) -> int | None:
    in_single = False
    in_double = False
    escaped = False
    idx = 0
    while idx < len(cmd) - 2:
        token = cmd[idx]
        if escaped:
            escaped = False
            idx += 1
            continue
        if token == "\\":
            escaped = True
            idx += 1
            continue
        if token == "'" and not in_double:
            in_single = not in_single
            idx += 1
            continue
        if token == '"' and not in_single:
            in_double = not in_double
            idx += 1
            continue
        if not in_single and not in_double and cmd.startswith("<<<", idx):
            return idx
        idx += 1
    return None
def _first_command_name(raw: str) -> str:
    stripped = raw.strip()
    if not stripped:
        return ""
    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError:
        tokens = stripped.split()
    return tokens[0] if tokens else ""
