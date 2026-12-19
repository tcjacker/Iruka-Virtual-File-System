from __future__ import annotations

from contextlib import contextmanager

from iruka_vfs.models import WorkspaceMirror
from iruka_vfs.service_ops.state import get_workspace_state_store
from iruka_vfs.workspace_state_serialization import (
    clone_node,
    deserialize_workspace_mirror,
    serialize_workspace_mirror,
    serialize_workspace_mirror_meta,
    serialize_workspace_nodes,
)

def get_workspace_mirror(
    workspace_id: int,
    tenant_key: str | None = None,
    scope_key: str | None = None,
) -> WorkspaceMirror | None:
    return get_workspace_state_store().get_workspace_mirror(
        workspace_id,
        tenant_key=tenant_key,
        scope_key=scope_key,
    )


def peek_workspace(
    workspace_id: int,
    tenant_key: str | None = None,
    scope_key: str | None = None,
):
    """Access metadata and dirty state without loading file contents (see WorkspacePeek)."""
    store = get_workspace_state_store()
    peek = getattr(store, "peek_workspace", None)
    if peek is not None:
        return peek(workspace_id, tenant_key=tenant_key, scope_key=scope_key)
    # A store supplied by the host that predates peek_workspace: read the whole mirror.
    from iruka_vfs.workspace_state_store import _peek_from_mirror

    mirror = store.get_workspace_mirror(workspace_id, tenant_key=tenant_key, scope_key=scope_key)
    return _peek_from_mirror(mirror) if mirror is not None else None


@contextmanager
def workspace_read_snapshot(workspace_id: int, tenant_key: str | None = None, scope_key: str | None = None):
    """Serve every read of this workspace inside the block from one copy, loaded on first use.

    For read-only work that looks at many nodes outside the workspace lock (the outline and
    path hints attached to a command result). With a Redis store each of those lookups would
    otherwise fetch and decode the whole workspace. A change made inside the block takes the
    lock, which drops the copy, so it never writes back stale data.
    """
    store = get_workspace_state_store()
    pin = getattr(store, "pin_mirror", None)
    token = None
    if pin is not None:
        if scope_key:
            workspace_ref = store.workspace_ref(workspace_id=workspace_id, tenant_key=tenant_key, scope_key=scope_key)
        else:  # find the scope the mirror is stored under
            state = peek_workspace(workspace_id, tenant_key=tenant_key)
            workspace_ref = state.ref if state is not None else None
        if workspace_ref is not None:
            token = pin(workspace_ref, None)
    try:
        yield
    finally:
        if token is not None:
            store.unpin_mirror(token)


def set_workspace_mirror(mirror: WorkspaceMirror) -> None:
    get_workspace_state_store().set_workspace_mirror(mirror)


def set_workspace_metadata(mirror: WorkspaceMirror) -> None:
    """Store ``mirror`` after a change that touched no node (mode, working directory, guidance).

    Stores that can write the metadata alone do so; the others store the whole mirror.
    """
    store = get_workspace_state_store()
    metadata_only = getattr(store, "set_workspace_metadata", None)
    if metadata_only is not None:
        metadata_only(mirror)
    else:
        store.set_workspace_mirror(mirror)


def delete_workspace_mirror(workspace_id: int, tenant_id: str | None = None, scope_key: str | None = None) -> None:
    get_workspace_state_store().delete_workspace_mirror(
        workspace_id,
        tenant_key=tenant_id,
        scope_key=scope_key,
    )


def workspace_lock(
    mirror: WorkspaceMirror | None = None,
    *,
    workspace_id: int | None = None,
) -> object:
    return get_workspace_state_store().workspace_lock(mirror=mirror, workspace_id=workspace_id)
