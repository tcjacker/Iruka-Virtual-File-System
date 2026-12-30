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
    from iruka_vfs.mirror.checkpoint import mirror_has_dirty_state
    from iruka_vfs.mirror.durability import synchronous_writes, validate_live_snapshot
    from iruka_vfs.mirror.mutation import (
        _drop_stale_copy, _renew_before_write, mark_workspace_lock_held, release_workspace_lock,
    )
    from iruka_vfs.service_ops.bootstrap import _ensure_checkpoint_worker_for_db
    from iruka_vfs.service_ops.file_api import flush_workspace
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
    workspace_ref = store.workspace_ref(workspace_id=workspace_id, tenant_key=tenant_key, scope_key=scope_key)
    if purge is None:
        if synchronous_writes():
            # close may be the first access since an upgrade. Save any
            # matching legacy history and named agents before evicting it.
            state = store.peek_workspace(workspace_id, tenant_key=tenant_key, scope_key=scope_key)
            if state is not None:
                validate_live_snapshot(db, workspace, state)
        _ensure_checkpoint_worker_for_db(db)
        if not flush_workspace(workspace_id, tenant_id=tenant_key, scope_key=scope_key, db=db):
            raise RuntimeError(
                f"close: could not flush workspace {workspace_id}; its live state was kept so no changes are lost"
            )

    released = False
    purged = None
    lock = store.workspace_lock(workspace_ref=workspace_ref)
    if not lock.acquire(blocking=True):
        raise TimeoutError(f"failed to acquire workspace lock: {workspace_id}")
    try:
        # Flush releases the lock between batches. A writer may have acquired it
        # after the final batch, so only discard a fresh, clean copy under lock.
        _drop_stale_copy(store, workspace_ref)
        mirror = store.load_workspace_mirror(workspace_ref)
        _renew_before_write(lock, workspace_id)
        if mirror is not None:
            if purge is None and mirror_has_dirty_state(mirror):
                raise RuntimeError(
                    f"close: workspace {workspace_id} changed during close; its live state was kept. Retry close()"
                )
            with mark_workspace_lock_held(workspace_ref, lock):
                store.delete_workspace_mirror(
                    workspace_id,
                    tenant_key=workspace_ref.tenant_key,
                    scope_key=workspace_ref.scope_key,
                )
            drop_cache_entries(mirror.nodes)
            released = True

        if purge is not None:
            purged = purge(db, workspace_id=workspace_id, tenant_key=tenant_key)
        clear_cached_workspace_state(scope_key, workspace_id, tenant_key=tenant_key)
        with runtime_state.runtime_seed_lock:
            runtime_state.runtime_seeds.pop((scope_key, tenant_key, workspace_id), None)
    finally:
        release_workspace_lock(lock, workspace_id)
    return {
        "operation": "close",
        "workspace_id": workspace_id,
        "released": released,
        "purged": purged,
    }


__all__ = ["close_workspace"]
