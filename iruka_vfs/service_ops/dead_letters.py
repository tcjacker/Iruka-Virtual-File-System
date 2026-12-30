from __future__ import annotations

from typing import Any


def list_dead_letter_workspaces() -> list[dict[str, Any]]:
    """Workspaces whose background checkpoint gave up after repeated failures.

    Their changes are in the live mirror. A SQL commit may be awaiting confirmation. Each
    entry carries the workspace id, tenant, database scope, failure count, the reason,
    the last error and how often the worker has retried it since. The worker retries
    every ``VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS``; an entry disappears once saved.
    """
    from iruka_vfs.service_ops.state import get_workspace_state_store

    store = get_workspace_state_store()
    entries: list[dict[str, Any]] = []
    for workspace_ref in store.list_dead_letter_refs():
        payload = dict(store.get_dead_letter_payload(workspace_ref) or {})
        last_failure = dict(payload.get("last_failure") or {})
        entries.append(
            {
                "workspace_id": int(workspace_ref.workspace_id),
                "tenant_id": str(workspace_ref.tenant_key),
                "scope_key": str(workspace_ref.scope_key),
                "failure_count": int(payload.get("failure_count") or 0),
                "reason": str(payload.get("reason") or ""),
                "dead_lettered_at": payload.get("ts"),
                "auto_retries": int(payload.get("auto_retries") or 0),
                "error_type": last_failure.get("error_type"),
                "error_message": last_failure.get("error_message") or last_failure.get("error"),
            }
        )
    return entries


def retry_dead_letter_workspace(
    workspace_id: int,
    *,
    tenant_id: str | None = None,
    scope_key: str | None = None,
) -> dict[str, Any]:
    """Try once more to persist a dead-lettered workspace, in the calling thread.

    On success the workspace leaves the dead-letter list and background checkpoints
    resume. On failure it stays there, with the new error recorded. ``scope_key`` is
    only needed when the same workspace id is dead-lettered under several databases;
    take it from ``list_dead_letter_workspaces()``.
    """
    from iruka_vfs.service_ops.file_api import flush_workspace
    from iruka_vfs.service_ops.state import get_workspace_state_store

    store = get_workspace_state_store()
    matches = [
        ref
        for ref in store.list_dead_letter_refs()
        if int(ref.workspace_id) == int(workspace_id)
        and (tenant_id is None or str(ref.tenant_key) == str(tenant_id))
        and (scope_key is None or str(ref.scope_key) == str(scope_key))
    ]
    if not matches:
        raise LookupError(f"workspace {workspace_id} is not dead-lettered")
    if len(matches) > 1:
        raise LookupError(
            f"workspace {workspace_id} is dead-lettered under several tenants or scopes; pass tenant_id and scope_key"
        )
    workspace_ref = matches[0]
    store.clear_error_payload(workspace_ref)
    # Apply the same SQL generation checks as an explicit handle flush.
    # A restored retry list can point at an older Redis snapshot.
    ok = flush_workspace(
        workspace_ref.workspace_id, tenant_id=workspace_ref.tenant_key, scope_key=workspace_ref.scope_key,
    )
    result: dict[str, Any] = {
        "operation": "retry_dead_letter",
        "workspace_id": int(workspace_ref.workspace_id),
        "tenant_id": str(workspace_ref.tenant_key),
        "scope_key": str(workspace_ref.scope_key),
        "flushed": bool(ok),
    }
    if not ok:
        error = dict(store.get_error_payload(workspace_ref) or {})
        result["error_type"] = error.get("error_type")
        result["error_message"] = error.get("error_message") or "flush returned false"
    return result


__all__ = ["list_dead_letter_workspaces", "retry_dead_letter_workspace"]
