"""A coalesced SQL recovery record for the built-in Redis background profile.

The active session holds a small generation marker. The separate row holds
the changed nodes and bounded auxiliary state, never a copy of the tree.
Both change under the same session lock as the ordinary checkpoint receipt.
"""
from __future__ import annotations

from uuid import uuid4

from sqlalchemy import delete, insert, select, update

from iruka_vfs.errors import WorkspaceDurabilityError, WorkspaceRowsMissing
from iruka_vfs.mirror.receipt import CheckpointReceipt
from iruka_vfs.sqlalchemy_models import VFSBackgroundWrite as Pending, VFSFileNode
from iruka_vfs.sqlalchemy_repo import pending_nodes
from iruka_vfs.sqlalchemy_repo.session import checkpoint_payload
from iruka_vfs.workspace_state_serialization import _decode_node, _serialize_node_payload


_MARKER = "_iruka_background_v1"
_INLINE_NODE_LIMIT = 16


def generation(session):
    return (session.env_json or {}).get(_MARKER)


def _marker(session, value):
    env = dict(session.env_json or {})
    if value:
        env[_MARKER] = value
    else:
        env.pop(_MARKER, None)
    session.env_json = env


def check_base(session, mirror):
    """A stale Redis lease or old backup may not replace later acknowledged edits."""
    if (
        session is None or session.id != mirror.session_id
        or generation(session) != mirror.background_id
        or (mirror.checkpoint_baseline_known and checkpoint_payload(session).get("id") != mirror.committed_checkpoint_id)
    ):
        raise WorkspaceDurabilityError("the background recovery record changed, reload before retrying")


def _scope(mirror):
    return (Pending.workspace_id == mirror.workspace_id, Pending.tenant_id == mirror.tenant_key)


def require_no_orphan(db, workspace_id, tenant_key):
    """A replaced or missing shell session must never hide a pending SQL write."""
    pending = db.scalar(select(Pending.generation).where(
        Pending.workspace_id == workspace_id, Pending.tenant_id == tenant_key,
    ))
    if pending is not None:
        raise WorkspaceRowsMissing("an outstanding background write lost its original SQL session marker")


def _snapshot(mirror, receipt=None):
    """Project the remaining delta without mutating the pre-COMMIT mirror."""
    remap = receipt.remap if receipt else {}
    saved = set(receipt.written) if receipt else set()
    deleted = set(receipt.deleted) if receipt else set()
    structure = mirror.dirty_structure_node_ids - saved
    content = mirror.dirty_content_node_ids - saved
    removed = [key for key in mirror.deleted_node_ids if key not in deleted]
    session_dirty = mirror.dirty_session and not (receipt and receipt.session_saved)
    metadata_dirty = mirror.dirty_workspace_metadata and not (receipt and receipt.metadata_saved)
    if receipt and not (structure or content or removed or session_dirty or metadata_dirty):
        return None
    nodes = []
    inline = not pending_nodes.is_incremental(mirror)
    for key in (sorted(structure | content) if inline else ()):
        row = _serialize_node_payload(mirror.nodes[key])
        row["parent_id"] = remap.get(row["parent_id"], row["parent_id"])
        nodes.append(row)
    agents = {name: dict(state) for name, state in mirror.agents.items()}
    for state in agents.values():
        if state.get("cwd") in remap:
            state["cwd"] = remap[state["cwd"]]
    metadata = dict(mirror.workspace_metadata) if metadata_dirty else None
    if metadata is not None:
        # The seed list is maintained by SQL bootstrap alone. A guidance
        # change must not copy a 100k-path seed manifest on each edit.
        metadata.pop("virtual_workspace_files", None)
    return dict(
        base=receipt.id if receipt else mirror.committed_checkpoint_id,
        revision=mirror.revision, next_temp_id=mirror.next_temp_id, nodes=nodes,
        structure=sorted(structure), content=sorted(content), deleted=removed,
        cwd=remap.get(mirror.cwd_node_id, mirror.cwd_node_id), session_dirty=session_dirty,
        metadata=metadata, agents=agents,
        # Saved versions are immutable. Record their retained positions
        # without rewriting the entire history budget on every operation.
        history={
            str(remap.get(key, key)): [
                entry["version"] if entry.get("stored") else entry for entry in entries
            ]
            for key, entries in mirror.file_history.items()
        },
    )


def record_write(db, session, mirror):
    """Replace outstanding work under the SQL lock, before the client sees success."""
    from iruka_vfs.sqlalchemy_repo.workspace_state import validate_background_payload

    payload = _snapshot(mirror)
    incremental = pending_nodes.is_incremental(mirror) or len(payload["nodes"]) > _INLINE_NODE_LIMIT
    token = "n" + uuid4().hex[1:] if incremental else uuid4().hex
    rows = pending_nodes.replace_nodes(db, mirror, payload) if incremental else payload["nodes"]
    validate_background_payload(db, {**payload, "nodes": rows})
    values = dict(generation=token, session_id=session.id, payload=payload)
    if mirror.background_id:
        result = db.execute(update(Pending).where(
            *_scope(mirror), Pending.generation == mirror.background_id,
        ).values(**values))
        if result.rowcount != 1:
            raise WorkspaceRowsMissing("the previous SQL background record is missing")
    else:
        db.execute(insert(Pending).values(workspace_id=mirror.workspace_id, tenant_id=mirror.tenant_key, **values))
    _marker(session, token)
    mirror.background_id = token


def advance_checkpoint(db, session, mirror, receipt):
    """Update the recovery row atomically with files, including each partial batch."""
    from iruka_vfs.sqlalchemy_repo.workspace_state import checkpoint_auxiliary_state

    remaining = _snapshot(mirror, receipt)
    if remaining is None:
        if pending_nodes.is_incremental(mirror):
            pending_nodes.clear_nodes(db, mirror)
        if mirror.background_id:
            result = db.execute(delete(Pending).where(*_scope(mirror), Pending.generation == mirror.background_id))
            if result.rowcount != 1:
                raise WorkspaceRowsMissing("the SQL background record was lost before confirmation")
            _marker(session, None)
        return checkpoint_auxiliary_state(db, mirror, receipt.remap)
    if mirror.background_id:
        if pending_nodes.is_incremental(mirror):
            pending_nodes.replace_nodes(db, mirror, remaining, receipt)
        result = db.execute(update(Pending).where(
            *_scope(mirror), Pending.generation == mirror.background_id,
        ).values(payload=remaining))
        if result.rowcount != 1:
            raise WorkspaceRowsMissing("the background record changed during checkpoint")
    return None


def reconcile_before_edit(db, mirror, ref):
    """Resolve an interrupted checkpoint before capturing the next cumulative delta."""
    from iruka_vfs.cache.ops import cache_metric_inc
    from iruka_vfs.mirror.durability import lock_committed_session
    from iruka_vfs.service_ops.bootstrap import _setup_session

    with _setup_session(db) as own:
        session = lock_committed_session(own, ref.workspace_id, ref.tenant_key)
        if session is None:
            raise WorkspaceRowsMissing("background checkpoint session disappeared")
        receipt = CheckpointReceipt.matching(mirror.pending_checkpoint_id, checkpoint_payload(session) or None)
        if receipt is not None:
            from iruka_vfs.dependency_resolution import resolve_vfs_repositories

            ids = {receipt.remap.get(key, key) for key in receipt.written}
            resolve_vfs_repositories().node.require_workspace_nodes(
                own, tenant_key=mirror.tenant_key, workspace_id=mirror.workspace_id,
                node_ids=ids | {mirror.root_id},
            )
            receipt.confirm_locked(mirror)
            cache_metric_inc("checkpoint_recovered")
        else:
            mirror.pending_checkpoint_id = None
        check_base(session, mirror)


def restore_delta(db, session, mirror):
    """Overlay only the unsaved portion of the latest acknowledged state."""
    from iruka_vfs.mirror.indexing import rebuild_workspace_mirror_indexes_locked

    token = generation(session)
    if not token:
        return
    pending = db.scalar(select(Pending).where(*_scope(mirror)))
    if (pending is None or pending.session_id != session.id or pending.generation != token
            or pending.payload["base"] != mirror.committed_checkpoint_id):
        raise WorkspaceRowsMissing("the SQL background record is missing or inconsistent with its receipt")
    data = pending.payload
    mirror.background_id = token
    mirror.revision = data["revision"]
    mirror.next_temp_id = data["next_temp_id"]
    expected = set(data["structure"]) | set(data["content"])
    rows = pending_nodes.read_nodes(db, mirror, data)
    if len(rows) != len(expected) or {row["id"] for row in rows} != expected:
        raise WorkspaceRowsMissing("the SQL background record has incomplete node updates")
    mirror.deleted_node_ids = data["deleted"]
    for key in data["deleted"]:
        mirror.nodes.pop(key, None)
    for row in rows:
        if row["workspace_id"] != mirror.workspace_id or row["tenant_id"] != mirror.tenant_key:
            raise WorkspaceDurabilityError("background node belongs to another workspace")
        mirror.nodes[row["id"]] = _decode_node(VFSFileNode, row, mirror.tenant_key)
    mirror.dirty_content_node_ids = set(data["content"])
    mirror.dirty_structure_node_ids = set(data["structure"])
    mirror.dirty_session = data["session_dirty"]
    mirror.cwd_node_id = data["cwd"]
    if data["metadata"] is not None:
        mirror.dirty_workspace_metadata = True
        mirror.workspace_metadata.update(data["metadata"])
    mirror.agents = data["agents"]
    mirror.file_history = _restore_history(db, mirror, data["history"])
    mirror.history_dirty = True
    rebuild_workspace_mirror_indexes_locked(mirror)


def _restore_history(db, mirror, history):
    from iruka_vfs.sqlalchemy_repo.workspace_state import load_history

    if not any(isinstance(item, int) for rows in history.values() for item in rows):
        return {int(key): entries for key, entries in history.items()}
    load_history(db, mirror)
    saved = {
        (key, entry["version"]): entry
        for key, entries in mirror.file_history.items() for entry in entries
    }
    try:
        return {
            int(key): [saved[int(key), item] if isinstance(item, int) else item for item in entries]
            for key, entries in history.items()
        }
    except KeyError as exc:
        raise WorkspaceRowsMissing("a retained background version is missing from SQL") from exc


def _current(state, session) -> bool:
    if state is None or state.history_in_sql or session is None or state.session_id != session.id:
        return False
    if state.history_in_sql is None and not state.dirty and "history_chars" in checkpoint_payload(session):
        # Older sharded sync mirrors predate the explicit history marker.
        return False
    receipt_id = checkpoint_payload(session).get("id")
    token = generation(session)
    if receipt_id and receipt_id == state.pending_checkpoint_id:
        # An interrupted checkpoint still represents the same logical tree
        # until a later foreground transaction replaces its generation.
        return token is None or token == state.background_id
    return token == state.background_id and receipt_id == state.committed_checkpoint_id


def publish_recovered(own, session, ref):
    """Rebuild under both locks. A delta may refer to a missing or stale Redis base."""
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories
    from iruka_vfs.mirror.indexing import build_workspace_mirror
    from iruka_vfs.service_ops.bootstrap import _keep_bootstrap_lock
    from iruka_vfs.service_ops.state import get_workspace_state_store

    workspace = resolve_vfs_repositories().workspace.get_workspace(own, ref.workspace_id, ref.tenant_key)
    if workspace is None:
        raise WorkspaceRowsMissing("cannot recover a background write without its workspace")
    mirror = build_workspace_mirror(own, workspace, session=session)
    mirror.scope_key = ref.scope_key
    mirror.nodes_snapshot_stale = True
    mirror.history_dirty = True
    _keep_bootstrap_lock(ref.workspace_id, ref.tenant_key, ref.scope_key)
    store = get_workspace_state_store()
    store.set_workspace_mirror(mirror)
    return store.peek_workspace(ref.workspace_id, tenant_key=ref.tenant_key, scope_key=ref.scope_key)


def validate_background(db, ref, state, *, flushing=False):
    """A successful COMMIT may have been followed by no Redis publication at all."""
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories
    from iruka_vfs.mirror.durability import lock_committed_session, require_clean, synchronous_writes
    from iruka_vfs.mirror.mutation import _drop_stale_copy
    from iruka_vfs.service_ops.bootstrap import _setup_session, _workspace_bootstrap_lock
    from iruka_vfs.service_ops.state import get_workspace_state_store

    with _setup_session(db) as own:
        session = resolve_vfs_repositories().session.get_active_session(own, ref.workspace_id, ref.tenant_key)
        if session is None:
            require_no_orphan(own, ref.workspace_id, ref.tenant_key)
            if state is not None:
                raise WorkspaceRowsMissing("the committed shell session disappeared")
            return None
        if synchronous_writes():
            require_clean(bool(generation(session)))
        if flushing and not generation(session):
            require_no_orphan(own, ref.workspace_id, ref.tenant_key)
            return state
        if _current(state, session):
            return state

    store = get_workspace_state_store()
    with _workspace_bootstrap_lock(ref.workspace_id, ref.tenant_key, ref.scope_key):
        _drop_stale_copy(store, ref)
        latest = store.peek_workspace(ref.workspace_id, tenant_key=ref.tenant_key, scope_key=ref.scope_key)
        with _setup_session(db) as own:
            session = lock_committed_session(own, ref.workspace_id, ref.tenant_key, rebuilding=True)
            if session is None:
                raise WorkspaceRowsMissing("cannot recover without the original shell session")
            if _current(latest, session) or (flushing and not generation(session)):
                return latest
            return publish_recovered(own, session, ref)
