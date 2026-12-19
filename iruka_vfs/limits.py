from __future__ import annotations

import re
import time
from contextlib import contextmanager
from contextvars import ContextVar

from iruka_vfs import constants

try:  # Python 3.11+
    import re._constants as _sre_constants
    import re._parser as _sre_parser
except ImportError:  # pragma: no cover - older layouts
    import sre_constants as _sre_constants  # type: ignore[no-redef]
    import sre_parse as _sre_parser  # type: ignore[no-redef]


class WorkspaceLimitError(ValueError):
    """A request went past a configured limit. Shell commands turn it into exit code 1."""


_REPEAT_OPS = {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}
# A group repeated at least this many times is treated like an open-ended one when it
# contains an open-ended repetition: (.*a){20} backtracks as badly as (.*a)+.
_REPEATED_GROUP_MIN = 4
_SEARCH_DEADLINE: ContextVar[float | None] = ContextVar("vfs_search_deadline", default=None)


def check_file_size(path_label: str, content: str) -> None:
    """Raise if ``content`` is larger than ``VFS_MAX_FILE_BYTES``."""
    limit = int(constants.VFS_MAX_FILE_BYTES)
    if limit <= 0 or len(content) * 4 <= limit:
        return
    size = len(content.encode("utf-8"))
    if size > limit:
        raise WorkspaceLimitError(
            f"file too large: {path_label} would be {size} bytes, limit is {limit} bytes (VFS_MAX_FILE_BYTES)"
        )


def check_workspace_totals(mirror, *, added_nodes: int = 0, added_chars: int = 0) -> None:
    """Raise if a change would take the whole workspace past its node or size limit.

    Call it before applying a change that adds a node or makes a file longer. A change
    that shrinks the workspace, or leaves its size alone, is never refused.
    """
    node_limit = int(constants.VFS_MAX_WORKSPACE_NODES)
    if node_limit > 0 and added_nodes > 0:
        node_count = len(mirror.nodes) + int(added_nodes)
        if node_count > node_limit:
            raise WorkspaceLimitError(
                f"workspace too large: it would hold {node_count} files and directories, "
                f"limit is {node_limit} (VFS_MAX_WORKSPACE_NODES)"
            )
    byte_limit = int(constants.VFS_MAX_WORKSPACE_BYTES)
    if byte_limit <= 0 or added_chars <= 0:
        return
    total_chars = sum(len(node.content_text or "") for node in mirror.nodes.values()) + int(added_chars)
    # A character is at most 4 bytes in UTF-8, so this cheap bound settles most calls.
    if total_chars * 4 <= byte_limit:
        return
    if total_chars <= byte_limit:
        current_bytes = sum(len((node.content_text or "").encode("utf-8")) for node in mirror.nodes.values())
        # added_chars is a character count; treat it as bytes at the low end so that an
        # ASCII workspace is measured exactly and nothing under the limit is refused.
        if current_bytes + int(added_chars) <= byte_limit:
            return
        total = current_bytes + int(added_chars)
    else:
        total = total_chars
    raise WorkspaceLimitError(
        f"workspace too large: it would hold at least {total} bytes of file content, "
        f"limit is {byte_limit} bytes (VFS_MAX_WORKSPACE_BYTES)"
    )


def cap_output(text: str) -> tuple[str, dict[str, int] | None]:
    """Cut command output to ``VFS_COMMAND_MAX_OUTPUT_CHARS`` and say so at the end."""
    limit = int(constants.VFS_COMMAND_MAX_OUTPUT_CHARS)
    if limit <= 0 or len(text) <= limit:
        return text, None
    notice = (
        f"\n[output truncated: showing the first {limit} of {len(text)} characters; "
        "narrow it with head, tail, sed -n 'START,ENDp' or rg]"
    )
    return text[:limit] + notice, {"total_chars": len(text), "returned_chars": limit}


def shorten_for_log(text: str) -> str:
    """Keep log lines small and keep file content out of them."""
    limit = int(constants.VFS_FAILURE_LOG_MAX_CHARS)
    value = str(text or "")
    if limit <= 0 or len(value) <= limit:
        return value
    return f"{value[:limit]}... [{len(value) - limit} more chars]"


def _has_nested_unbounded_repeat(items, inside_repeat: bool) -> bool:
    """True when an open-ended repetition sits inside a group that itself repeats."""
    for op, argument in items:
        name = str(op)
        if name in _REPEAT_OPS:
            _low, high, body = argument
            unbounded = high == _sre_constants.MAXREPEAT
            if unbounded and inside_repeat:
                return True
            repeats = unbounded or int(high) >= _REPEATED_GROUP_MIN
            if _has_nested_unbounded_repeat(body, inside_repeat or repeats):
                return True
        elif name == "SUBPATTERN":
            if _has_nested_unbounded_repeat(argument[3], inside_repeat):
                return True
        elif name == "BRANCH":
            if any(_has_nested_unbounded_repeat(branch, inside_repeat) for branch in argument[1]):
                return True
        elif name in {"ASSERT", "ASSERT_NOT"}:
            if _has_nested_unbounded_repeat(argument[1], inside_repeat):
                return True
        elif name == "ATOMIC_GROUP":
            if _has_nested_unbounded_repeat(argument, inside_repeat):
                return True
        elif name == "GROUPREF_EXISTS":
            for branch in argument[1:]:
                if branch is not None and _has_nested_unbounded_repeat(branch, inside_repeat):
                    return True
    return False


def check_search_pattern(pattern: str) -> None:
    """Reject patterns that are too long or shaped like the classic backtracking blow-up.

    The check is a heuristic: it refuses a repetition nested inside another repetition,
    such as ``(a+)+`` or ``(.*a){20}``. That also refuses some harmless patterns, and it does not catch
    every slow one (overlapping alternatives like ``(a|aa)+`` pass); the search time
    budget is the backstop for those across lines, not within a single line.
    """
    limit = int(constants.VFS_REGEX_MAX_PATTERN_CHARS)
    if limit > 0 and len(pattern) > limit:
        raise WorkspaceLimitError(
            f"search pattern too long: {len(pattern)} characters, limit is {limit} (VFS_REGEX_MAX_PATTERN_CHARS)"
        )
    if not constants.VFS_REGEX_REJECT_NESTED_REPEAT:
        return
    try:
        parsed = _sre_parser.parse(pattern)
    except (re.error, RecursionError, OverflowError):
        return
    if _has_nested_unbounded_repeat(parsed, False):
        raise WorkspaceLimitError(
            "search pattern rejected: a repetition nested inside another repetition, like (a+)+, "
            "can take exponential time. Remove the inner or outer repetition, or search for a literal string."
        )


@contextmanager
def search_time_budget():
    """Give the searches run inside the block a shared deadline."""
    budget = float(constants.VFS_SEARCH_TIME_BUDGET_SECONDS)
    token = _SEARCH_DEADLINE.set(time.monotonic() + budget if budget > 0 else None)
    try:
        yield
    finally:
        _SEARCH_DEADLINE.reset(token)


def check_search_deadline() -> None:
    deadline = _SEARCH_DEADLINE.get()
    if deadline is not None and time.monotonic() > deadline:
        raise WorkspaceLimitError(
            f"search stopped: it ran past {constants.VFS_SEARCH_TIME_BUDGET_SECONDS:g}s "
            "(VFS_SEARCH_TIME_BUDGET_SECONDS). Narrow the path or simplify the pattern."
        )


__all__ = [
    "WorkspaceLimitError",
    "cap_output",
    "check_file_size",
    "check_workspace_totals",
    "check_search_deadline",
    "check_search_pattern",
    "search_time_budget",
    "shorten_for_log",
]
