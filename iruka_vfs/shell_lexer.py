"""One scan of a command line into tokens: words, operators, newlines and heredocs.

Everything that has to know whether a character is quoted asks this module. The parser
(`command_parser.py`) works on the tokens only, so a quoted `|`, `>` or `;` can no longer be
taken for an operator by one step after another step saw it as text.

This is a subset of POSIX shell lexing: no aliases, no `$'...'`, no comments.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

WORD, OP, NEWLINE, HEREDOC = "word", "op", "newline", "heredoc"

_VARIABLE = re.compile(r"\$(?:\{[^}]*\}|[A-Za-z_][A-Za-z0-9_]*)")
_FD_REDIRECT = re.compile(r"\d+>(?:>|&\d+)?")
_OUTPUT_TO_FD = re.compile(r">&\d+")
_WORD_BREAK = frozenset(" \t\n|&;<>")
# After one of these a new command starts: `(` opens a group there and `{` is a group word.
COMMAND_SEPARATORS = frozenset({"&&", "||", ";", "|", "("})


class LexError(ValueError):
    """The text cannot be split into tokens; the message is the one shlex used to give."""


@dataclass
class Token:
    kind: str
    text: str  # a word after quote removal, or the operator itself
    start: int
    end: int
    quoted: bool = False  # any part of the word was quoted or escaped
    glob: bool = False  # an unquoted * or ?
    substitution: bool = False  # $( or a backtick that a shell would run
    variable: str = ""  # the first $NAME a shell would expand
    command_start: bool = False  # the first token of a command
    # heredoc only
    delimiter: str | None = None
    delimiter_quoted: bool = False
    body: str = ""
    closed: bool = False
    body_start: int = 0
    body_end: int = 0

    def is_op(self, *texts: str) -> bool:
        return self.kind == OP and self.text in texts

    def is_word(self, text: str | None = None) -> bool:
        return self.kind == WORD and (text is None or (self.text == text and not self.quoted))


@dataclass
class Lexed:
    text: str  # the source with \r\n normalised; token positions refer to it
    tokens: list[Token]
    continuations: list[int]  # positions of a backslash-newline between words


def lex(source: str) -> Lexed:
    text = source.replace("\r\n", "\n")
    size = len(text)
    tokens: list[Token] = []
    continuations: list[int] = []
    pending: list[Token] = []  # heredocs whose body starts after the current line
    depth = 0
    command_start = True
    index = 0

    def read_word(position: int) -> Token:
        parts: list[str] = []
        token = Token(WORD, "", position, position)
        while position < size:
            char = text[position]
            if char in _WORD_BREAK or (char == ")" and depth > 0):
                break
            if char == "\\":
                if position + 1 >= size:
                    raise LexError("No escaped character")
                if text[position + 1] != "\n":
                    parts.append(text[position + 1])
                    token.quoted = True
                position += 2
                continue
            if char == "'":
                close = text.find("'", position + 1)
                if close < 0:
                    raise LexError("No closing quotation")
                parts.append(text[position + 1 : close])
                token.quoted = True
                position = close + 1
                continue
            if char == '"':
                token.quoted = True
                position += 1
                while True:
                    if position >= size:
                        raise LexError("No closing quotation")
                    char = text[position]
                    if char == '"':
                        position += 1
                        break
                    if char == "\\" and position + 1 < size:
                        following = text[position + 1]
                        if following in '"\\$`':
                            parts.append(following)
                        elif following != "\n":
                            parts.append(char + following)
                        position += 2
                        continue
                    position = _note_expansion(token, text, position)
                    parts.append(char)
                    position += 1
                continue
            if char in "*?":
                token.glob = True
            position = _note_expansion(token, text, position)
            parts.append(char)
            position += 1
        token.text = "".join(parts)
        token.end = position
        return token

    def read_bodies(position: int) -> int:
        for heredoc in pending:
            heredoc.body_start = position
            if heredoc.delimiter is None:
                heredoc.body_end = position
                continue
            lines: list[str] = []
            while position < size:
                stop = text.find("\n", position)
                stop = size if stop < 0 else stop
                line = text[position:stop]
                position = min(stop + 1, size)
                if line.rstrip("\r") == heredoc.delimiter:
                    heredoc.closed = True
                    break
                lines.append(line + "\n")
            heredoc.body = "".join(lines)
            heredoc.body_end = position
        pending.clear()
        return position

    while index < size:
        char = text[index]
        if char == "\n":
            tokens.append(Token(NEWLINE, "\n", index, index + 1))
            index += 1
            if pending:
                index = read_bodies(index)
            command_start = True
            continue
        if char in " \t":
            index += 1
            continue
        if char == "\\" and text[index + 1 : index + 2] == "\n":
            continuations.append(index)
            index += 2
            continue

        operator = _operator_at(text, index, command_start=command_start, depth=depth)
        if operator == "<<":
            end = index + 2
            if text[end : end + 1] == "-":
                end += 1
            while text[end : end + 1] in (" ", "\t") and end < size:
                end += 1
            heredoc = Token(HEREDOC, "<<", index, end)
            if end < size and text[end] not in _WORD_BREAK:
                word = read_word(end)
                heredoc.delimiter = word.text
                heredoc.delimiter_quoted = word.quoted
                heredoc.end = word.end
            heredoc.body_start = heredoc.body_end = size
            tokens.append(heredoc)
            pending.append(heredoc)
            index = heredoc.end
            command_start = False
            continue
        if operator:
            token = Token(OP, operator, index, index + len(operator), command_start=command_start)
            tokens.append(token)
            index = token.end
            if operator == "(":
                depth += 1
            elif operator == ")":
                depth -= 1
            command_start = operator in COMMAND_SEPARATORS
            continue

        word = read_word(index)
        word.command_start = command_start
        tokens.append(word)
        index = word.end
        # `{` opens a group: what follows it is again the start of a command.
        command_start = command_start and word.is_word("{")

    if pending:
        read_bodies(size)
    return Lexed(text, tokens, continuations)


def _note_expansion(token: Token, text: str, position: int) -> int:
    """Record what a shell would expand at this unescaped character; the position is unchanged."""
    char = text[position]
    if char == "`" or text.startswith("$(", position):
        token.substitution = True
    elif char == "$" and not token.variable:
        found = _VARIABLE.match(text, position)
        if found:
            token.variable = found.group(0)
    return position


def _operator_at(text: str, index: int, *, command_start: bool, depth: int) -> str:
    char = text[index]
    if char == "&":
        if text.startswith("&&", index):
            return "&&"
        if text.startswith("&>", index):
            return "&>>" if text.startswith("&>>", index) else "&>"
        return "&"
    if char == "|":
        return "||" if text.startswith("||", index) else "|"
    if char == ";":
        return ";"
    if char == ">":
        for operator in (">>", ">|", ">("):
            if text.startswith(operator, index):
                return operator
        found = _OUTPUT_TO_FD.match(text, index)
        return found.group(0) if found else ">"
    if char == "<":
        for operator in ("<<<", "<<", "<("):
            if text.startswith(operator, index):
                return operator
        return "<"
    if char == "(" and command_start:
        return "("
    if char == ")" and depth > 0:
        return ")"
    if char.isdigit():
        found = _FD_REDIRECT.match(text, index)
        if found:
            return found.group(0)
    return ""
