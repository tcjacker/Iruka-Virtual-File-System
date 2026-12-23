from __future__ import annotations

import logging

from pathlib import PurePosixPath
from typing import Any

from sqlalchemy.orm import Session

from iruka_vfs.memory_cache import get_node_content, get_node_version
from iruka_vfs.constants import (
    VFS_ACCESS_MODE_HOST,
    VFS_ROOT,
)
from iruka_vfs.pathing import list_children, node_path, path_is_under, resolve_parent_for_create, resolve_path
from iruka_vfs.runtime import collect_files, must_get_node
from iruka_vfs.runtime.editing import apply_text_edit
from iruka_vfs.runtime.filesystem import write_file
from iruka_vfs.runtime.filesystem import get_or_create_session
from iruka_vfs.runtime_seed import WorkspaceSeed
from iruka_vfs.integrations.agent.access_mode import assert_workspace_access_mode, assert_workspace_readable
from iruka_vfs.integrations.agent.shell import run_virtual_bash
from iruka_vfs.service_ops.bootstrap import ensure_virtual_workspace, normalize_workspace_path, seed_workspace_file
from iruka_vfs.workspace_mirror import (
    active_workspace_scope,
    assert_workspace_tenant,
    effective_tenant_key,
    flush_workspace_mirror,
    get_workspace_mirror,
    peek_workspace,
    set_active_workspace_scope,
    set_active_workspace_tenant,
    workspace_scope_for_db,
)
from iruka_vfs.mirror.checkpoint import run_checkpoint_cycle


logger = logging.getLogger(__name__)

def flush_workspace(workspace_id: int, tenant_id: str | None = None, scope_key: str | None = None) -> bool:
    tenant_key = effective_tenant_key(tenant_id)
    scope_key = scope_key or active_workspace_scope()
    state = peek_workspace(workspace_id, tenant_key=tenant_key, scope_key=scope_key)
    if state is None and scope_key:
        state = peek_workspace(workspace_id, tenant_key=tenant_key)
    if state is None:
        return True
    if not state.dirty:
        # Nothing to save: skip loading the workspace, the lock and the database round trip.
        return True
    ok, _ = run_checkpoint_cycle(state.ref)
    if not ok:
        _log_failed_flush(state.ref)
    return ok


def _log_failed_flush(workspace_ref) -> None:
    """Say why flush() returned False; the caller gets no exception to read."""
    from iruka_vfs.mirror.checkpoint import _checkpoint_session_maker_for
    from iruka_vfs.service_ops.state import get_workspace_state_store

    if _checkpoint_session_maker_for(workspace_ref.scope_key) is None:
        logger.warning(
            "flush of workspace %s (tenant %s) did nothing: this process has no database connection "
            "for it yet. Pass the request session, workspace.flush(db), or call ensure(db) first",
            workspace_ref.workspace_id,
            workspace_ref.tenant_key,
        )
        return
    try:
        error = dict(get_workspace_state_store().get_error_payload(workspace_ref) or {})
    except Exception:
        error = {}
    logger.warning(
        "flush of workspace %s (tenant %s) failed, its changes are still unsaved: %s: %s",
        workspace_ref.workspace_id,
        workspace_ref.tenant_key,
        error.get("error_type") or "unknown error",
        str(error.get("error_message") or "")[:500],
    )


def _run_locked(workspace: Any, tenant_key: str, scope_key: str | None, action):
    """Run ``action`` while holding the workspace lock (re-entrant for nested mirror mutations)."""
    from iruka_vfs.mirror.mutation import execute_workspace_mirror_transaction

    ran = False
    outcome = None

    def execute(_mirror, _workspace_ref):
        nonlocal ran, outcome
        ran = True
        outcome = action()

    execute_workspace_mirror_transaction(
        int(workspace.id),
        tenant_key=tenant_key,
        scope_key=scope_key,
        execute=execute,
    )
    if not ran:
        raise ValueError(f"workspace mirror missing for workspace {workspace.id}")
    return outcome


def write_workspace_file(
    db: Session,
    workspace: Any,
    path: str,
    content: str,
    *,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    try:
        ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
        assert_workspace_access_mode(
            workspace,
            tenant_key=tenant_key,
            required_mode=VFS_ACCESS_MODE_HOST,
            scope_key=scope_key,
        )
        set_active_workspace_tenant(tenant_key)
        set_active_workspace_scope(scope_key)
        normalized = normalize_workspace_path(path, require_file=True)
        session = get_or_create_session(db, int(workspace.id))
        conflict = detect_ambiguous_create_target(db, session, normalized)
        if conflict is not None:
            raise FileExistsError(format_ambiguous_create_target_message(conflict, source="write_file"))
        allowed, deny_reason = allow_write_path(db, session, normalized)
        if not allowed:
            raise PermissionError(f"write_file: {deny_reason}")
        # Creating missing parents and then the file is several mirror mutations. Hold
        # the workspace lock across them so a background checkpoint cannot remap the
        # temporary ids of the new parents in between.
        return _run_locked(
            workspace,
            tenant_key,
            scope_key,
            lambda: seed_workspace_file(
                db,
                int(workspace.id),
                normalized,
                content,
                op="python_write_file",
                overwrite_existing=overwrite,
                conflict_if_exists=True,
            ),
        )
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def tool_write_workspace_file(
    db: Session,
    workspace: Any,
    path: str,
    content: str,
    *,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """Structured full-file write: create the file or replace its whole content.

    With ``overwrite=False`` an existing file is left untouched and ``FileExistsError`` is raised.
    """
    payload = write_workspace_file(
        db,
        workspace,
        path,
        content,
        workspace_seed=workspace_seed,
        tenant_id=tenant_id,
        overwrite=overwrite,
    )
    if payload.get("conflict"):
        raise FileExistsError(f"tool_write: file already exists: {payload['path']}")
    return {
        "operation": "tool_write",
        "path": str(payload["path"]),
        "version": int(payload["version"]),
        "created": bool(payload["created"]),
        "bytes_written": len(content.encode("utf-8")),
    }


def append_workspace_file(
    db: Session,
    workspace: Any,
    path: str,
    content: str,
    *,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Append ``content`` to ``path``, creating the file if needed.

    Unlike the other host writes this works in both access modes, so the host can keep
    feeding a file (a live transcript, an event log) while an agent turn is open. The
    read-modify-write runs under the workspace lock, so it cannot interleave with a
    running command or lose a concurrent edit.
    """
    from iruka_vfs.mirror.mutation import execute_workspace_mirror_transaction

    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    try:
        ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
        assert_workspace_readable(
            workspace,
            tenant_key=tenant_key,
            scope_key=scope_key,
        )
        set_active_workspace_tenant(tenant_key)
        set_active_workspace_scope(scope_key)
        try:
            normalized = normalize_workspace_path(path, require_file=True)
        except ValueError as exc:
            if "must stay under" in str(exc):
                raise PermissionError(f"append: {exc}") from exc
            raise

        def execute(_mirror, _workspace_ref) -> dict[str, Any]:
            session = get_or_create_session(db, int(workspace.id))
            allowed, deny_reason = allow_write_path(db, session, normalized)
            if not allowed:
                raise PermissionError(f"append: {deny_reason}")
            node = resolve_path(db, int(workspace.id), int(session.cwd_node_id), normalized)
            if node is not None and node.node_type != "file":
                raise IsADirectoryError(f"append: workspace path is a directory: {normalized}")
            if node is None:
                conflict = detect_ambiguous_create_target(db, session, normalized)
                if conflict is not None:
                    raise FileExistsError(format_ambiguous_create_target_message(conflict, source="append"))
                seeded = seed_workspace_file(db, int(workspace.id), normalized, content, op="host_append")
                return {"version": int(seeded["version"]), "created": True}
            if not content:
                return {"version": int(get_node_version(db, node)), "created": False}
            version_no = write_file(db, node, get_node_content(db, node) + content, op="host_append")
            return {"version": int(version_no), "created": False}

        outcome = execute_workspace_mirror_transaction(
            int(workspace.id),
            tenant_key=tenant_key,
            scope_key=scope_key,
            execute=execute,
        )
        if outcome is None:
            raise ValueError(f"workspace mirror missing for workspace {workspace.id}")
        return {
            "operation": "host_append",
            "path": normalized,
            "version": outcome["version"],
            "created": outcome["created"],
            "bytes_appended": len(content.encode("utf-8")),
        }
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def tool_edit_workspace_file(
    db: Session,
    workspace: Any,
    path: str,
    old_text: str,
    new_text: str,
    *,
    replace_all: bool = False,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Structured targeted edit: ``old_text`` must match once unless ``replace_all``."""
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    try:
        ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
        assert_workspace_access_mode(
            workspace,
            tenant_key=tenant_key,
            required_mode=VFS_ACCESS_MODE_HOST,
            scope_key=scope_key,
        )
        set_active_workspace_tenant(tenant_key)
        set_active_workspace_scope(scope_key)
        normalized = normalize_workspace_path(path, require_file=True)

        def apply_edit() -> dict[str, Any]:
            session = get_or_create_session(db, int(workspace.id))
            node = resolve_path(db, int(workspace.id), int(session.cwd_node_id), normalized)
            if not node or node.node_type != "file":
                raise FileNotFoundError(f"tool_edit: workspace file not found: {normalized}")
            resolved_node_path = node_path(db, node)
            allowed, deny_reason = allow_write_path(db, session, resolved_node_path)
            if not allowed:
                raise PermissionError(f"tool_edit: {deny_reason}")
            before = get_node_content(db, node)
            try:
                after, replacements = apply_text_edit(before, old_text, new_text, replace_all=replace_all)
            except ValueError as exc:
                raise ValueError(f"tool_edit: {exc}") from exc
            version_no = write_file(db, node, after, op="tool_edit")
            return {
                "operation": "tool_edit",
                "path": resolved_node_path,
                "version": int(version_no),
                "replacements": int(replacements),
            }

        # Read-modify-write under the workspace lock, so a concurrent append or a
        # background checkpoint cannot slip in between the read and the write.
        return _run_locked(workspace, tenant_key, scope_key, apply_edit)
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def get_workspace_file_history(
    db: Session,
    workspace: Any,
    path: str,
    *,
    include_content: bool = False,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
) -> list[dict[str, Any]]:
    """Versions of a file, newest first: the current one, then the remembered ones."""
    from iruka_vfs.file_history import file_versions
    from iruka_vfs.service_ops.state import get_workspace_state_store

    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    try:
        ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
        assert_workspace_readable(workspace, tenant_key=tenant_key, scope_key=scope_key)
        set_active_workspace_tenant(tenant_key)
        set_active_workspace_scope(scope_key)
        normalized = normalize_workspace_path(path, require_file=True)
        mirror = get_workspace_state_store().get_workspace_mirror(
            int(workspace.id), tenant_key=tenant_key, scope_key=scope_key
        )
        node_id = mirror.path_to_id.get(normalized) if mirror is not None else None
        node = mirror.nodes.get(node_id) if node_id is not None else None
        if node is None or node.node_type != "file":
            raise FileNotFoundError(f"history: workspace file not found: {normalized}")
        versions = file_versions(mirror, node)
        if not include_content:
            for entry in versions:
                entry.pop("content", None)
        return versions
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def restore_workspace_file(
    db: Session,
    workspace: Any,
    path: str,
    version: int,
    *,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Make an earlier version the content of a file again, as a new version."""
    from iruka_vfs.file_history import file_versions
    from iruka_vfs.service_ops.state import get_workspace_state_store

    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    try:
        ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
        assert_workspace_access_mode(
            workspace,
            tenant_key=tenant_key,
            required_mode=VFS_ACCESS_MODE_HOST,
            scope_key=scope_key,
        )
        set_active_workspace_tenant(tenant_key)
        set_active_workspace_scope(scope_key)
        normalized = normalize_workspace_path(path, require_file=True)

        def apply_restore() -> dict[str, Any]:
            mirror = get_workspace_state_store().get_workspace_mirror(
                int(workspace.id), tenant_key=tenant_key, scope_key=scope_key
            )
            node_id = mirror.path_to_id.get(normalized) if mirror is not None else None
            node = mirror.nodes.get(node_id) if node_id is not None else None
            if node is None or node.node_type != "file":
                raise FileNotFoundError(f"restore: workspace file not found: {normalized}")
            versions = file_versions(mirror, node)
            wanted = next((entry for entry in versions if entry["version"] == int(version)), None)
            if wanted is None:
                available = ", ".join(str(entry["version"]) for entry in versions)
                raise LookupError(f"restore: {normalized} has no version {version}; available: {available}")
            if wanted["current"]:
                return {
                    "operation": "restore",
                    "path": normalized,
                    "version": int(node.version_no or 1),
                    "restored_from": int(version),
                    "changed": False,
                }
            new_version = write_file(db, node, wanted["content"], op="restore")
            return {
                "operation": "restore",
                "path": normalized,
                "version": int(new_version),
                "restored_from": int(version),
                "changed": True,
            }

        return _run_locked(workspace, tenant_key, scope_key, apply_restore)
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def _build_file_tree_from_mirror(mirror, node_id: int, current_path: str) -> dict[str, Any]:
    node = mirror.nodes[int(node_id)]
    payload: dict[str, Any] = {
        "path": current_path,
        "name": str(node.name),
        "type": str(node.node_type),
    }
    if str(node.node_type) != "dir":
        return payload
    children: list[dict[str, Any]] = []
    # Same order as `ls`: directories first, then by name.
    ordered = sorted(
        (mirror.nodes[int(child_id)] for child_id in mirror.children_by_parent.get(int(node_id), [])),
        key=lambda child: (str(child.node_type), str(child.name)),
    )
    for child in ordered:
        child_path = f"{current_path.rstrip('/')}/{child.name}" if current_path != "/" else f"/{child.name}"
        children.append(_build_file_tree_from_mirror(mirror, int(child.id), child_path))
    payload["children"] = children
    return payload


def get_workspace_file_tree(
    db: Session,
    workspace: Any,
    path: str = VFS_ROOT,
    *,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Return the nested ``{path, name, type, children}`` tree under ``path`` from the live mirror."""
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    try:
        ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
        assert_workspace_readable(
            workspace,
            tenant_key=tenant_key,
            scope_key=scope_key,
        )
        set_active_workspace_tenant(tenant_key)
        set_active_workspace_scope(scope_key)
        try:
            normalized = normalize_workspace_path(path)
        except ValueError as exc:
            if "must stay under" in str(exc):
                raise PermissionError(str(exc)) from exc
            raise
        mirror = get_workspace_mirror(int(workspace.id), tenant_key=tenant_key, scope_key=scope_key)
        if not mirror:
            raise ValueError(f"workspace mirror missing for workspace {workspace.id}")
        with mirror.lock:
            node_id = mirror.path_to_id.get(normalized)
            if node_id is None:
                raise FileNotFoundError(f"workspace path not found: {normalized}")
            return _build_file_tree_from_mirror(mirror, int(node_id), normalized)
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def read_workspace_file(
    db: Session,
    workspace: Any,
    path: str,
    *,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
) -> str:
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    try:
        ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
        assert_workspace_readable(
            workspace,
            tenant_key=tenant_key,
            scope_key=scope_key,
        )
        set_active_workspace_tenant(tenant_key)
        set_active_workspace_scope(scope_key)
        normalized = normalize_workspace_path(path, require_file=True)
        session = get_or_create_session(db, int(workspace.id))
        node = resolve_path(db, int(workspace.id), int(session.cwd_node_id), normalized)
        if not node or node.node_type != "file":
            raise FileNotFoundError(f"workspace file not found: {normalized}")
        return get_node_content(db, node)
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def read_workspace_directory(
    db: Session,
    workspace: Any,
    path: str,
    *,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
    recursive: bool = True,
) -> dict[str, str]:
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    try:
        ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
        assert_workspace_readable(
            workspace,
            tenant_key=tenant_key,
            scope_key=scope_key,
        )
        set_active_workspace_tenant(tenant_key)
        set_active_workspace_scope(scope_key)
        normalized = normalize_workspace_path(path)
        session = get_or_create_session(db, int(workspace.id))
        node = resolve_path(db, int(workspace.id), int(session.cwd_node_id), normalized)
        if not node or node.node_type != "dir":
            raise FileNotFoundError(f"workspace directory not found: {normalized}")
        files = collect_files(db, int(workspace.id), int(node.id)) if recursive else [
            child for child in list_children(db, int(workspace.id), int(node.id)) if child.node_type == "file"
        ]
        rows = [(node_path(db, item), get_node_content(db, item)) for item in files]
        rows.sort(key=lambda item: item[0])
        return {path_key: content_value for path_key, content_value in rows}
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def resolve_target_path_for_write(db: Session, session: VirtualShellSession, raw_path: str, *, node=None) -> str | None:
    if node:
        return node_path(db, node)
    parent, leaf = resolve_parent_for_create(db, session.workspace_id, session.cwd_node_id, raw_path)
    if not parent or not leaf:
        return None
    parent_path = node_path(db, parent)
    if parent_path == "/":
        return f"/{leaf}"
    return f"{parent_path.rstrip('/')}/{leaf}"


def detect_ambiguous_create_target(db: Session, session: VirtualShellSession, raw_path: str, *, node=None) -> dict[str, str] | None:
    from iruka_vfs.runtime.search import find_paths

    if node is not None:
        return None
    resolved_target = resolve_target_path_for_write(db, session, raw_path, node=node)
    if not resolved_target or not path_is_under(resolved_target, VFS_ROOT):
        return None
    requested = PurePosixPath(resolved_target)
    if str(requested.parent) != VFS_ROOT:
        return None
    workspace_root = resolve_path(db, session.workspace_id, session.cwd_node_id, VFS_ROOT)
    if not workspace_root:
        return None
    same_name_paths = [
        path
        for path in find_paths(
            db,
            session.workspace_id,
            workspace_root,
            name_pattern=requested.name,
            node_type="file",
        )
        if path != resolved_target
    ]
    if len(same_name_paths) != 1:
        return None
    return {
        "requested_path": resolved_target,
        "suggested_path": same_name_paths[0],
    }


def format_ambiguous_create_target_message(conflict: dict[str, str], *, source: str) -> str:
    labels = {
        "redirect": "redirect",
        "touch": "touch",
        "write_file": "write_file",
    }
    label = labels.get(source, source)
    requested_path = conflict["requested_path"]
    suggested_path = conflict["suggested_path"]
    return (
        f"{label}: {requested_path} would create a new root-level file, "
        f"but an existing file with the same name was found at {suggested_path}. "
        "Use the existing path instead."
    )


def normalize_virtual_path(db: Session, session: VirtualShellSession, raw_path: str) -> str | None:
    if not raw_path:
        return None
    if raw_path.startswith("/"):
        return raw_path.rstrip("/") or "/"
    cwd = must_get_node(db, session.cwd_node_id)
    cwd_path = node_path(db, cwd)
    joined = f"{cwd_path.rstrip('/')}/{raw_path}" if cwd_path != "/" else f"/{raw_path}"
    return joined.rstrip("/") or "/"


def allow_write_path(db: Session, session: VirtualShellSession, path: str) -> tuple[bool, str]:
    if path_is_under(path, VFS_ROOT):
        return True, ""
    return False, f"write denied: path is outside workspace ({path})"
