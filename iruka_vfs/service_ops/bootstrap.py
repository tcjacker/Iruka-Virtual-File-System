from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from iruka_vfs.constants import (
    VFS_ACCESS_MODE_HOST,
    VFS_ROOT,
)
from iruka_vfs.memory_cache import get_node_content, get_node_version
from iruka_vfs.pathing import path_is_under, resolve_path
from iruka_vfs.runtime.filesystem import (
    get_or_create_child_dir,
    get_or_create_child_file,
    get_or_create_root,
    get_or_create_session,
    write_file,
)
from iruka_vfs.runtime_seed import WorkspaceSeed
from iruka_vfs.service_ops.state import (
    clear_cached_workspace_state,
    get_cached_workspace_state,
    register_runtime_seed,
    set_cached_workspace_state,
)
from iruka_vfs.tree_view import render_virtual_tree
from iruka_vfs.workspace_mirror import (
    assert_workspace_tenant,
    build_workspace_mirror,
    delete_workspace_mirror,
    get_workspace_mirror,
    peek_workspace,
    set_active_workspace_scope,
    set_active_workspace_tenant,
    set_workspace_mirror,
    workspace_scope_for_db,
)
from iruka_vfs.workspace_state_serialization import serialize_workspace_mirror


VIRTUAL_PERSISTENCE_BINDING_KEY = "virtual_persistence_binding"


def _repositories():
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories

    return resolve_vfs_repositories()


def persistence_binding_for_db(db: Session | None) -> str:
    if db is None:
        return ""
    bind = db.get_bind()
    engine = getattr(bind, "engine", bind)
    url = getattr(engine, "url", None)
    if url is None:
        return f"{type(engine).__name__}:{id(engine)}"
    return str(url.render_as_string(hide_password=True))


def _assert_workspace_persistence_binding(db: Session | None, workspace: Any) -> str:
    current_binding = persistence_binding_for_db(db)
    if not current_binding:
        return ""
    metadata = dict(getattr(workspace, "metadata_json", {}) or {})
    existing_binding = str(metadata.get(VIRTUAL_PERSISTENCE_BINDING_KEY) or "").strip()
    if existing_binding and existing_binding != current_binding:
        raise ValueError(
            f"workspace is bound to persistence target '{existing_binding}', got '{current_binding}'"
        )
    return current_binding


def _ensure_checkpoint_worker_for_db(db: Session | None) -> None:
    from iruka_vfs.mirror.checkpoint import ensure_workspace_checkpoint_worker

    if db is None:
        return
    bind = db.get_bind()
    if bind is not None:
        ensure_workspace_checkpoint_worker(bind, workspace_scope_for_db(db))


def ensure_virtual_workspace(
    db: Session,
    workspace: Any,
    workspace_seed: WorkspaceSeed,
    *,
    include_tree: bool = True,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    persistence_binding = _assert_workspace_persistence_binding(db, workspace)
    _ensure_checkpoint_worker_for_db(db)
    register_runtime_seed(int(workspace.id), tenant_key, workspace_seed)
    set_active_workspace_tenant(tenant_key)
    set_active_workspace_scope(scope_key)
    try:
        # Only whether the mirror is still there matters here, not its contents.
        mirror = peek_workspace(
            workspace.id,
            tenant_key=tenant_key,
            scope_key=scope_key,
        )
        cached = get_cached_workspace_state(scope_key, workspace.id)
        if mirror and not cached and getattr(mirror, "session_id", None) is not None:
            # The mirror is live in the state store but this process has not seen it: another
            # process created it, or this one restarted. The store is the source of truth and
            # may hold changes the repository does not have yet, so use it as it is. Building
            # a new mirror from the repository here would overwrite those changes and the
            # access mode.
            cached = {"workspace_id": workspace.id, "session_id": int(mirror.session_id)}
            set_cached_workspace_state(scope_key, workspace.id, cached)
        if cached and mirror:
            if include_tree:
                cached["tree"] = render_virtual_tree(db, workspace.id)
            return cached

        root = get_or_create_root(db, workspace.id)
        get_or_create_child_dir(db, workspace.id, root.id, "workspace")

        for path, content in workspace_seed.workspace_files.items():
            seed_workspace_file(
                db,
                workspace.id,
                path,
                content,
                op="sync_from_workspace_files",
                overwrite_existing=False,
            )

        return _finalize_workspace_bootstrap(
            db,
            workspace,
            workspace_seed,
            tenant_key=tenant_key,
            scope_key=scope_key,
            persistence_binding=persistence_binding,
            include_tree=include_tree,
        )
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def _finalize_workspace_bootstrap(
    db: Session,
    workspace: Any,
    workspace_seed: WorkspaceSeed,
    *,
    tenant_key: str,
    scope_key: str,
    persistence_binding: str,
    include_tree: bool,
) -> dict[str, Any]:
    """Persist workspace metadata, open the shell session, and publish the mirror."""
    metadata = dict(workspace.metadata_json or {})
    metadata["tenant_id"] = tenant_key
    metadata["virtual_writable_roots"] = [VFS_ROOT]
    metadata["virtual_readonly_roots"] = []
    metadata["virtual_access_mode"] = workspace_access_mode_from_metadata(metadata)
    metadata["virtual_workspace_files"] = sorted(
        normalize_workspace_path(path, require_file=True) for path in workspace_seed.workspace_files
    )
    if persistence_binding:
        metadata[VIRTUAL_PERSISTENCE_BINDING_KEY] = persistence_binding
    metadata["virtual_workspace_ready"] = True
    metadata.update(workspace_seed.metadata)
    if workspace.metadata_json != metadata or str(getattr(workspace, "tenant_id", "") or "") != tenant_key:
        _repositories().workspace.update_workspace_metadata(
            db,
            workspace_id=int(workspace.id),
            tenant_key=tenant_key,
            metadata_json=metadata,
        )
        workspace.metadata_json = dict(metadata)
        if hasattr(workspace, "tenant_id"):
            workspace.tenant_id = tenant_key

    session = get_or_create_session(db, workspace.id)
    mirror = build_workspace_mirror(db, workspace, session=session)
    set_workspace_mirror(mirror)
    snapshot = {
        "workspace_id": workspace.id,
        "session_id": session.id,
    }
    set_cached_workspace_state(scope_key, workspace.id, snapshot)
    if include_tree:
        snapshot["tree"] = render_virtual_tree(db, workspace.id)
    return snapshot


@dataclass(frozen=True)
class PlannedBootstrapNode:
    parent_path: str | None
    path: str
    name: str
    node_type: str
    content_text: str


def plan_workspace_snapshot(workspace_seed: WorkspaceSeed) -> list[PlannedBootstrapNode]:
    """Return every node the seed implies, parents before children."""
    nodes: dict[str, PlannedBootstrapNode] = {
        "/": PlannedBootstrapNode(parent_path=None, path="/", name="", node_type="dir", content_text=""),
    }
    _plan_dir_node(nodes, VFS_ROOT)
    for raw_path, content in workspace_seed.workspace_files.items():
        normalized = normalize_workspace_path(raw_path, require_file=True)
        existing = nodes.get(normalized)
        if existing is not None and existing.node_type == "dir":
            raise ValueError(f"workspace path exists as directory: {normalized}")
        parent_path, _, name = normalized.rpartition("/")
        _plan_dir_node(nodes, parent_path or "/")
        nodes[normalized] = PlannedBootstrapNode(
            parent_path=parent_path or "/",
            path=normalized,
            name=name,
            node_type="file",
            content_text=str(content),
        )
    return sorted(nodes.values(), key=lambda item: (_planned_path_depth(item.path), item.path))


def _plan_dir_node(nodes: dict[str, PlannedBootstrapNode], path: str) -> None:
    existing = nodes.get(path)
    if existing is not None:
        if existing.node_type != "dir":
            raise ValueError(f"workspace path exists as file: {path}")
        return
    parent_path, _, name = path.rpartition("/")
    resolved_parent = parent_path or "/"
    _plan_dir_node(nodes, resolved_parent)
    nodes[path] = PlannedBootstrapNode(
        parent_path=resolved_parent,
        path=path,
        name=name,
        node_type="dir",
        content_text="",
    )


def _planned_path_depth(path: str) -> int:
    return len([part for part in path.split("/") if part])


def _bulk_insert_bootstrap_nodes(
    db: Session,
    *,
    workspace_id: int,
    tenant_key: str,
    plan: list[PlannedBootstrapNode],
    chunk_size: int,
) -> int:
    """Insert the plan one tree level at a time so each batch knows its parents' ids."""
    batch_size = max(int(chunk_size), 1)
    created_by_path: dict[str, Any] = {}
    levels: dict[int, list[PlannedBootstrapNode]] = {}
    for item in plan:
        levels.setdefault(_planned_path_depth(item.path), []).append(item)

    for depth in sorted(levels):
        pending = levels[depth]
        for offset in range(0, len(pending), batch_size):
            batch = pending[offset : offset + batch_size]
            payloads = [
                {
                    "parent_id": None if item.parent_path is None else int(created_by_path[item.parent_path].id),
                    "name": item.name,
                    "node_type": item.node_type,
                    "content_text": item.content_text,
                    "version_no": 1,
                }
                for item in batch
            ]
            rows = _create_bootstrap_batch(db, tenant_key=tenant_key, workspace_id=workspace_id, payloads=payloads)
            if len(rows) != len(batch):
                raise ValueError(f"bulk bootstrap created {len(rows)} nodes, expected {len(batch)}")
            for item, row in zip(batch, rows):
                created_by_path[item.path] = row
    return len(created_by_path)


def _create_bootstrap_batch(
    db: Session,
    *,
    tenant_key: str,
    workspace_id: int,
    payloads: list[dict[str, Any]],
) -> list[Any]:
    node_repository = _repositories().node
    bulk_create = getattr(node_repository, "bulk_create_nodes", None)
    if bulk_create is not None:
        return list(bulk_create(db, tenant_key=tenant_key, workspace_id=workspace_id, payloads=payloads))
    # Host-supplied repositories written before bulk_create_nodes existed.
    return [
        node_repository.create_node(db, tenant_key=tenant_key, workspace_id=workspace_id, **payload)
        for payload in payloads
    ]


def bootstrap_workspace_snapshot(
    db: Session,
    workspace: Any,
    workspace_seed: WorkspaceSeed,
    *,
    include_tree: bool = True,
    tenant_id: str | None = None,
    chunk_size: int = 1000,
) -> dict[str, Any]:
    """Materialize a brand-new workspace with batched inserts.

    Same result as ``ensure_virtual_workspace``, which creates nodes one at a time. A
    workspace that already has nodes is handed to ``ensure_virtual_workspace`` unchanged.
    """
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    persistence_binding = _assert_workspace_persistence_binding(db, workspace)
    _ensure_checkpoint_worker_for_db(db)
    register_runtime_seed(int(workspace.id), tenant_key, workspace_seed)
    set_active_workspace_tenant(tenant_key)
    set_active_workspace_scope(scope_key)
    try:
        mirror = get_workspace_mirror(workspace.id, tenant_key=tenant_key, scope_key=scope_key)
        has_nodes = mirror is not None or _repositories().node.get_root(db, int(workspace.id), tenant_key) is not None
        if not has_nodes:
            _bulk_insert_bootstrap_nodes(
                db,
                workspace_id=int(workspace.id),
                tenant_key=tenant_key,
                plan=plan_workspace_snapshot(workspace_seed),
                chunk_size=chunk_size,
            )
            return _finalize_workspace_bootstrap(
                db,
                workspace,
                workspace_seed,
                tenant_key=tenant_key,
                scope_key=scope_key,
                persistence_binding=persistence_binding,
                include_tree=include_tree,
            )
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)
    return ensure_virtual_workspace(
        db,
        workspace,
        workspace_seed,
        include_tree=include_tree,
        tenant_id=tenant_key,
    )


def refresh_virtual_workspace(
    db: Session,
    workspace: Any,
    workspace_seed: WorkspaceSeed,
    *,
    include_tree: bool = True,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    persistence_binding = _assert_workspace_persistence_binding(db, workspace)
    _ensure_checkpoint_worker_for_db(db)
    register_runtime_seed(int(workspace.id), tenant_key, workspace_seed)
    set_active_workspace_tenant(tenant_key)
    set_active_workspace_scope(scope_key)
    try:
        current_mirror = get_workspace_mirror(
            int(workspace.id),
            tenant_key=tenant_key,
            scope_key=scope_key,
        )
        session = _repositories().session.get_active_session(db, int(workspace.id), tenant_key)
        if session is None:
            delete_workspace_mirror(
                int(workspace.id),
                tenant_id=tenant_key,
                scope_key=scope_key,
            )
            clear_cached_workspace_state(scope_key, int(workspace.id))
            session = get_or_create_session(db, int(workspace.id))
            mirror = build_workspace_mirror(db, workspace, session=session)
            set_workspace_mirror(mirror)
        else:
            mirror = build_workspace_mirror(db, workspace, session=session)
            if current_mirror is None or _refresh_signature(current_mirror) != _refresh_signature(mirror):
                delete_workspace_mirror(
                    int(workspace.id),
                    tenant_id=tenant_key,
                    scope_key=scope_key,
                )
                clear_cached_workspace_state(scope_key, int(workspace.id))
                set_workspace_mirror(mirror)
            else:
                mirror = current_mirror

        metadata = dict(mirror.workspace_metadata or {})
        if persistence_binding:
            metadata[VIRTUAL_PERSISTENCE_BINDING_KEY] = persistence_binding
        mirror.workspace_metadata = metadata
        snapshot = {
            "workspace_id": int(workspace.id),
            "session_id": int(session.id),
        }
        set_cached_workspace_state(scope_key, int(workspace.id), snapshot)
        if include_tree:
            snapshot["tree"] = render_virtual_tree(db, int(workspace.id))
        return snapshot
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def _refresh_signature(mirror) -> dict[str, Any]:
    payload = json.loads(serialize_workspace_mirror(mirror))
    payload.pop("tenant_key", None)
    payload.pop("scope_key", None)
    payload.pop("workspace_id", None)
    payload.pop("revision", None)
    payload.pop("checkpoint_revision", None)
    payload.pop("next_temp_id", None)
    return payload

def normalize_workspace_path(raw_path: str, *, require_file: bool = False) -> str:
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        raise ValueError("workspace path is required")
    if not cleaned.startswith("/"):
        cleaned = f"{VFS_ROOT.rstrip('/')}/{cleaned.lstrip('/')}"
    parts: list[str] = []
    for part in cleaned.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            raise ValueError(f"workspace path cannot contain '..': {raw_path}")
        parts.append(part)
    normalized = "/" + "/".join(parts)
    if not path_is_under(normalized, VFS_ROOT):
        raise ValueError(f"workspace path must stay under {VFS_ROOT}: {raw_path}")
    if require_file and normalized == VFS_ROOT:
        raise ValueError(f"workspace file path must not be the workspace root: {raw_path}")
    return normalized


def ensure_virtual_dir_path(db: Session, workspace_id: int, dir_path: str):
    normalized = normalize_workspace_path(dir_path)
    root = get_or_create_root(db, workspace_id)
    if normalized == "/":
        return root

    current = root
    for part in [item for item in normalized.split("/") if item]:
        child = resolve_path(db, workspace_id, int(current.id), part)
        if child:
            if child.node_type != "dir":
                raise ValueError(f"workspace path exists as file: {normalized}")
            current = child
            continue
        current = get_or_create_child_dir(db, workspace_id, int(current.id), part)
    return current


def seed_workspace_file(
    db: Session,
    workspace_id: int,
    path: str,
    content: str,
    *,
    op: str,
    overwrite_existing: bool = True,
    conflict_if_exists: bool = False,
) -> dict[str, Any]:
    from iruka_vfs.write_conflicts import build_overwrite_conflict

    normalized = normalize_workspace_path(path, require_file=True)
    parent_path, _, name = normalized.rpartition("/")
    parent = ensure_virtual_dir_path(db, workspace_id, parent_path or "/")
    node = resolve_path(db, workspace_id, int(parent.id), name)
    created = False
    if node:
        if node.node_type != "file":
            raise ValueError(f"workspace path exists as directory: {normalized}")
    else:
        node = get_or_create_child_file(db, workspace_id, int(parent.id), name, content)
        created = True

    version_no = get_node_version(db, node)
    if not overwrite_existing and not created:
        if conflict_if_exists:
            conflict = build_overwrite_conflict(normalized, source="host_write")
            conflict["version"] = int(version_no)
            conflict["created"] = False
            return conflict
        return {
            "path": normalized,
            "version": int(version_no),
            "created": False,
        }
    if overwrite_existing and not created and get_node_content(db, node) != content:
        version_no = write_file(db, node, content, op=op)
    return {
        "ok": True,
        "path": normalized,
        "version": int(version_no),
        "created": created,
    }


def workspace_access_mode_from_metadata(metadata: dict[str, Any] | None) -> str:
    raw_mode = str(dict(metadata or {}).get("virtual_access_mode") or VFS_ACCESS_MODE_HOST).strip().lower()
    if raw_mode not in {"host", "agent"}:
        return VFS_ACCESS_MODE_HOST
    return raw_mode
