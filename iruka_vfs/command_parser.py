from __future__ import annotations

from typing import Any

from iruka_vfs.parse_errors import (
    ParseErrorDetail,
    invalid_heredoc_error_detail,
    make_parse_error,
    shlex_parse_error_detail,
    unsupported_or_error_detail,
)
from iruka_vfs.shell_lexer import HEREDOC, NEWLINE, OP, WORD, Lexed, LexError, Token, lex


class GlobToken(str):
    """An argument with an unquoted ``*`` or ``?``: the executor expands it against the tree."""


_CHAIN_OPERATORS = ("&&", "||", ";")


def split_chain(raw_cmd: str) -> list[dict[str, str]]:
    """The commands of one request, in order, each with the operator that precedes it.

    Commands on separate lines run one after another, like ``;``. A heredoc keeps its body,
    and more commands or heredocs may follow its terminator. A group, ``( a; b )`` or
    ``{ a; b; }``, stays one piece; the executor runs what is inside.
    """
    try:
        lexed = lex(raw_cmd)
    except LexError:
        # One piece: parsing it reports the unbalanced quote.
        return [{"op": ";", "cmd": raw_cmd.strip()}]

    pieces: list[dict[str, str]] = []
    mergeable: list[bool] = []  # may a `|| true` after this piece be folded into it?
    current: list[Token] = []
    current_op = ";"
    depth = 0

    def flush() -> None:
        if current:
            pieces.append({"op": current_op, "cmd": _piece_text(lexed, current)})
            plain = _opens_group(current[0]) is None and not any(token.kind == HEREDOC for token in current)
            mergeable.append(plain and current_op == ";")

    for token in lexed.tokens:
        if depth == 0 and (token.kind == NEWLINE or token.is_op(*_CHAIN_OPERATORS)):
            flush()
            current = []
            current_op = token.text if token.kind == OP else ";"
            continue
        if token.is_op("(") or (token.is_word("{") and token.command_start):
            depth += 1
        elif (token.is_op(")") or token.is_word("}")) and depth > 0:
            depth -= 1
        current.append(token)
    flush()

    merged: list[dict[str, str]] = []
    for piece, plain in zip(pieces, mergeable):
        # `cmd || true`, `|| :`, `|| help` and `|| echo text` stay part of the command they follow,
        # which keeps the `ignored_error` artifacts hosts read. Only after a command that starts
        # a list: in `a && b || true` the tail covers `a && b`, and runs as a step of the chain.
        if piece["op"] == "||" and merged and merged_plain and _compatible_or_tail(_lex_or_none(piece["cmd"])) is not None:
            merged[-1] = {"op": merged[-1]["op"], "cmd": f"{merged[-1]['cmd']} || {piece['cmd']}"}
            continue
        merged.append(piece)
        merged_plain = plain
    return merged or [{"op": ";", "cmd": raw_cmd.strip()}]


def _piece_text(lexed: Lexed, tokens: list[Token]) -> str:
    """The source of one command, with the body of a heredoc that starts on a later line."""
    start, end = tokens[0].start, max(token.end for token in tokens)
    chars: list[str] = []
    position = start
    for skip in lexed.continuations:
        if start <= skip < end:
            chars.append(lexed.text[position:skip])
            position = skip + 2
    chars.append(lexed.text[position:end])
    text = "".join(chars)
    for token in tokens:
        if token.kind == HEREDOC and token.body_start >= end and token.delimiter is not None:
            text += "\n" + lexed.text[token.body_start : token.body_end].rstrip("\n")
    return text


def _lex_or_none(text: str) -> list[Token] | None:
    try:
        return lex(text).tokens
    except LexError:
        return None


def _opens_group(token: Token) -> str | None:
    if token.is_op("("):
        return "("
    if token.is_word("{") and token.command_start:
        return "{"
    return None


def group_end(text: str, start: int) -> int | None:
    """Where the group that opens at ``start`` closes: `( ... )`, or `{ ...; }`. None if there is none."""
    tokens = _lex_or_none(text[start:])
    if not tokens or tokens[0].start != 0 or _opens_group(tokens[0]) is None:
        return None
    depth = 0
    for token in tokens:
        if _opens_group(token) is not None:
            depth += 1
        elif token.is_op(")") or token.is_word("}"):
            depth -= 1
            if depth == 0:
                return start + token.start
    return None


def _compatible_or_tail(tokens: list[Token] | None) -> list[str] | None:
    """The argv of a `|| true`, `|| :`, `|| help` or `|| echo text` tail, or None for anything else."""
    if not tokens or any(token.kind != WORD or token.substitution or token.variable for token in tokens):
        return None
    words = [token.text for token in tokens]
    if words in (["true"], [":"], ["help"]) or words[0] == "echo":
        return words
    return None


def parse_pipeline_and_redirect(cmd: str) -> tuple[dict[str, Any], str | None]:
    parsed, detail = parse_pipeline_and_redirect_detailed(cmd)
    return parsed, detail.render() if detail else None


def parse_pipeline_and_redirect_detailed(cmd: str) -> tuple[dict[str, Any], ParseErrorDetail | None]:
    """One command, a pipe with its redirects, as the dictionary the executor runs."""
    try:
        lexed = lex(cmd)
    except LexError as exc:
        return {}, shlex_parse_error_detail(cmd, str(exc))
    tokens = lexed.tokens

    # `2>/dev/null` anywhere in the command.
    discard_stderr = False
    kept: list[Token] = []
    for position, token in enumerate(tokens):
        previous = tokens[position - 1] if position else None
        if token.is_op("2>") and position + 1 < len(tokens) and tokens[position + 1].is_word("/dev/null"):
            discard_stderr = True
            continue
        if previous is not None and previous.is_op("2>") and token.is_word("/dev/null"):
            continue
        kept.append(token)
    tokens = kept

    # `cmd || true` and its kin; any other `||` reaches here only when a caller did not split the chain.
    ignore_error = False
    or_fallback: list[str] | None = None
    for position, token in enumerate(tokens):
        if not token.is_op("||"):
            continue
        tail = tokens[position + 1 :]
        or_fallback = _compatible_or_tail(tail)
        if or_fallback is None:
            return {}, unsupported_or_error_detail(lexed.text[tail[0].start :].strip() if tail else "")
        ignore_error = or_fallback in (["true"], [":"])
        tokens = tokens[:position]
        break

    here_string_text = ""
    for position, token in enumerate(tokens):
        if not token.is_op("<<<"):
            continue
        end = position + 1
        while end < len(tokens) and tokens[end].kind == WORD:
            end += 1
        words = tokens[position + 1 : end]
        if position == 0:
            return {}, make_parse_error("missing_here_string_command", "here-string redirect <<< is missing a command before it")
        if not words:
            return {}, make_parse_error("missing_here_string_input", "here-string redirect <<< is missing input text")
        if any(word.substitution for word in words):
            return {}, make_parse_error(
                "unsupported_here_string_substitution",
                "here-string command substitution is not supported.",
                suggestion="Use `cat <file> | <command>`, `echo <text> | <command>`, or `cat <<'EOF' | <command>` instead.",
            )
        here_string_text = " ".join(word.text for word in words) + "\n"
        tokens = tokens[:position] + tokens[end:]
        break

    unsupported = _unsupported_syntax(tokens)
    if unsupported:
        return {}, unsupported

    stdin_text, tokens, heredoc_error = _take_heredoc(lexed, tokens)
    if heredoc_error:
        return {}, heredoc_error
    if not tokens:
        return {"pipeline": [], "redirect": None}, None

    pipeline: list[list[str]] = []
    current: list[str] = []
    redirect: dict[str, Any] | None = None
    merge_stderr = False
    stdin_path: str | None = None
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        following = tokens[idx + 1] if idx + 1 < len(tokens) else None
        if token.is_op("2>&1"):
            merge_stderr = True
            idx += 1
            continue
        if redirect is not None:
            return {}, make_parse_error("trailing_tokens_after_redirect", "trailing tokens after redirect target")
        if token.is_op("<"):
            if following is None or following.kind != WORD:
                return {}, make_parse_error("missing_input_redirect_source", "input redirect < is missing a file")
            if pipeline or stdin_path is not None or stdin_text or here_string_text:
                return {}, make_parse_error(
                    "unsupported_input_redirect",
                    "input redirect < is only supported once, on the first command of a pipe.",
                    suggestion="Use `cat <file> | <command>` instead.",
                )
            stdin_path = following.text
            idx += 2
            continue
        if token.is_op("|"):
            if not current:
                return {}, make_parse_error("empty_command_before_pipe", "empty command before pipe")
            pipeline.append(current)
            current = []
            idx += 1
            continue
        if token.is_op(">", ">>", ">|"):
            if following is None or following.kind != WORD:
                return {}, make_parse_error("missing_redirect_target", "redirect target is missing")
            redirect = {"op": token.text, "path": following.text, "force": token.text == ">|"}
            idx += 2
            if idx < len(tokens) and tokens[idx].is_word("--force"):
                redirect["force"] = True
                idx += 1
            if idx + 1 < len(tokens) and tokens[idx].is_op("<") and tokens[idx + 1].kind == WORD and stdin_path is None and not pipeline:
                stdin_path = tokens[idx + 1].text  # `cmd > out < in`
                idx += 2
            continue
        if token.kind != WORD:
            return {}, make_parse_error("unexpected_operator", f"unexpected `{token.text}` in a command")
        current.append(GlobToken(token.text) if token.glob else token.text)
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
        "or_fallback": or_fallback,
        "stdin_text": stdin_text or here_string_text,
        "stdin_path": stdin_path,
    }, None


def _unsupported_syntax(tokens: list[Token]) -> ParseErrorDetail | None:
    """Shell features that are refused, in a fixed order so one command always gets the same answer."""
    words = [token for token in tokens if token.kind == WORD]
    if any(word.substitution for word in words):
        return make_parse_error(
            "unsupported_command_substitution",
            "command substitution is not supported; use plain commands only",
            suggestion="To pass $(...) or a backtick as text, put the argument in single quotes.",
        )
    variable = next((word.variable for word in words if word.variable), "")
    if variable:
        return make_parse_error(
            "unsupported_variable",
            f"shell variables are not supported: {variable} would be passed as that literal text.",
            suggestion="Write the value itself, or put the argument in single quotes if the text is meant literally.",
        )
    operators = [token.text for token in tokens if token.kind == OP]
    if "<(" in operators or ">(" in operators:
        return make_parse_error(
            "unsupported_process_substitution",
            "process substitution <(...) is not supported.",
            suggestion="Write the inner command's output to a file first (sort a.txt > /workspace/a.sorted), then use that file.",
        )
    if any(operator.startswith("&>") for operator in operators):
        return make_parse_error("&>_not_supported", "&> redirect is not supported; only >, >>, >|, and 2>&1 are supported")
    if any(operator != "2>&1" and (operator[0].isdigit() or operator.startswith(">&")) for operator in operators):
        return make_parse_error(
            "unsupported_general_stderr_redirect",
            "general 1>/2> redirects are not supported.",
            suggestion="Use `2>/dev/null` to discard stderr, `2>&1` to merge stderr into stdout, or remove the stderr redirect tail and run the main command directly.",
        )
    if "&" in operators:
        return make_parse_error(
            "unsupported_background",
            "running a command in the background with & is not supported.",
            suggestion="Run the commands one after another with `;` or `&&`.",
        )
    if "(" in operators or ")" in operators:
        return make_parse_error(
            "unsupported_group_position",
            "a ( ... ) group is only supported as a whole step of a chain, not inside a command.",
            suggestion="Put the group first and pipe or redirect its output: ( a; b ) | sort, ( a; b ) > file.",
        )
    if any(operator in _CHAIN_OPERATORS for operator in operators):
        return make_parse_error("multiple_commands", "more than one command where a single command was expected")
    return None


def _take_heredoc(lexed: Lexed, tokens: list[Token]) -> tuple[str, list[Token], ParseErrorDetail | None]:
    """The heredoc body as stdin text, and the tokens of the command line without it."""
    line_end = next((position for position, token in enumerate(tokens) if token.kind == NEWLINE), len(tokens))
    header, trailing = tokens[:line_end], [token for token in tokens[line_end:] if token.kind != NEWLINE]
    heredocs = [token for token in header if token.kind == HEREDOC]
    if not heredocs:
        # Seen on its own a command has no line breaks left outside quotes; treat one as a space.
        return "", header + trailing, None

    heredoc = heredocs[0]
    if heredoc.delimiter is None:
        name = next((token.text for token in header if token.kind == WORD), "")
        return "", [], invalid_heredoc_error_detail(name)
    if not heredoc.delimiter_quoted and ("$(" in heredoc.body or "`" in heredoc.body):
        # `<<EOF` (unquoted) asks a real shell to expand the body. Nothing is expanded here, so
        # writing the text as it stands would not be what was asked for.
        return "", [], make_parse_error(
            "unsupported_command_substitution",
            "the heredoc body contains $(...) or a backtick, and command substitution is not supported.",
            suggestion=f"To write that text as it is, quote the delimiter: <<'{heredoc.delimiter}' instead of <<{heredoc.delimiter}.",
        )
    if not heredoc.closed:
        return "", [], make_parse_error("missing_heredoc_terminator", f"heredoc terminator not found: {heredoc.delimiter}")
    if len(heredocs) > 1:
        return "", [], make_parse_error("multiple_heredocs", "multiple heredocs are not supported")
    if trailing and any(token.kind == HEREDOC for token in trailing):
        return "", [], make_parse_error(
            "multiple_heredoc_write_blocks",
            "multiple heredoc write blocks in a single raw command are not supported.",
            suggestion="Split them into two commands with `;` or `&&`.",
            example="Template: `cat <<'EOF' >| /workspace/a ... EOF ; cat <<'EOF' >| /workspace/b ... EOF`",
        )
    if trailing:
        first = lexed.text[trailing[0].start :].splitlines()[0].strip()
        return "", [], make_parse_error(
            "commands_after_heredoc",
            f"nothing may follow the heredoc terminator `{heredoc.delimiter}` in the same command.",
            suggestion=f"The heredoc was not written. Send it on its own, then `{first[:80]}` as a separate command.",
        )
    return heredoc.body, [token for token in header if token.kind != HEREDOC], None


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
