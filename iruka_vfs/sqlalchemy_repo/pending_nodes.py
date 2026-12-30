"""Incremental node storage in the same SQL transaction as the recovery manifest."""
from __future__ import annotations

from sqlalchemy import delete, insert, select

from iruka_vfs.errors import WorkspaceRowsMissing
from iruka_vfs.sqlalchemy_models import VFSBackgroundNode as Node
from iruka_vfs.workspace_state_serialization import _serialize_node_payload


def _scope(mirror):
    return Node.workspace_id == mirror.workspace_id, Node.tenant_id == mirror.tenant_key


def clear_nodes(db, mirror):
    db.execute(delete(Node).where(*_scope(mirror)))


def replace_nodes(db, mirror, manifest, receipt=None):
    """Rewrite only edits, removals and the children of newly assigned parents."""
    dirty = set(manifest["structure"]) | set(manifest["content"])
    remap = receipt.remap if receipt else {}
    if receipt:
        changed = set(receipt.written)
        for parent in remap:
            changed.update(mirror.children_by_parent.get(parent, ()))
    elif not is_incremental(mirror):
        # Upgrade an inline generation under the same lock as its replacement.
        changed = dirty
    else:
        changed = mirror.changed_node_ids

    if is_incremental(mirror):
        ids = list(changed)
        for start in range(0, len(ids), 500):
            db.execute(delete(Node).where(*_scope(mirror), Node.node_id.in_(ids[start:start + 500])))
    rows = []
    for key in changed & dirty:
        row = _serialize_node_payload(mirror.nodes[key])
        row["parent_id"] = remap.get(row["parent_id"], row["parent_id"])
        rows.append(dict(workspace_id=mirror.workspace_id, tenant_id=mirror.tenant_key, node_id=key, payload=row))
    if rows:
        db.execute(insert(Node), rows)
    manifest["nodes"] = sorted(dirty)
    manifest["incremental"] = True
    return [row["payload"] for row in rows]


def is_incremental(mirror):
    # Inline generations were 32 hexadecimal characters. A non-hex prefix
    # lets a warm writer choose the format without fetching the old JSON.
    return (mirror.background_id or "").startswith("n")


def read_nodes(db, mirror, data):
    if not data.get("incremental"):
        return data["nodes"]
    rows = dict(db.execute(select(Node.node_id, Node.payload).where(*_scope(mirror))).tuples().all())
    if set(rows) != set(data["nodes"]) or any(key != row["id"] for key, row in rows.items()):
        raise WorkspaceRowsMissing("the SQL background record has incomplete node updates")
    return rows.values()
