from __future__ import annotations

import posixpath
from datetime import datetime
from pathlib import PurePosixPath

from sqlalchemy.orm import Session

from iruka_vfs.models import VirtualCommandResult
from iruka_vfs.timeutil import utc_now


def exec_touch(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories
    from iruka_vfs.mirror.mutation import mutate_workspace_mirror
    from iruka_vfs.pathing.resolution import node_path, resolve_parent_for_create, resolve_path
    from iruka_vfs.runtime.filesystem import get_or_create_child_file
    from iruka_vfs.service_ops.file_api import allow_write_path, detect_ambiguous_create_target, format_ambiguous_create_target_message, resolve_target_path_for_write

    if not args:
        return VirtualCommandResult("", "touch: missing file operand", 1, {})

    created: list[str] = []
    existing: list[str] = []
    for raw_path in args:
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, raw_path)
        resolved_target = resolve_target_path_for_write(db, session, raw_path, node=node)
        if not resolved_target:
            return VirtualCommandResult("", f"touch: cannot touch '{raw_path}': invalid parent path", 1, {})
        allowed, deny_reason = allow_write_path(db, session, resolved_target)
        if not allowed:
            return VirtualCommandResult("", f"touch: {deny_reason}", 1, {"path": resolved_target})
        conflict = detect_ambiguous_create_target(db, session, raw_path, node=node)
        if conflict is not None:
            return VirtualCommandResult(
                "",
                format_ambiguous_create_target_message(conflict, source="touch"),
                1,
                conflict,
            )
        if node:
            if node.node_type != "file":
                return VirtualCommandResult("", f"touch: cannot touch '{raw_path}': Not a file", 1, {})
            updated = mutate_workspace_mirror(
                session.workspace_id,
                tenant_key=getattr(session, "tenant_id", None),
                mutate=lambda mirror: _mutate_touch_existing_file(mirror, node),
            )
            if updated is None:
                node.updated_at = utc_now()
                resolve_vfs_repositories().node.touch_node(db, node=node)
            existing.append(node_path(db, node))
            continue

        parent, name = resolve_parent_for_create(db, session.workspace_id, session.cwd_node_id, raw_path)
        if not parent:
            return VirtualCommandResult("", f"touch: cannot touch '{raw_path}': invalid parent path", 1, {})
        file_node = get_or_create_child_file(db, session.workspace_id, parent.id, name, "")
        created.append(node_path(db, file_node))

    summary = []
    if created:
        summary.append(f"created={len(created)}")
    if existing:
        summary.append(f"existing={len(existing)}")
    return VirtualCommandResult("touch " + ", ".join(summary or ["ok"]), "", 0, {"created": created, "existing": existing})


def _mutate_touch_existing_file(mirror, node):
    mirror_node = mirror.nodes.get(int(node.id), node)
    mirror_node.updated_at = utc_now()
    mirror.mark_node_dirty(int(mirror_node.id), structure=False)
    mirror.revision += 1
    return True, True


def exec_mkdir(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.pathing.resolution import node_path, resolve_parent_for_create, resolve_path
    from iruka_vfs.runtime.filesystem import get_or_create_child_dir, mkdir_parents
    from iruka_vfs.service_ops.file_api import allow_write_path, normalize_virtual_path, resolve_target_path_for_write

    if not args:
        return VirtualCommandResult("", "mkdir: missing operand", 1, {})

    parents = False
    targets: list[str] = []
    for arg in args:
        if arg == "-p":
            parents = True
            continue
        if arg.startswith("-"):
            return VirtualCommandResult("", f"mkdir: unsupported option: {arg}", 1, {})
        targets.append(arg)
    if not targets:
        return VirtualCommandResult("", "mkdir: missing operand", 1, {})

    created: list[str] = []
    existing: list[str] = []
    for raw_path in targets:
        target = raw_path.rstrip("/") or raw_path
        if parents:
            absolute = normalize_virtual_path(db, session, target)
            resolved_target = posixpath.normpath("/" + absolute.lstrip("/")) if absolute else None
        else:
            resolved_target = resolve_target_path_for_write(db, session, target)
        if not resolved_target:
            return VirtualCommandResult("", f"mkdir: cannot create directory '{raw_path}': invalid path", 1, {})
        allowed, deny_reason = allow_write_path(db, session, resolved_target)
        if not allowed:
            reason = deny_reason or f"path is read-only ({resolved_target})"
            return VirtualCommandResult("", f"mkdir: {reason}", 1, {"path": resolved_target})

        node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
        if node:
            if node.node_type != "dir":
                return VirtualCommandResult("", f"mkdir: cannot create directory '{raw_path}': File exists", 1, {})
            if parents:
                existing.append(node_path(db, node))
                continue
            return VirtualCommandResult("", f"mkdir: cannot create directory '{raw_path}': File exists", 1, {})

        if parents:
            try:
                created_path = mkdir_parents(db, session, raw_path)
            except ValueError as exc:
                return VirtualCommandResult("", str(exc), 1, {"path": resolved_target})
        else:
            parent, name = resolve_parent_for_create(db, session.workspace_id, session.cwd_node_id, target)
            if not parent or not name:
                return VirtualCommandResult("", f"mkdir: cannot create directory '{raw_path}': No such file or directory", 1, {})
            dir_node = get_or_create_child_dir(db, session.workspace_id, int(parent.id), name)
            created_path = node_path(db, dir_node)
        created.append(created_path)

    summary = []
    if created:
        summary.append(f"created={len(created)}")
    if existing:
        summary.append(f"existing={len(existing)}")
    return VirtualCommandResult(
        "mkdir " + ", ".join(summary or ["ok"]),
        "",
        0,
        {"created": created, "existing": existing, "parents": parents},
    )


def count_lines(text: str) -> int:
    return text.count("\n")


def exec_wc(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    from iruka_vfs.runtime.text_commands import exec_wc as run

    return run(db, session, args, input_text=input_text)


def exec_cp(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.runtime.tree_commands import exec_cp as run

    return run(db, session, args)


def exec_mv(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.runtime.tree_commands import exec_mv as run

    return run(db, session, args)


def exec_rm(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.runtime.tree_commands import exec_rm as run

    return run(db, session, args)


def cp_single(db: Session, session, args: list[str]) -> VirtualCommandResult:
    """Copy one file; an existing target file is never replaced."""
    from iruka_vfs.cache.ops import get_node_content
    from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error
    from iruka_vfs.pathing.resolution import node_path, resolve_parent_for_create, resolve_path
    from iruka_vfs.runtime.filesystem import get_or_create_child_file
    from iruka_vfs.service_ops.file_api import allow_write_path, detect_ambiguous_create_target, format_ambiguous_create_target_message, resolve_target_path_for_write

    if len(args) != 2:
        return VirtualCommandResult("", "cp: require <source> <target>", 1, {})
    source, target = args
    source_node = resolve_path(db, session.workspace_id, session.cwd_node_id, source)
    if not source_node or source_node.node_type != "file":
        return VirtualCommandResult("", format_missing_path_error("cp", source, db=db, session=session), 1, {})
    target_node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
    if target_node and target_node.node_type == "dir":
        target = f"{node_path(db, target_node).rstrip('/')}/{source_node.name}"
        target_node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
    if target_node:
        existing = node_path(db, target_node)
        return VirtualCommandResult(
            "",
            f"cp: {existing} already exists. Choose another destination.",
            1,
            {"path": existing, "conflict": True, "reason": "already_exists"},
        )
    resolved_target = resolve_target_path_for_write(db, session, target, node=target_node)
    if not resolved_target:
        return VirtualCommandResult("", f"cp: cannot create '{target}': invalid parent path", 1, {})
    allowed, deny_reason = allow_write_path(db, session, resolved_target)
    if not allowed:
        return VirtualCommandResult("", f"cp: {deny_reason}", 1, {"path": resolved_target})
    conflict = detect_ambiguous_create_target(db, session, target, node=target_node)
    if conflict is not None:
        return VirtualCommandResult("", format_ambiguous_create_target_message(conflict, source="cp"), 1, conflict)
    parent, name = resolve_parent_for_create(db, session.workspace_id, session.cwd_node_id, target)
    if not parent or not name:
        return VirtualCommandResult("", f"cp: cannot create '{target}': invalid parent path", 1, {})
    created = get_or_create_child_file(
        db,
        session.workspace_id,
        int(parent.id),
        name,
        get_node_content(db, source_node),
    )
    return VirtualCommandResult(
        f"copied {node_path(db, source_node)} -> {node_path(db, created)}",
        "",
        0,
        {"source": node_path(db, source_node), "target": node_path(db, created)},
    )


def mv_single(db: Session, session, args: list[str], *, no_clobber: bool = False) -> VirtualCommandResult:
    """Move or rename one file or one directory (with everything in it); an existing file is replaced."""
    from iruka_vfs.cache.ops import get_node_content
    from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error
    from iruka_vfs.pathing.resolution import ends_in_dot_or_dotdot, node_path, resolve_parent_for_create, resolve_path
    from iruka_vfs.runtime.filesystem import delete_node, move_node, write_file
    from iruka_vfs.service_ops.file_api import allow_write_path, resolve_target_path_for_write

    if len(args) != 2:
        return VirtualCommandResult("", "mv: require <source> <target>", 1, {})
    source, target = args
    if ends_in_dot_or_dotdot(source):
        return VirtualCommandResult("", f"mv: refusing to move '.' or '..': {source}", 1, {})
    source_node = resolve_path(db, session.workspace_id, session.cwd_node_id, source)
    if not source_node:
        return VirtualCommandResult("", format_missing_path_error("mv", source, db=db, session=session), 1, {})
    is_dir = source_node.node_type == "dir"
    source_path = node_path(db, source_node)
    if source_node.parent_id is None or source_path.rstrip("/") in ("", "/workspace"):
        return VirtualCommandResult("", f"mv: refusing to move {source_path}: it is the workspace root", 1, {})
    allowed, deny_reason = allow_write_path(db, session, source_path)
    if not allowed:
        return VirtualCommandResult("", f"mv: {deny_reason}", 1, {"path": source_path})
    if is_dir:
        target = target.rstrip("/") or target
    target_node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
    if target_node and target_node.node_type == "dir":
        target = f"{node_path(db, target_node).rstrip('/')}/{source_node.name}"
        target_node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
    if target_node:
        existing = node_path(db, target_node)
        if int(target_node.id) == int(source_node.id):
            return VirtualCommandResult("", f"mv: '{source}' and '{target}' are the same file", 1, {"path": existing})
        if target_node.node_type == "dir":
            return VirtualCommandResult("", f"mv: cannot move onto the directory {existing}: it already exists. Remove it first or move to another name.", 1, {"path": existing})
        if is_dir:
            return VirtualCommandResult("", f"mv: cannot overwrite the file {existing} with the directory {source_path}", 1, {"path": existing})
        if no_clobber:
            return VirtualCommandResult(f"not moved: {existing} exists (-n)", "", 0, {})
        allowed, deny_reason = allow_write_path(db, session, existing)
        if not allowed:
            return VirtualCommandResult("", f"mv: {deny_reason}", 1, {"path": existing})
        # Like a shell, mv replaces an existing file. The target node takes the content, so
        # its earlier text stays in the file history, and then the source goes away.
        try:
            version_no = write_file(db, target_node, get_node_content(db, source_node), op="mv")
        except ValueError as exc:
            return VirtualCommandResult("", f"mv: {exc}", 1, {})
        delete_node(db, source_node)
        return VirtualCommandResult(
            f"moved {source} -> {existing} (replaced, version {version_no})",
            "",
            0,
            {"source": source, "target": existing, "version": version_no, "replaced": True},
        )
    resolved_target = resolve_target_path_for_write(db, session, target, node=target_node)
    if not resolved_target:
        return VirtualCommandResult("", f"mv: cannot move to '{target}': invalid parent path", 1, {})
    allowed, deny_reason = allow_write_path(db, session, resolved_target)
    if not allowed:
        return VirtualCommandResult("", f"mv: {deny_reason}", 1, {"path": resolved_target})
    parent, name = resolve_parent_for_create(db, session.workspace_id, session.cwd_node_id, target)
    if not parent or not name:
        return VirtualCommandResult("", f"mv: cannot move to '{target}': invalid parent path", 1, {})
    if node_path(db, source_node) == resolved_target:
        return VirtualCommandResult(f"moved {resolved_target} -> {resolved_target}", "", 0, {"source": resolved_target, "target": resolved_target})
    try:
        version_no = move_node(db, source_node, parent_id=int(parent.id), name=name)
    except ValueError as exc:
        return VirtualCommandResult("", f"mv: {exc}", 1, {})
    moved_path = node_path(db, resolve_path(db, session.workspace_id, session.cwd_node_id, resolved_target))
    if is_dir:
        return VirtualCommandResult(f"moved {source_path}/ -> {moved_path}/", "", 0, {"moved_dir": moved_path, "version": version_no})
    return VirtualCommandResult(
        f"moved {source} -> {moved_path} (version {version_no})",
        "",
        0,
        {"source": source, "target": moved_path, "version": version_no},
    )


def exec_sort(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    from iruka_vfs.runtime.text_commands import exec_sort as run

    return run(db, session, args, input_text=input_text)


def exec_head(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    return _exec_head_or_tail(db, session, args, input_text=input_text, name="head")


def exec_tail(db: Session, session, args: list[str], *, input_text: str) -> VirtualCommandResult:
    return _exec_head_or_tail(db, session, args, input_text=input_text, name="tail")


def _exec_head_or_tail(db: Session, session, args: list[str], *, input_text: str, name: str) -> VirtualCommandResult:
    from iruka_vfs.cache.ops import get_node_content
    from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error
    from iruka_vfs.pathing.resolution import node_path, resolve_path

    line_count = 10
    from_start = all_but = quiet = False
    targets: list[str] = []
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "-n":
            if idx + 1 >= len(args):
                return VirtualCommandResult("", f"{name}: missing line count after -n", 1, {})
            raw_count = str(args[idx + 1])
            # tail -n +N starts at line N; head -n -N stops N lines before the end.
            from_start = name == "tail" and raw_count.startswith("+")
            all_but = name == "head" and raw_count.startswith("-")
            if not raw_count.lstrip("+-" if from_start or all_but else "").isdigit() or raw_count[1:2] in ("+", "-"):
                return VirtualCommandResult("", f"{name}: invalid line count: {raw_count}", 1, {})
            line_count = int(raw_count.lstrip("+-"))
            idx += 2
            continue
        if token.startswith("-") and len(token) > 1 and token[1:].isdigit():
            line_count = int(token[1:])
            idx += 1
            continue
        if token == "-q":
            quiet = True
            idx += 1
            continue
        if token.startswith("-"):
            return VirtualCommandResult("", f"{name}: unsupported option: {token}", 1, {})
        targets.append(token)
        idx += 1

    def take(lines: list[str]) -> list[str]:
        if from_start:
            return lines[max(line_count - 1, 0) :]
        if all_but:
            return lines[: len(lines) - line_count] if line_count else lines
        if name == "head":
            return lines[:line_count]
        return lines[-line_count:] if line_count else []

    if not targets:
        return VirtualCommandResult(
            "".join(take(input_text.splitlines(keepends=True))),
            "",
            0,
            {"source": "stdin", "line_count": line_count, "no_trailing_newline": True},
        )

    gathered: list[str] = []
    files: list[str] = []
    for target in targets:
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
        if not node or node.node_type != "file":
            return VirtualCommandResult("", format_missing_path_error(name, target, db=db, session=session), 1, {})
        # Each file gives its own lines, under a header when there are several.
        if len(targets) > 1 and not quiet:
            gathered.append(("\n" if gathered else "") + f"==> {target} <==\n")
        gathered.extend(take(get_node_content(db, node).splitlines(keepends=True)))
        files.append(node_path(db, node))
    # Lines keep their own endings, so the output shows whether the file ends with a newline.
    return VirtualCommandResult(
        "".join(gathered),
        "",
        0,
        {"files": files, "line_count": line_count, "no_trailing_newline": True},
    )


def exec_basename(args: list[str]) -> VirtualCommandResult:
    # One name per path, as `xargs basename` expects. A second argument with a slash cannot be a suffix.
    if args and args[0] in {"-a", "--multiple"} or len(args) > 2 or (len(args) == 2 and "/" in args[1]):
        names = [PurePosixPath(item.rstrip("/") or item).name or item for item in args if item not in {"-a", "--multiple"}]
        return VirtualCommandResult("\n".join(names), "", 0, {})
    if len(args) == 2:  # basename PATH SUFFIX
        name = PurePosixPath(args[0].rstrip("/") or args[0]).name
        if args[1] and name.endswith(args[1]) and name != args[1]:
            name = name[: -len(args[1])]
        return VirtualCommandResult(name, "", 0, {"path": args[0]})
    if len(args) != 1:
        return VirtualCommandResult("", "basename: require a path, and optionally a suffix to strip", 1, {})
    target = args[0]
    if target == "/":
        return VirtualCommandResult("/", "", 0, {"path": target})
    return VirtualCommandResult(PurePosixPath(target.rstrip("/") or target).name, "", 0, {"path": target})


def exec_dirname(args: list[str]) -> VirtualCommandResult:
    if len(args) != 1:
        return VirtualCommandResult("", "dirname: require exactly one path", 1, {})
    target = args[0]
    if target == "/":
        return VirtualCommandResult("/", "", 0, {"path": target})
    parent = str(PurePosixPath(target).parent)
    return VirtualCommandResult(parent or ".", "", 0, {"path": target})
