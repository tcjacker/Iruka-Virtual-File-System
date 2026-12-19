from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from iruka_vfs.constants import VFS_ACCESS_MODE_AGENT, VFS_ACCESS_MODE_HOST
from iruka_vfs.runtime_seed import WorkspaceSeed
from iruka_vfs.service_ops.bootstrap import ensure_virtual_workspace, workspace_access_mode_from_metadata
from iruka_vfs.workspace_mirror import (
    assert_workspace_tenant,
    peek_workspace,
    mutate_workspace_mirror,
    workspace_scope_for_db,
)


def _repositories():
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories

    return resolve_vfs_repositories()


def workspace_access_mode_for_runtime(
    workspace: Any | None,
    workspace_id: int,
    tenant_key: str,
    scope_key: str | None = None,
) -> str:
    state = peek_workspace(workspace_id, tenant_key=tenant_key, scope_key=scope_key)
    if state:
        return workspace_access_mode_from_metadata(dict(state.workspace_metadata or {}))
    return workspace_access_mode_from_metadata(dict(getattr(workspace, "metadata_json", {}) or {}))


def assert_workspace_access_mode(
    workspace: Any,
    *,
    tenant_key: str,
    required_mode: str,
    scope_key: str | None = None,
) -> str:
    actual_mode = workspace_access_mode_for_runtime(workspace, int(workspace.id), tenant_key, scope_key=scope_key)
    if actual_mode != required_mode:
        raise PermissionError(f"workspace access mode is '{actual_mode}', required '{required_mode}'")
    return actual_mode


def assert_workspace_readable(
    workspace: Any,
    *,
    tenant_key: str,
    scope_key: str | None = None,
) -> str:
    actual_mode = workspace_access_mode_for_runtime(workspace, int(workspace.id), tenant_key, scope_key=scope_key)
    if actual_mode not in {VFS_ACCESS_MODE_HOST, VFS_ACCESS_MODE_AGENT}:
        raise PermissionError(f"workspace access mode is '{actual_mode}', required readable mode")
    return actual_mode


def get_workspace_access_mode(
    db: Session,
    workspace: Any,
    *,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
) -> str:
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    ensure_virtual_workspace(
        db,
        workspace,
        workspace_seed,
        include_tree=False,
        tenant_id=tenant_key,
    )
    return workspace_access_mode_for_runtime(workspace, int(workspace.id), tenant_key, scope_key=scope_key)


def set_workspace_access_mode(
    db: Session,
    workspace: Any,
    *,
    workspace_seed: WorkspaceSeed,
    mode: str,
    tenant_id: str | None = None,
    flush: bool = True,
) -> str:
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode not in {VFS_ACCESS_MODE_HOST, VFS_ACCESS_MODE_AGENT}:
        raise ValueError(f"unsupported workspace access mode: {mode}")
    scope_key = workspace_scope_for_db(db)
    ensure_virtual_workspace(
        db,
        workspace,
        workspace_seed,
        include_tree=False,
        tenant_id=tenant_key,
    )
    from iruka_vfs.service_ops.file_api import flush_workspace

    # Going to the agent: save what the host wrote, then switch. Going back to the host:
    # switch first, so the one save below covers the agent's changes and the mode together
    # and leaves the mirror clean (the next switch then has nothing to save).
    flush_after = flush and normalized_mode == VFS_ACCESS_MODE_HOST
    if flush and not flush_after:
        flush_workspace(int(workspace.id), tenant_id=tenant_key, scope_key=scope_key)
    current_mode = mutate_workspace_mirror(
        int(workspace.id),
        tenant_key=tenant_key,
        scope_key=scope_key,
        mutate=lambda mirror: _mutate_workspace_access_mode(
            db,
            workspace,
            tenant_key,
            mirror,
            normalized_mode,
        ),
        metadata_only=True,
    )
    if current_mode is None:
        raise ValueError(f"workspace mirror missing for workspace {workspace.id}")
    if flush_after:
        flush_workspace(int(workspace.id), tenant_id=tenant_key, scope_key=scope_key)
    return current_mode


def _mutate_workspace_access_mode(db: Session, workspace: Any, tenant_key: str, current, normalized_mode: str):
    metadata = dict(current.workspace_metadata or {})
    current_mode = workspace_access_mode_from_metadata(metadata)
    if current_mode == normalized_mode:
        return current_mode, False
    metadata["virtual_access_mode"] = normalized_mode
    current.workspace_metadata = metadata
    current.dirty_workspace_metadata = True
    current.revision += 1
    # The checkpoint writes the metadata (dirty_workspace_metadata above). Writing it through
    # the request session as well would leave a row lock in the caller's open transaction,
    # and the checkpoint, which holds the workspace lock while it writes the same row from
    # another connection, would wait on it for as long as the request waits for the workspace.
    _remember_workspace_metadata(workspace, metadata)
    return normalized_mode, True


def _remember_workspace_metadata(workspace: Any, metadata: dict[str, Any]) -> None:
    """Keep the caller's workspace object in step with the mirror without queueing a write."""
    try:
        from sqlalchemy.orm.attributes import set_committed_value

        set_committed_value(workspace, "metadata_json", dict(metadata))
    except Exception:  # not an ORM instance
        workspace.metadata_json = dict(metadata)


__all__ = [
    "assert_workspace_access_mode",
    "assert_workspace_readable",
    "get_workspace_access_mode",
    "set_workspace_access_mode",
    "workspace_access_mode_for_runtime",
]
