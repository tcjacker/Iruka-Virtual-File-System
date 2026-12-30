from __future__ import annotations

import fnmatch
import re
from collections.abc import Iterable, Iterator
from contextlib import nullcontext

from sqlalchemy.orm import Session

from iruka_vfs.constants import REGEX_META_CHARS
from iruka_vfs.limits import check_search_deadline, check_search_pattern
from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error
from iruka_vfs.models import VirtualCommandResult
from iruka_vfs.runtime.char_classes import expand_char_classes
from iruka_vfs.runtime.find_expression import FindExpression


def safe_compile(pattern: str, *, ignore_case: bool = False) -> re.Pattern[str] | None:
    try:
        pattern = expand_char_classes(pattern)
    except ValueError:
        return None
    check_search_pattern(pattern)
    try:
        return re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error:
        return None


def _line_matches(line: str, pattern: str, regex: re.Pattern[str] | None, *, invert_match: bool) -> bool:
    check_search_deadline()
    hit = bool(regex.search(line)) if regex else pattern.lower() in line.lower()
    return not hit if invert_match else hit


def search_text_lines(text: str, pattern: str, *, invert_match: bool = False, ignore_case: bool = False) -> list[str]:
    regex = safe_compile(pattern, ignore_case=ignore_case)
    matches: list[str] = []
    for line in text.splitlines():
        if _line_matches(line, pattern, regex, invert_match=invert_match):
            matches.append(line)
    return matches


def count_text_matches(text: str, pattern: str, *, invert_match: bool = False) -> int:
    return len(search_text_lines(text, pattern, invert_match=invert_match))


def search_nodes(db: Session, workspace_id: int, node, pattern: str, *, invert_match: bool = False, ignore_case: bool = False) -> list[str]:
    from iruka_vfs.cache.ops import get_node_content

    regex = safe_compile(pattern, ignore_case=ignore_case)
    file_nodes = collect_files_for_search(db, workspace_id, node, pattern=pattern, regex=regex)
    matches: list[str] = []
    for item in file_nodes:
        content_text = get_node_content(db, item)
        for i, line in enumerate(content_text.splitlines(), start=1):
            if _line_matches(line, pattern, regex, invert_match=invert_match):
                matches.append(f"{search_display_path(db, item)}:{i}:{line}")
    return matches


def search_matching_file_paths(db: Session, workspace_id: int, node, pattern: str, *, invert_match: bool = False, ignore_case: bool = False) -> list[str]:
    from iruka_vfs.cache.ops import get_node_content

    regex = safe_compile(pattern, ignore_case=ignore_case)
    file_nodes = collect_files_for_search(db, workspace_id, node, pattern=pattern, regex=regex)
    matches: list[str] = []
    for item in file_nodes:
        content_text = get_node_content(db, item)
        file_hit = False
        for line in content_text.splitlines():
            if _line_matches(line, pattern, regex, invert_match=invert_match):
                file_hit = True
                break
        if file_hit:
            matches.append(search_display_path(db, item))
    return matches


def search_match_counts(db: Session, workspace_id: int, node, pattern: str, *, invert_match: bool = False, ignore_case: bool = False) -> list[tuple[str, int]]:
    from iruka_vfs.cache.ops import get_node_content

    regex = safe_compile(pattern, ignore_case=ignore_case)
    file_nodes = collect_files_for_search(db, workspace_id, node, pattern=pattern, regex=regex)
    counts: list[tuple[str, int]] = []
    for item in file_nodes:
        content_text = get_node_content(db, item)
        match_count = 0
        for line in content_text.splitlines():
            if _line_matches(line, pattern, regex, invert_match=invert_match):
                match_count += 1
        if match_count:
            counts.append((search_display_path(db, item), match_count))
    return counts


def search_display_path(db: Session, node) -> str:
    from iruka_vfs.pathing.resolution import node_path as _node_path

    if node.parent_id is None and node.name.startswith("/"):
        return node.name
    return _node_path(db, node)


def exec_find(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.cache.ops import get_node_content
    from iruka_vfs.pathing.resolution import list_children, node_path as _node_path, resolve_path
    from iruka_vfs.runtime.executor import exec_argv

    try:
        expression = FindExpression(args)
    except ValueError as exc:
        return VirtualCommandResult("", f"find: {exc}", 1, {})

    target = expression.target
    node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
    if not node:
        return VirtualCommandResult("", format_missing_path_error("find", target, directory_style=True, db=db, session=session), 1, {})

    root_path = _node_path(db, node)

    def shown(path: str) -> str:
        # Paths are printed the way the start was written, as find does: `find src` gives
        # src/app.py and `find .` gives ./src/app.py, so the output can be cut or compared
        # against the same prefix. An absolute start gives absolute paths.
        if target.startswith("/"):
            return path
        below = path[len(root_path.rstrip("/")) :]
        return (target.rstrip("/") or target) + below if below else target

    def matches_entry(item, text: str, removed_ids: set[int] | None = None) -> bool:
        def is_empty() -> bool:
            if item.node_type == "dir":
                children = list_children(db, session.workspace_id, int(item.id))
                return not children if not removed_ids else all(int(child.id) in removed_ids for child in children)
            return get_node_content(db, item) == ""

        return expression.matches(text, item.node_type, is_empty)

    entries = _walk_find(db, session.workspace_id, node, max_depth=expression.max_depth)
    candidates = ((path, item) for path, item, depth in entries if depth >= expression.min_depth)
    if expression.action == "-delete":
        return _run_find_delete(db, session, reversed(list(candidates)), shown, matches_entry)

    matches = []
    for path, item in candidates:
        text = shown(path)
        if matches_entry(item, text):
            matches.append(text)
    if expression.sort_paths:
        matches.sort()
    if expression.action == "-print0":
        return VirtualCommandResult(
            "".join(path + "\0" for path in matches), "", 0,
            {"path": root_path, "match_count": len(matches), "no_trailing_newline": True},
        )
    printf_format = expression.printf_format
    if printf_format is not None:
        start = target.rstrip("/") or target

        def formatted(text: str) -> str:
            values = {
                "p": text,
                "f": text.rstrip("/").rsplit("/", 1)[-1] or text,
                "P": text[len(start) :].lstrip("/") if text != start else "",
                "h": text.rsplit("/", 1)[0] if "/" in text.rstrip("/") else ".",
                "%": "%",
            }
            line = re.sub(r"%(.)", lambda found: values[found.group(1)], printf_format)
            return line.replace("\\n", "\n").replace("\\t", "\t")

        return VirtualCommandResult(
            "".join(formatted(text) for text in matches).rstrip("\n"), "", 0, {"path": root_path, "match_count": len(matches)}
        )
    exec_tokens = expression.exec_tokens
    if exec_tokens is not None and expression.exec_batch:
        if not matches:
            return VirtualCommandResult("", "", 0, {"path": root_path, "match_count": 0})
        argv: list[str] = []
        for token in exec_tokens:
            argv.extend(matches if token == "{}" else [token])
        return exec_argv(db, session, argv, input_text="")
    if exec_tokens is not None:
        return _run_find_exec(
            db,
            session,
            matches,
            exec_tokens,
            root_path=root_path,
            name_patterns=expression.name_patterns,
            type_filter=expression.type_filter,
        )
    return VirtualCommandResult(
        "\n".join(matches),
        "",
        0,  # finding nothing is not a failure for find
        {
            "path": root_path,
            "match_count": len(matches),
            "name_patterns": expression.name_patterns,
            "type_filter": expression.type_filter,
        },
    )


def _run_find_delete(db: Session, session, candidates: Iterable[tuple[str, object]], shown, matches_entry) -> VirtualCommandResult:
    """Plan in postorder so -empty sees earlier removals, then publish one tree."""
    from iruka_vfs.pathing.resolution import list_children
    from iruka_vfs.runtime.filesystem import delete_nodes
    from iruka_vfs.service_ops.file_api import allow_write_path

    removed: list[str] = []
    removed_ids: set[int] = set()
    doomed = []
    kept: list[str] = []
    for path, node in candidates:
        if not matches_entry(node, shown(path), removed_ids):
            continue
        allowed, deny_reason = allow_write_path(db, session, path)
        if not allowed or node.parent_id is None or path.rstrip("/") in ("", "/workspace"):
            kept.append(f"find: cannot delete {path}: {deny_reason or 'it is the workspace root'}")
            continue
        if int(node.id) == int(session.cwd_node_id):
            kept.append(f"find: cannot delete {path}: it is the current directory. Run cd /workspace first.")
            continue
        if node.node_type == "dir" and any(
            int(child.id) not in removed_ids for child in list_children(db, session.workspace_id, int(node.id))
        ):
            kept.append(f"find: cannot delete {path}: directory not empty")
            continue
        doomed.append(node)
        removed_ids.add(int(node.id))
        removed.append(path)
    delete_nodes(db, doomed)
    removed.sort()
    return VirtualCommandResult(
        "\n".join(f"removed {path}" for path in removed), "\n".join(kept), 1 if kept else 0, {"removed_paths": removed}
    )


def _run_find_exec(
    db: Session,
    session,
    matches: list[str],
    exec_tokens: list[str],
    *,
    root_path: str,
    name_patterns: list[str],
    type_filter: str | None,
) -> VirtualCommandResult:
    from iruka_vfs.runtime.executor import exec_argv

    stdout_lines: list[str] = []
    nested_results: list[dict[str, object]] = []
    for matched_path in matches:
        # {} is replaced wherever it stands, also inside an argument such as {}.bak.
        argv = [token.replace("{}", matched_path) for token in exec_tokens]
        result = exec_argv(db, session, argv, input_text="")
        nested_results.append({"argv": argv, "exit_code": result.exit_code, "artifacts": result.artifacts})
        # Exit 1 with nothing on stderr is "no match in this file". Exit 1 with a message is
        # an error (an option the command does not have), and must not pass for no match.
        no_match = result.exit_code == 1 and not result.stderr and argv[0] in {"grep", "rg"}
        if result.exit_code == 0 or no_match:
            # A silent command still succeeded. Keep repeated lines too, e.g. grep -c
            # prints one count for each file even when several counts are zero.
            stdout_lines.extend(result.stdout.splitlines())
            continue
        return VirtualCommandResult(
            result.stdout,
            result.stderr,
            result.exit_code,
            {
                "path": root_path,
                "match_count": len(matches),
                "name_patterns": list(name_patterns),
                "type_filter": type_filter,
                "exec": exec_tokens,
                "exec_results": nested_results,
            },
        )

    return VirtualCommandResult(
        "\n".join(stdout_lines),
        "",
        0,
        {
            "path": root_path,
            "match_count": len(matches),
            "name_patterns": list(name_patterns),
            "type_filter": type_filter,
            "exec": exec_tokens,
            "exec_results": nested_results,
        },
    )


def collect_files_for_search(
    db: Session,
    workspace_id: int,
    node,
    *,
    pattern: str,
    regex: re.Pattern[str] | None,
) -> list:
    from iruka_vfs.dependencies import get_vfs_dependencies
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories
    from iruka_vfs.mirror.context import effective_tenant_key
    from iruka_vfs.mirror.serialization import get_workspace_mirror
    from iruka_vfs.pathing.resolution import node_path as _node_path

    mirror = get_workspace_mirror(workspace_id, tenant_key=getattr(node, "tenant_id", None))
    if mirror:
        with mirror.lock:
            if node.node_type == "file":
                return [mirror.nodes.get(int(node.id), node)]
            return collect_files(db, workspace_id, int(node.id))
    bind = db.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect_name != "postgresql":
        return [node] if node.node_type == "file" else collect_files(db, workspace_id, node.id)

    ignore_case = bool(regex is not None and regex.flags & re.IGNORECASE)
    literal = not REGEX_META_CHARS.search(pattern)
    base_path = _node_path(db, node)
    root_id = int(node.id)
    tenant_key = effective_tenant_key(getattr(node, "tenant_id", None))

    rows = resolve_vfs_repositories().node.search_subtree_files(
        db,
        tenant_key=tenant_key,
        workspace_id=workspace_id,
        root_id=root_id,
        pattern=pattern,
        # The SQL prefilter is a substring test, so it is only used for a pattern without
        # regex syntax; with -i (or an invalid regex, matched as text) it ignores case.
        use_case_insensitive=regex is None or (ignore_case and literal),
        use_literal_case_sensitive=regex is not None and literal and not ignore_case,
    )

    out: list = []
    for row in rows:
        rel_path = str(row["rel_path"] or "")
        virtual_path = base_path if not rel_path else f"{base_path.rstrip('/')}/{rel_path}" if base_path != "/" else f"/{rel_path}"
        out.append(
            get_vfs_dependencies().VirtualFileNode(
                id=int(row["id"]),
                tenant_id=tenant_key,
                workspace_id=workspace_id,
                parent_id=None,
                name=virtual_path,
                node_type="file",
                content_text=str(row["content_text"] or ""),
                version_no=1,
            )
        )
    return out


def find_paths(
    db: Session,
    workspace_id: int,
    node,
    *,
    name_pattern: str | None = None,
    node_type: str | None = None,
    max_depth: int | None = None,
) -> list[str]:
    """Paths under ``node`` (itself included, at depth 0), down to ``max_depth`` levels."""
    return [
        path
        for path, item, _ in _walk_find(db, workspace_id, node, max_depth=max_depth)
        if (not node_type or item.node_type == node_type)
        and (name_pattern is None or fnmatch.fnmatchcase(str(item.name or ""), name_pattern))
    ]


def _walk_find(db: Session, workspace_id: int, node, *, max_depth: int | None) -> Iterator[tuple[str, object, int]]:
    """Yield absolute paths, nodes and depths in tree order, without resolving each path again."""
    from iruka_vfs.mirror.indexing import mirror_node_path_locked
    from iruka_vfs.mirror.serialization import get_workspace_mirror
    from iruka_vfs.pathing.resolution import list_children, node_path

    mirror = get_workspace_mirror(workspace_id, tenant_key=getattr(node, "tenant_id", None))
    with mirror.lock if mirror else nullcontext():
        if mirror:
            node = mirror.nodes.get(int(node.id), node)
            start = mirror_node_path_locked(mirror, node)
        else:
            start = node_path(db, node)
        stack = [(start, node, 0)]
        while stack:
            path, item, depth = stack.pop()
            yield path, item, depth
            if item.node_type != "dir" or depth == max_depth:
                continue
            if mirror:
                children = [mirror.nodes[key] for key in mirror.children_by_parent.get(int(item.id), [])]
                children.sort(key=lambda child: str(child.name))
            else:
                children = list_children(db, workspace_id, int(item.id))
            for child in reversed(children):
                stack.append((f"{path.rstrip('/')}/{child.name}", child, depth + 1))


def collect_files(db: Session, workspace_id: int, parent_id: int) -> list:
    from iruka_vfs.mirror.serialization import get_workspace_mirror
    from iruka_vfs.pathing.resolution import list_children

    mirror = get_workspace_mirror(workspace_id)
    if mirror:
        with mirror.lock:
            out: list = []
            stack = [parent_id]
            while stack:
                node_id = stack.pop()
                for child_id in mirror.children_by_parent.get(node_id, []):
                    child = mirror.nodes[child_id]
                    if child.node_type == "file":
                        out.append(child)
                    else:
                        stack.append(child.id)
            return out
    out: list = []
    stack = [parent_id]
    while stack:
        node_id = stack.pop()
        children = list_children(db, workspace_id, node_id)
        for child in children:
            if child.node_type == "file":
                out.append(child)
            else:
                stack.append(child.id)
    return out
