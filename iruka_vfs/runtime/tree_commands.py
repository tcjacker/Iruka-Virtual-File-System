"""Commands that work on several paths or on whole directories: rm, rmdir, cp, mv, ls, and
the expansion of unquoted ``*`` / ``?`` arguments.

Single files go through ``cp_single`` / ``mv_single`` in ``fs_commands.py``, which hold the
write rules (inside /workspace, no silent overwrite of an existing file). A directory is
handled here by walking its nodes.
"""
from __future__ import annotations

import fnmatch
from datetime import datetime

from sqlalchemy.orm import Session

from iruka_vfs.models import VirtualCommandResult
from iruka_vfs.runtime.text_commands import _split_flags


def _fail(name: str, message: str, artifacts: dict | None = None) -> VirtualCommandResult:
    return VirtualCommandResult("", f"{name}: {message}", 1, artifacts or {})


def _subtree(db: Session, session, node) -> list:
    """The node and everything below it, children before their parent."""
    from iruka_vfs.pathing.resolution import list_children

    ordered: list = []

    def visit(current) -> None:
        if current.node_type == "dir":
            for child in list_children(db, session.workspace_id, int(current.id)):
                visit(child)
        ordered.append(current)

    visit(node)
    return ordered


def _is_inside(db: Session, node_id: int | None, ancestor_id: int, *, workspace_id: int | None = None) -> bool:
    from iruka_vfs.runtime.filesystem import must_get_node

    hops = 0
    while node_id is not None and hops < 10_000:
        if int(node_id) == int(ancestor_id):
            return True
        node = must_get_node(db, int(node_id), workspace_id=workspace_id)
        node_id = node.parent_id
        hops += 1
    return False


# --- globbing ------------------------------------------------------------------------


def expand_globs(db: Session, session, argv: list[str]) -> list[str]:
    """Replace each unquoted glob argument by the paths it matches; one that matches nothing stays."""
    from iruka_vfs.command_parser import GlobToken

    if not any(isinstance(token, GlobToken) for token in argv[1:]):
        return argv
    expanded: list[str] = [argv[0]]
    for token in argv[1:]:
        if not isinstance(token, GlobToken):
            expanded.append(token)
            continue
        matches = glob_paths(db, session, str(token))
        expanded.extend(matches or [str(token)])
    return expanded


def glob_paths(db: Session, session, pattern: str) -> list[str]:
    from iruka_vfs.pathing.resolution import list_children, resolve_path

    absolute = pattern.startswith("/")
    segments = [segment for segment in pattern.split("/") if segment]
    start = resolve_path(db, session.workspace_id, session.cwd_node_id, "/" if absolute else ".")
    if start is None or not segments:
        return []
    found: list[tuple[object, str]] = [(start, "/" if absolute else "")]

    def join(base: str, name: str) -> str:
        return name if base == "" else f"/{name}" if base == "/" else f"{base}/{name}"

    for position, segment in enumerate(segments):
        last = position == len(segments) - 1
        following: list[tuple[object, str]] = []
        for node, shown in found:
            if node.node_type != "dir":
                continue
            if segment == "**":
                below = [(node, shown)]
                stack = [(node, shown)]
                while stack:
                    parent, parent_shown = stack.pop()
                    for child in list_children(db, session.workspace_id, int(parent.id)):
                        if str(child.name).startswith("."):
                            continue
                        entry = (child, join(parent_shown, str(child.name)))
                        if child.node_type == "dir":
                            stack.append(entry)
                            below.append(entry)
                        elif last:
                            below.append(entry)
                following.extend(below[1:] if last else below)
            elif "*" in segment or "?" in segment or "[" in segment:
                for child in list_children(db, session.workspace_id, int(node.id)):
                    name = str(child.name)
                    if name.startswith(".") and not segment.startswith("."):
                        continue
                    if fnmatch.fnmatchcase(name, segment):
                        following.append((child, join(shown, name)))
            else:
                target = join(shown, segment)
                child = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
                if child is not None:
                    following.append((child, target))
        found = following
        if not found:
            return []
    if pattern.endswith("/"):
        return sorted({shown + "/" for node, shown in found if shown and node.node_type == "dir"})
    return sorted({shown for _, shown in found if shown})


# --- rm / rmdir ----------------------------------------------------------------------


def exec_rm(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.integrations.agent.path_guidance import format_missing_path_error
    from iruka_vfs.pathing.resolution import ends_in_dot_or_dotdot, node_path as _node_path, resolve_path
    from iruka_vfs.runtime.filesystem import delete_node
    from iruka_vfs.service_ops.file_api import allow_write_path
    from iruka_vfs.runtime.filesystem import delete_nodes

    options, targets, error = _split_flags(args, known="rRfvd")
    if error:
        return _fail("rm", f"{error}. Supported: rm [-r] [-f] PATH...")
    recursive = bool(options.get("r") or options.get("R"))
    force = bool(options.get("f"))
    if not targets:
        return VirtualCommandResult("", "", 0, {}) if force else _fail("rm", "missing path. Usage: rm [-r] [-f] PATH...")

    report: list[str] = []
    errors: list[str] = []
    removed: list[str] = []
    for target in targets:
        if ends_in_dot_or_dotdot(target):
            errors.append(f"rm: refusing to remove '.' or '..': {target}")
            continue
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
        if not node:
            if target.endswith("/") and resolve_path(db, session.workspace_id, session.cwd_node_id, target.rstrip("/")):
                errors.append(f"rm: {target}: Not a directory")
                continue
            if not force:
                errors.append(format_missing_path_error("rm", target, db=db, session=session))
            continue
        node_path = _node_path(db, node)
        if node.parent_id is None or node_path.rstrip("/") in ("", "/workspace"):
            errors.append(f"rm: refusing to remove {node_path}: it is the workspace root")
            continue
        allowed, deny_reason = allow_write_path(db, session, node_path)
        if not allowed:
            errors.append(f"rm: {deny_reason}")
            continue
        if node.node_type != "dir":
            delete_node(db, node)
            removed.append(node_path)
            report.append(f"removed {node_path}")
            continue
        if not recursive:
            errors.append(f"rm: {target}: is a directory. Use rm -r {target} to remove it and everything in it.")
            continue
        if _is_inside(db, session.cwd_node_id, int(node.id), workspace_id=session.workspace_id):
            errors.append(f"rm: cannot remove {node_path}: the current directory is inside it. Run cd /workspace first.")
            continue
        doomed = _subtree(db, session, node)
        files = [_node_path(db, item) for item in doomed if item.node_type != "dir"]
        delete_nodes(db, doomed)
        removed.extend(files)
        removed.append(node_path)
        report.append(f"removed {node_path}/ ({len(files)} file{'s' if len(files) != 1 else ''})")
    artifacts: dict = {"removed_paths": removed}
    if removed:
        artifacts["path"] = removed[0]
    return VirtualCommandResult("\n".join(report), "\n".join(errors), 1 if errors else 0, artifacts)


def exec_rmdir(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.pathing.resolution import ends_in_dot_or_dotdot, list_children, node_path as _node_path, resolve_path
    from iruka_vfs.runtime.filesystem import delete_node
    from iruka_vfs.service_ops.file_api import allow_write_path

    targets = [str(arg) for arg in args if not str(arg).startswith("-")]
    if not targets or len(targets) != len(args):
        return _fail("rmdir", "usage: rmdir DIR...  (the directory must be empty; rm -r removes one with content)")
    report: list[str] = []
    for target in targets:
        if ends_in_dot_or_dotdot(target):
            return _fail("rmdir", f"refusing to remove '.' or '..': {target}")
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
        if not node or node.node_type != "dir":
            return _fail("rmdir", f"{target}: no such directory")
        node_path = _node_path(db, node)
        if node.parent_id is None or node_path.rstrip("/") in ("", "/workspace"):
            return _fail("rmdir", f"refusing to remove {node_path}: it is the workspace root")
        if list_children(db, session.workspace_id, int(node.id)):
            return _fail("rmdir", f"{target}: directory not empty. Use rm -r {target} to remove it with its content.")
        if _is_inside(db, session.cwd_node_id, int(node.id), workspace_id=session.workspace_id):
            return _fail("rmdir", f"cannot remove {node_path}: it is the current directory. Run cd /workspace first.")
        allowed, deny_reason = allow_write_path(db, session, node_path)
        if not allowed:
            return _fail("rmdir", str(deny_reason))
        delete_node(db, node)
        report.append(f"removed {node_path}/")
    return VirtualCommandResult("\n".join(report), "", 0, {})


# --- cp / mv -------------------------------------------------------------------------


def _sources_and_target(name: str, targets: list[str], db: Session, session, *, target_dir: bool):
    from iruka_vfs.pathing.resolution import resolve_path

    if len(targets) < 2:
        return None, None, _fail(name, f"require <source> <target>. Usage: {name} SOURCE... TARGET")
    sources, target = targets[:-1], targets[-1]
    if target_dir or len(sources) > 1:
        target_node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
        if not target_node or target_node.node_type != "dir":
            reason = "with -t" if target_dir else "with several sources"
            return None, None, _fail(name, f"{reason} the target must be an existing directory: {target}")
    return sources, target, None


def exec_mv(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.runtime.fs_commands import mv_single

    options, targets, error = _split_flags(args, valued="t", known="fvn")
    if error:
        return _fail("mv", f"{error}. Usage: mv SOURCE... TARGET")
    if "t" in options:  # mv -t DIR SOURCE...: the target comes first
        targets = [*targets, str(options["t"])]
    sources, target, failure = _sources_and_target("mv", targets, db, session, target_dir="t" in options)
    if failure:
        return failure
    if len(sources) == 1:
        return mv_single(db, session, [sources[0], target], no_clobber="n" in options)
    report: list[str] = []
    written: list[str] = []
    for source in sources:
        result = mv_single(db, session, [source, target], no_clobber="n" in options)
        if result.exit_code != 0:
            done = f" ({len(report)} of {len(sources)} moved before this)" if report else ""
            return VirtualCommandResult("\n".join(report), result.stderr + done, result.exit_code, {"written_paths": written})
        report.append(result.stdout)
        if isinstance((result.artifacts or {}).get("target"), str):
            written.append(result.artifacts["target"])
    return VirtualCommandResult("\n".join(report), "", 0, {"written_paths": written})


def exec_cp(db: Session, session, args: list[str]) -> VirtualCommandResult:
    from iruka_vfs.pathing.resolution import resolve_path
    from iruka_vfs.runtime.fs_commands import cp_single

    options, targets, error = _split_flags(args, valued="t", known="rRafvp")
    if error:
        return _fail("cp", f"{error}. Usage: cp [-r] SOURCE... TARGET")
    if "t" in options:  # cp -t DIR SOURCE...
        targets = [*targets, str(options["t"])]
    recursive = bool(options.get("r") or options.get("R") or options.get("a"))
    sources, target, failure = _sources_and_target("cp", targets, db, session, target_dir="t" in options)
    if failure:
        return failure
    report: list[str] = []
    written: list[str] = []
    single_result: VirtualCommandResult | None = None
    for source in sources:
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, source)
        if node is not None and node.node_type == "dir":
            if not recursive:
                return _fail("cp", f"{source}: is a directory. Use cp -r {source} {target} to copy it with its content.")
            result = _copy_tree(db, session, node, target)
        else:
            result = cp_single(db, session, [source, target])
            single_result = result
        if result.exit_code != 0:
            done = f" ({len(written)} file(s) copied before this)" if written else ""
            artifacts = {**result.artifacts, "written_paths": written + result.artifacts.get("written_paths", [])}
            return VirtualCommandResult("\n".join(report), result.stderr + done, result.exit_code, artifacts)
        report.append(result.stdout)
        artifacts = result.artifacts or {}
        written.extend(artifacts.get("written_paths") or ([artifacts["target"]] if isinstance(artifacts.get("target"), str) else []))
    if len(sources) == 1 and single_result is not None:
        return single_result
    return VirtualCommandResult("\n".join(report), "", 0, {"written_paths": written})


def _copy_tree(db: Session, session, source_node, target: str) -> VirtualCommandResult:
    from iruka_vfs.pathing.resolution import node_path as _node_path, resolve_parent_for_create, resolve_path
    from iruka_vfs.runtime.filesystem import mkdir_parents
    from iruka_vfs.service_ops.file_api import allow_write_path
    from iruka_vfs.runtime.fs_commands import cp_single

    source_path = _node_path(db, source_node)
    target_node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
    if target_node is not None and target_node.node_type != "dir":
        return _fail("cp", f"cannot copy the directory {source_path} onto the file {target}")
    if target_node is not None:
        destination = f"{_node_path(db, target_node).rstrip('/')}/{source_node.name}"
    else:
        parent, name = resolve_parent_for_create(db, session.workspace_id, session.cwd_node_id, target.rstrip("/"))
        if not parent or not name:
            return _fail("cp", f"cannot create '{target}': the parent directory does not exist (mkdir -p it first)")
        destination = f"{_node_path(db, parent).rstrip('/')}/{name}"
    if destination == source_path or destination.startswith(source_path.rstrip("/") + "/"):
        return _fail("cp", f"cannot copy {source_path} into itself")
    allowed, deny_reason = allow_write_path(db, session, destination)
    if not allowed:
        return _fail("cp", str(deny_reason), {"path": destination})

    nodes = [item for item in reversed(_subtree(db, session, source_node))]  # parents first
    plan = [(item, destination + _node_path(db, item)[len(source_path) :]) for item in nodes]
    for item, new_path in plan:
        existing = resolve_path(db, session.workspace_id, session.cwd_node_id, new_path)
        if existing is not None and (item.node_type != "dir" or existing.node_type != "dir"):
            return _fail("cp", f"{new_path} already exists; nothing was copied. Remove it or copy to another name.")
    written: list[str] = []
    for item, new_path in plan:
        if item.node_type == "dir":
            mkdir_parents(db, session, new_path)
            continue
        result = cp_single(db, session, [_node_path(db, item), new_path])
        if result.exit_code != 0:
            return VirtualCommandResult("", result.stderr, result.exit_code, {"written_paths": written})
        written.append(new_path)
    count = len(written)
    return VirtualCommandResult(
        f"copied {source_path}/ -> {destination}/ ({count} file{'s' if count != 1 else ''})", "", 0, {"written_paths": written}
    )


# --- ls ------------------------------------------------------------------------------


def exec_ls(db: Session, session, args: list[str], *, agent_defaults: bool = True) -> VirtualCommandResult:
    from iruka_vfs.pathing.resolution import list_children, node_path as _node_path, resolve_path
    from iruka_vfs.runtime import executor

    option_args = args[:args.index("--")] if "--" in args else args
    raw_flags = sorted(str(arg) for arg in option_args if str(arg).startswith("-") and str(arg) != "-")
    options, targets, error = _split_flags(args, known="laA1hRdtrFp")
    if error:
        flag = error.rsplit(" ", 1)[-1]
        return VirtualCommandResult(
            "", f"ls: unsupported option: {flag}. Supported: -l, -a, -1, -R, -d", 1, {"unsupported_option": flag}
        )
    long_format = bool(options.get("l"))
    mark_dirs = bool(options.get("p") or options.get("F"))
    show_hidden = agent_defaults or "a" in options or "A" in options
    targets = targets or ["."]
    files: list[tuple[str, object]] = []
    dirs: list[tuple[str, object]] = []
    for target in targets:
        node = resolve_path(db, session.workspace_id, session.cwd_node_id, target)
        if not node:
            return VirtualCommandResult("", executor._format_ls_missing_target(db, session, target), 1, {})
        (files if node.node_type == "file" or options.get("d") else dirs).append((target, node))

    def modified(item) -> float:
        value = getattr(item[1], "updated_at", None)
        return value.timestamp() if isinstance(value, datetime) else 0

    def order(entries: list[tuple[str, object]]) -> None:
        # The mirror already has directories first, then names in each group.
        if not agent_defaults or "t" in options:
            entries.sort(key=lambda item: item[0])
        if "t" in options:
            entries.sort(key=modified, reverse=True)
        if "r" in options:
            entries.reverse()

    def entry(label: str, node, *, operand: bool = False) -> str:
        if agent_defaults and operand and len(targets) == 1 and "d" not in options:
            label = str(node.name)
        if node.node_type == "dir" and (mark_dirs or agent_defaults and not operand) and not label.endswith("/"):
            label += "/"
        return executor._format_ls_entry(node, long_format=long_format, display_name=label)

    def children(node) -> list[tuple[str, object]]:
        entries = [
            (child.name, child) for child in list_children(db, session.workspace_id, int(node.id))
            if show_hidden or not child.name.startswith(".")
        ]
        if not agent_defaults and "a" in options:
            entries.extend([(".", node), ("..", resolve_path(db, session.workspace_id, int(node.id), ".."))])
        order(entries)
        return entries

    def result(text: str, **details) -> VirtualCommandResult:
        if not agent_defaults and text:
            text += "\n"
            details["no_trailing_newline"] = True
        return VirtualCommandResult(text, "", 0, {"flags": raw_flags, **details})

    if len(targets) == 1 and not options.get("R"):
        target, node = (files or dirs)[0]
        if files:
            return result(entry(target, node, operand=True), path=_node_path(db, node))
        entries = children(node)
        return result("\n".join(entry(*item) for item in entries), path=_node_path(db, node), count=len(entries))

    blocks: list[str] = []
    if files:
        order(files)
        blocks.append("\n".join(entry(*item, operand=True) for item in files))

    order(dirs)
    pending = dirs[::-1]
    while pending:
        shown, node = pending.pop()
        entries = children(node)
        blocks.append("\n".join([f"{shown}:", *(entry(*item) for item in entries)]))
        if options.get("R"):
            for name, child in reversed(entries):
                if name not in {".", ".."} and child.node_type == "dir":
                    pending.append((f"{shown.rstrip('/')}/{name}", child))
    return result("\n\n".join(blocks), count=len(blocks))
