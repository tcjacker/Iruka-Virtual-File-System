from __future__ import annotations

import fnmatch
import re

from sqlalchemy.orm import Session

from iruka_vfs.constants import REGEX_META_CHARS
from iruka_vfs.limits import check_search_deadline, check_search_pattern
from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error
from iruka_vfs.models import VirtualCommandResult
from iruka_vfs.runtime.char_classes import expand_char_classes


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

    target = "."
    name_patterns: list[str] = []
    types: set[str] | None = None
    printf_format: str | None = None
    exec_tokens: list[str] | None = None
    exec_batch = False
    max_depth: int | None = None
    min_depth = 0
    delete = False
    negate_next = False
    predicates: list[tuple[str, str]] = []
    predicates_all: list[tuple[str, str]] = []  # every one of these must hold
    excluded: list[tuple[str, str]] = []
    positional: list[str] = []
    idx = 0

    while idx < len(args):
        token = args[idx]
        if token in {"-name", "-iname", "-path", "-wholename"}:
            if idx + 1 >= len(args):
                return VirtualCommandResult("", f"find: missing pattern after {token}", 1, {})
            kind = "path" if token in {"-path", "-wholename"} else token[1:]
            (excluded if negate_next else predicates).append((kind, str(args[idx + 1])))
            if token == "-name" and not negate_next:
                name_patterns.append(str(args[idx + 1]))
            negate_next = False
            idx += 2
            continue
        if token in {"-not", "!"}:
            negate_next = True
            idx += 1
            continue
        if token == "-mindepth":
            raw_depth = str(args[idx + 1]) if idx + 1 < len(args) else ""
            if not raw_depth.isdigit():
                return VirtualCommandResult("", "find: -mindepth needs a number", 1, {})
            min_depth = int(raw_depth)
            idx += 2
            continue
        if token in {"-print", "-print0"}:  # one path per line either way; xargs -0 reads lines too
            idx += 1
            continue
        if token == "-empty":
            (excluded if negate_next else predicates_all).append(("empty", ""))
            negate_next = False
            idx += 1
            continue
        if token == "-delete":
            delete = True
            idx += 1
            continue
        if token == "-type":
            if idx + 1 >= len(args):
                return VirtualCommandResult("", "find: missing type after -type", 1, {})
            raw_type = str(args[idx + 1])
            wanted = set(raw_type.split(","))
            if not wanted <= set("fdlpsbc"):
                return VirtualCommandResult("", f"find: unsupported -type value: {raw_type}", 1, {})
            # The workspace holds files and directories only: l (and p, s, b, c) match nothing,
            # so `-type f -o -type l` is the files.
            types = (types or set()) | {"file" for kind in wanted if kind == "f"} | {"dir" for kind in wanted if kind == "d"}
            idx += 2
            continue
        if token == "-printf":
            if idx + 1 >= len(args):
                return VirtualCommandResult("", "find: missing format after -printf", 1, {})
            printf_format = str(args[idx + 1])
            unknown = [found for found in re.findall(r"%(.?)", printf_format) if found not in {"p", "f", "P", "h", "%"}]
            if unknown:
                return VirtualCommandResult(
                    "", f"find: unsupported -printf directive %{unknown[0]}. Supported: %p (path), %P (path below the start), %f (name), %h (directory)", 1, {}
                )
            idx += 2
            continue
        if token == "-maxdepth":
            raw_depth = args[idx + 1] if idx + 1 < len(args) else ""
            if not raw_depth.isdigit():
                return VirtualCommandResult("", "find: -maxdepth needs a number, for example: find /workspace -maxdepth 2", 1, {})
            max_depth = int(raw_depth)
            idx += 2
            continue
        if token == "-exec":
            if exec_tokens is not None:
                return VirtualCommandResult("", "find: only a single -exec clause is supported", 1, {})
            end_idx = idx + 1
            while end_idx < len(args) and args[end_idx] not in {";", "+"}:
                end_idx += 1
            exec_batch = end_idx < len(args) and args[end_idx] == "+"
            if end_idx >= len(args):
                return VirtualCommandResult(
                    "",
                    "find: missing ';' terminator for -exec. Example: find /workspace -type f -exec grep -l TODO {} \\;",
                    1,
                    {},
                )
            exec_tokens = args[idx + 1 : end_idx]
            if not exec_tokens:
                return VirtualCommandResult("", "find: missing command after -exec", 1, {})
            idx = end_idx + 1
            continue
        if token in {"(", ")"}:
            idx += 1
            continue
        if token == "-o":
            idx += 1
            continue
        if token.startswith("-"):
            return VirtualCommandResult("", f"find: unsupported option: {token}", 1, {})
        positional.append(token)
        idx += 1

    if positional:
        if len(positional) > 1:
            return VirtualCommandResult("", "find: only a single search root is supported", 1, {})
        target = positional[0]

    node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
    if not node:
        return VirtualCommandResult("", format_missing_path_error("find", target, directory_style=True, db=db, session=session), 1, {})

    root_path = _node_path(db, node)
    type_filter = next(iter(types)) if types is not None and len(types) == 1 else None
    matches = [] if types == set() else find_paths(db, session.workspace_id, node, node_type=type_filter, max_depth=max_depth)

    def fits(kind: str, pattern: str, path: str) -> bool:
        name = path.rstrip("/").rsplit("/", 1)[-1] or "/"
        if kind == "name":
            return fnmatch.fnmatchcase(name, pattern)
        if kind == "iname":
            return fnmatch.fnmatchcase(name.lower(), pattern.lower())
        if kind == "empty":
            found = resolve_path(db, session.workspace_id, session.cwd_node_id, path)
            if found is None:
                return False
            if found.node_type == "dir":
                return not list_children(db, session.workspace_id, int(found.id))
            return get_node_content(db, found) == ""
        return fnmatch.fnmatchcase(path, pattern)

    def depth(path: str) -> int:
        below = path[len(root_path.rstrip("/")) :].strip("/")
        return len(below.split("/")) if below else 0

    def shown(path: str) -> str:
        # Paths are printed the way the start was written, as find does: `find src` gives
        # src/app.py and `find .` gives ./src/app.py, so the output can be cut or compared
        # against the same prefix. An absolute start gives absolute paths.
        if target.startswith("/"):
            return path
        below = path[len(root_path.rstrip("/")) :]
        return (target.rstrip("/") or target) + below if below else target

    found = [
        (path, shown(path))
        for path in matches
        if depth(path) >= min_depth
    ]
    found = [
        (path, text)
        for path, text in found
        if (not predicates or any(fits(kind, pattern, text) for kind, pattern in predicates))
        and all(fits(kind, pattern, text) for kind, pattern in predicates_all)
        and not any(fits(kind, pattern, text) for kind, pattern in excluded)
    ]
    if predicates:
        found.sort(key=lambda item: item[1])
    if delete:
        # By absolute path: the checks that protect the workspace root compare against it.
        return _run_find_delete(db, session, [path for path, _ in found])
    matches = [text for _, text in found]
    if printf_format is not None and exec_tokens is None:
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
    if exec_tokens is not None and exec_batch:
        if "{}" not in exec_tokens:
            return VirtualCommandResult("", "find: -exec command must include {}", 1, {})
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
            root_path=_node_path(db, node),
            name_patterns=name_patterns,
            type_filter=type_filter,
        )
    if not matches:
        return VirtualCommandResult(
            "",
            "",
            0,  # finding nothing is not a failure for find, so `find ... && next` goes on
            {
                "path": _node_path(db, node),
                "match_count": 0,
                "name_patterns": list(name_patterns),
                "type_filter": type_filter,
            },
        )
    return VirtualCommandResult(
        "\n".join(matches),
        "",
        0,
        {
            "path": _node_path(db, node),
            "match_count": len(matches),
            "name_patterns": list(name_patterns),
            "type_filter": type_filter,
        },
    )


def _run_find_delete(db: Session, session, matches: list[str]) -> VirtualCommandResult:
    """find -delete: the matched files, and matched directories that are empty afterwards."""
    from iruka_vfs.pathing.resolution import list_children, resolve_path
    from iruka_vfs.runtime.filesystem import delete_node
    from iruka_vfs.service_ops.file_api import allow_write_path

    removed: list[str] = []
    kept: list[str] = []
    for path in sorted(matches, key=lambda item: item.count("/"), reverse=True):
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, path)
        if node is None:
            continue
        allowed, deny_reason = allow_write_path(db, session, path)
        if not allowed or node.parent_id is None or path.rstrip("/") in ("", "/workspace"):
            kept.append(f"find: cannot delete {path}: {deny_reason or 'it is the workspace root'}")
            continue
        if node.node_type == "dir" and list_children(db, session.workspace_id, int(node.id)):
            kept.append(f"find: cannot delete {path}: directory not empty")
            continue
        delete_node(db, node)
        removed.append(path)
    removed.sort()
    return VirtualCommandResult(
        "\n".join(f"removed {path}" for path in removed), "\n".join(kept), 1 if kept else 0, {"removed_paths": removed}
    )


def _resolve_find_matches(
    db: Session, session, node, *, name_patterns: list[str], type_filter: str | None, max_depth: int | None = None
) -> list[str]:
    candidates: list[str] = []
    if not name_patterns:
        return find_paths(db, session.workspace_id, node, node_type=type_filter, max_depth=max_depth)
    seen: set[str] = set()
    for pattern in name_patterns:
        for path in find_paths(
            db, session.workspace_id, node, name_pattern=pattern, node_type=type_filter, max_depth=max_depth
        ):
            if path in seen:
                continue
            seen.add(path)
            candidates.append(path)
    candidates.sort()
    return candidates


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

    if not any("{}" in token for token in exec_tokens):
        return VirtualCommandResult("", "find: -exec command must include {}", 1, {})

    stdout_lines: list[str] = []
    nested_results: list[dict[str, object]] = []
    for matched_path in matches:
        # {} is replaced wherever it stands, also inside an argument such as {}.bak.
        argv = [token.replace("{}", matched_path) for token in exec_tokens]
        result = exec_argv(db, session, argv, input_text="")
        nested_results.append({"argv": argv, "exit_code": result.exit_code, "artifacts": result.artifacts})
        if result.exit_code == 0 and result.stdout:
            stdout_lines.extend(line for line in result.stdout.splitlines() if line)
            continue
        # Exit 1 with nothing on stderr is "no match in this file". Exit 1 with a message is
        # an error (an option the command does not have), and must not pass for no match.
        if result.exit_code == 1 and not result.stderr and argv and argv[0] in {"grep", "rg"}:
            stdout_lines.extend(line for line in result.stdout.splitlines() if line)  # grep -c prints 0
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

    deduped: list[str] = []
    seen_stdout: set[str] = set()
    for line in stdout_lines:
        if line in seen_stdout:
            continue
        seen_stdout.add(line)
        deduped.append(line)
    exit_code = 0 if deduped or matches else 0
    return VirtualCommandResult(
        "\n".join(deduped),
        "",
        exit_code,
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
    from iruka_vfs.mirror.serialization import get_workspace_mirror

    mirror = get_workspace_mirror(workspace_id, tenant_key=getattr(node, "tenant_id", None))
    if mirror:
        with mirror.lock:
            out: list[str] = []
            start = mirror.nodes.get(int(node.id), node)
            _collect_find_paths_locked(
                mirror, start, out, name_pattern=name_pattern, node_type=node_type, depth_left=max_depth
            )
            return out

    out: list[str] = []
    _collect_find_paths(db, workspace_id, node, out, name_pattern=name_pattern, node_type=node_type, depth_left=max_depth)
    return out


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


def _collect_find_paths_locked(
    mirror, node, out: list[str], *, name_pattern: str | None, node_type: str | None, depth_left: int | None = None
) -> None:
    from iruka_vfs.mirror.indexing import mirror_node_path_locked
    node_path = mirror_node_path_locked(mirror, node)
    if _find_node_matches(node, name_pattern=name_pattern, node_type=node_type):
        out.append(node_path)
    if node.node_type != "dir" or depth_left == 0:
        return
    below = None if depth_left is None else depth_left - 1
    child_ids = sorted(mirror.children_by_parent.get(int(node.id), []), key=lambda child_id: str(mirror.nodes[child_id].name))
    for child_id in child_ids:
        child = mirror.nodes[child_id]
        _collect_find_paths_locked(
            mirror, child, out, name_pattern=name_pattern, node_type=node_type, depth_left=below
        )


def _collect_find_paths(
    db: Session,
    workspace_id: int,
    node,
    out: list[str],
    *,
    name_pattern: str | None,
    node_type: str | None,
    depth_left: int | None = None,
) -> None:
    from iruka_vfs.pathing.resolution import list_children, node_path as _node_path

    node_path = _node_path(db, node)
    if _find_node_matches(node, name_pattern=name_pattern, node_type=node_type):
        out.append(node_path)
    if node.node_type != "dir" or depth_left == 0:
        return
    below = None if depth_left is None else depth_left - 1
    for child in list_children(db, workspace_id, node.id):
        _collect_find_paths(db, workspace_id, child, out, name_pattern=name_pattern, node_type=node_type, depth_left=below)


def _find_node_matches(node, *, name_pattern: str | None, node_type: str | None) -> bool:
    if node_type and str(getattr(node, "node_type", "") or "") != node_type:
        return False
    if name_pattern is None:
        return True
    return fnmatch.fnmatchcase(str(getattr(node, "name", "") or ""), name_pattern)
