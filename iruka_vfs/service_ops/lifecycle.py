from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from iruka_vfs import runtime_state


def _repositories():
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories

    return resolve_vfs_repositories()


def close_workspace(db: Session, workspace: Any, *, tenant_id: str | None = None) -> dict[str, Any]:
    """Release everything this process and the state store hold for a workspace.

    With durable repositories the pending changes are flushed first, and a failed flush
    aborts the close so nothing is lost. In-memory repositories cannot outlive the
    process, so their copy of the workspace is dropped as well and no flush is needed.
    Closing a workspace that was never opened, or closing twice, is a no-op.
    """
    from iruka_vfs.cache.ops import drop_cache_entries
    from iruka_vfs.mirror.checkpoint import run_checkpoint_cycle
    from iruka_vfs.service_ops.state import clear_cached_workspace_state, get_workspace_state_store
    from iruka_vfs.workspace_mirror import (
        active_workspace_mirror,
        assert_workspace_tenant,
        set_active_workspace_mirror,
        workspace_scope_for_db,
    )

    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    workspace_id = int(workspace.id)
    purge = getattr(_repositories().workspace, "purge_workspace", None)
    store = get_workspace_state_store()

    if active_workspace_mirror(workspace_id) is not None:
        set_active_workspace_mirror(None)
    mirror = store.get_workspace_mirror(workspace_id, tenant_key=tenant_key, scope_key=scope_key)
    released = False
    node_ids: list[int] = []
    if mirror is not None:
        workspace_ref = store.workspace_ref(mirror=mirror)
        if purge is None:
            flushed, _ = run_checkpoint_cycle(workspace_ref)
            if not flushed:
                raise RuntimeError(
                    f"close: could not flush workspace {workspace_id}; its live state was kept so no changes are lost"
                )
        lock = store.workspace_lock(workspace_ref=workspace_ref)
        if not lock.acquire(blocking=True):
            raise TimeoutError(f"failed to acquire workspace lock: {workspace_id}")
        try:
            node_ids = [int(node_id) for node_id in mirror.nodes]
            store.delete_workspace_mirror(
                workspace_id,
                tenant_key=workspace_ref.tenant_key,
                scope_key=workspace_ref.scope_key,
            )
            released = True
        finally:
            try:
                lock.release()
            except Exception:
                pass

    clear_cached_workspace_state(scope_key, workspace_id)
    with runtime_state.runtime_seed_lock:
        runtime_state.runtime_seeds.pop((tenant_key, workspace_id), None)
    drop_cache_entries(node_ids)

    purged: dict[str, int] | None = None
    if purge is not None:
        purged = purge(db, workspace_id=workspace_id, tenant_key=tenant_key)
    return {
        "operation": "close",
        "workspace_id": workspace_id,
        "released": released,
        "purged": purged,
    }


__all__ = ["close_workspace"]
