from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, MutableMapping

from iruka_vfs.dependencies import get_vfs_dependencies
from iruka_vfs.errors import IncompleteWorkspaceSnapshot
from iruka_vfs.models import WorkspaceMirror


def _construct_row(row_type: type[object], **payload: object):
    annotations = getattr(row_type, "__annotations__", {})
    if annotations:
        payload = {key: value for key, value in payload.items() if key in annotations}
    return row_type(**payload)


def _virtual_file_node_model():
    return get_vfs_dependencies().VirtualFileNode


def _serialize_node_payload(node) -> dict[str, object]:
    from iruka_vfs import workspace_mirror as mirror_api

    return {
        "id": int(node.id),
        "tenant_id": str(getattr(node, "tenant_id", "") or mirror_api.effective_tenant_key()),
        "workspace_id": int(node.workspace_id),
        "parent_id": int(node.parent_id) if node.parent_id is not None else None,
        "name": str(node.name or ""),
        "node_type": str(node.node_type or "file"),
        "content_text": str(node.content_text or ""),
        "version_no": int(node.version_no or 1),
    }


def serialize_workspace_mirror(mirror: WorkspaceMirror) -> str:
    payload = _mirror_metadata(mirror)
    payload["nodes"] = _node_payloads(mirror.nodes)
    return json.dumps(payload, ensure_ascii=False)


def serialize_workspace_mirror_meta(mirror: WorkspaceMirror, *, shards=None, versioned=False, checksums=None) -> str:
    payload = _mirror_metadata(mirror, shards=shards)
    if versioned:
        payload["history_in_sql"] = True
        if shards is None:
            payload["node_snapshot_v1"] = True
    if checksums is not None:
        payload["redis_parts_v1"] = checksums
    return json.dumps(payload, ensure_ascii=False)


def history_in_sql(payload: dict) -> bool | None:
    """Early sharded snapshots did not identify the writer profile."""
    if payload.get("history_in_sql") or payload.get("node_snapshot_v1"):
        return True
    if "shards_v1" in payload and "redis_parts_v1" not in payload:
        return None
    return False


def redis_part_checksum(raw: str | bytes) -> str:
    """Hash the actual value in bounded chunks, including for large unsharded trees."""
    if isinstance(raw, bytes):
        return hashlib.sha256(raw).hexdigest()
    digest = hashlib.sha256()
    chunk = 64 * 1024
    for start in range(0, len(raw), chunk):
        digest.update(raw[start:start + chunk].encode("utf-8"))
    return digest.hexdigest()


def verify_redis_parts(payload, nodes, delta, history) -> dict[str, str]:
    """An old but well-formed value is as unsafe as a missing key."""
    parts = {"nodes": nodes, "delta": delta, "history": history}
    checksums = {name: redis_part_checksum(raw) for name, raw in parts.items() if raw is not None}
    # A legacy mirror gets its first manifest on the next publication.
    if "redis_parts_v1" in payload:
        expected = payload["redis_parts_v1"]
        if not isinstance(expected, dict):
            raise IncompleteWorkspaceSnapshot("invalid Redis mirror checksums")
        if expected.get("delta") != checksums.get("delta"):
            raise IncompleteWorkspaceSnapshot("incomplete Redis mirror: the pending node updates are missing or stale")
        if expected.get("history") != checksums.get("history"):
            raise IncompleteWorkspaceSnapshot("incomplete Redis mirror: file history is missing or stale")
        if expected != checksums:
            raise IncompleteWorkspaceSnapshot("incomplete Redis mirror: node snapshot is missing or stale")
    return checksums


def _mirror_metadata(mirror: WorkspaceMirror, *, shards=None) -> dict[str, object]:
    payload = {
        "tenant_key": mirror.tenant_key,
        "scope_key": mirror.scope_key,
        "workspace_id": mirror.workspace_id,
        "root_id": mirror.root_id,
        "session_id": mirror.session_id,
        "cwd_node_id": mirror.cwd_node_id,
        "workspace_metadata": dict(mirror.workspace_metadata),
        "revision": int(mirror.revision),
        "checkpoint_revision": int(mirror.checkpoint_revision),
        "pending_checkpoint_id": mirror.pending_checkpoint_id,
        "background_id": mirror.background_id,
        "committed_checkpoint_id": mirror.committed_checkpoint_id,
        "checkpoint_baseline_known": mirror.checkpoint_baseline_known,
        "requires_node_delta": mirror.requires_node_delta,
        "content_bytes": mirror.content_bytes,
        "dirty_content_node_ids": sorted(int(node_id) for node_id in mirror.dirty_content_node_ids),
        "dirty_structure_node_ids": sorted(int(node_id) for node_id in mirror.dirty_structure_node_ids),
        "dirty_session": bool(mirror.dirty_session),
        "dirty_workspace_metadata": bool(mirror.dirty_workspace_metadata),
        "next_temp_id": int(mirror.next_temp_id),
        "deleted_node_ids": [int(node_id) for node_id in getattr(mirror, "deleted_node_ids", None) or []],
        "agents": {str(name): dict(state) for name, state in (getattr(mirror, "agents", None) or {}).items()},
    }
    if shards is not None:
        payload["shards_v1"] = list(shards)
        if any(name.startswith("seed:") for name in payload["shards_v1"]):
            payload["workspace_metadata"].pop("virtual_workspace_files", None)
    else:
        payload["path_to_id"] = dict(mirror.path_to_id)
        payload["children_by_parent"] = {
            "null" if parent_id is None else str(parent_id): child_ids
            for parent_id, child_ids in mirror.children_by_parent.items()
        }
    return payload


def _node_payloads(nodes: Mapping[int, object]) -> dict:
    from iruka_vfs.mirror.shards import ShardMap

    if isinstance(nodes, (_SnapshotNodes, ShardMap)):
        return nodes.payloads()
    return {str(node_id): _serialize_node_payload(node) for node_id, node in nodes.items()}


def serialize_workspace_nodes(nodes: Mapping[int, object], *, committed_checkpoint_id: str | None = None) -> str:
    payload = _node_payloads(nodes)
    if committed_checkpoint_id:
        payload = {"committed_checkpoint_id": committed_checkpoint_id, "nodes": payload}
    return json.dumps(payload, ensure_ascii=False)


def _decode_node(node_model, node_payload, tenant_key):
    from iruka_vfs.sqlalchemy_models import VFSFileNode

    fields = dict(
        id=int(node_payload["id"]),
        tenant_id=str(node_payload.get("tenant_id") or tenant_key),
        workspace_id=int(node_payload["workspace_id"]),
        parent_id=int(node_payload["parent_id"]) if node_payload.get("parent_id") is not None else None,
        name=str(node_payload.get("name") or ""),
        node_type=str(node_payload.get("node_type") or "file"),
        content_text=str(node_payload.get("content_text") or ""),
        version_no=int(node_payload.get("version_no") or 1),
    )
    if node_model is VFSFileNode:
        # Mirror nodes never join a Session. Populate only the validated fields
        # above. Subsequent assignments still use SQLAlchemy instrumentation.
        node = VFSFileNode()
        vars(node).update(fields)
        return node
    return node_model(**fields)


class _SnapshotNodes(MutableMapping[int, object]):
    """Materialize built-in ORM rows on first access within one Redis snapshot.

    The decoded JSON belongs only to this read. Untouched rows can go straight
    back into a full snapshot without constructing and inspecting ORM objects.
    """

    def __init__(self, rows: dict, tenant_key: str):
        self._rows = {int(key): item for key, item in rows.items()}
        self._tenant_key = tenant_key

    def __getitem__(self, key):
        row = self._rows[key]
        if isinstance(row, dict):
            from iruka_vfs.sqlalchemy_models import VFSFileNode

            row = self._rows[key] = _decode_node(VFSFileNode, row, self._tenant_key)
        return row

    def __setitem__(self, key, node):
        self._rows[key] = node

    def __delitem__(self, key):
        del self._rows[key]

    def __contains__(self, key):
        return key in self._rows

    def __iter__(self):
        return iter(self._rows)

    def __len__(self):
        return len(self._rows)

    def payloads(self):
        return {
            str(key): value if isinstance(value, dict) else _serialize_node_payload(value)
            for key, value in self._rows.items()
        }


def deserialize_workspace_nodes(raw_value: str | None) -> dict[int, object]:
    from iruka_vfs import workspace_mirror as mirror_api

    if not raw_value:
        return {}
    model = _virtual_file_node_model()
    tenant = mirror_api.effective_tenant_key()
    rows = json.loads(raw_value)
    return {int(key): _decode_node(model, item, tenant) for key, item in rows.get("nodes", rows).items()}


def _read_split_nodes(payload, base, updates, dirty_ids):
    # A partial Redis restore can pair the latest metadata with old file
    # rows. A synchronous mirror has no outstanding content delta.
    if payload.get("node_snapshot_v1") and updates:
        raise IncompleteWorkspaceSnapshot("unexpected content delta on a committed Redis snapshot")
    try:
        rows = json.loads(base) if base else {}
        delta = json.loads(updates) if updates else {}
    except (TypeError, ValueError) as exc:
        raise IncompleteWorkspaceSnapshot("invalid Redis node snapshot") from exc
    if not isinstance(rows, dict) or not isinstance(delta, dict):
        raise IncompleteWorkspaceSnapshot("invalid Redis node snapshot")
    if payload.get("node_snapshot_v1") or "committed_checkpoint_id" in rows:
        expected = payload.get("committed_checkpoint_id")
        if not expected or rows.get("committed_checkpoint_id") != expected or not isinstance(rows.get("nodes"), dict):
            raise IncompleteWorkspaceSnapshot("Redis node snapshot and checkpoint versions differ")
        rows = rows["nodes"]
    if payload.get("requires_node_delta"):
        # A partial delta would silently fall back to stale base content.
        if not delta or any(str(key) not in delta for key in dirty_ids):
            raise IncompleteWorkspaceSnapshot("incomplete Redis mirror: the pending node updates are missing")
    rows.update(delta)
    return rows


def deserialize_workspace_mirror(
    raw_value: str | dict,
    *,
    raw_nodes_value: str | None = None,
    raw_dirty_nodes_value: str | None = None,
    tables=None,
) -> WorkspaceMirror:
    from iruka_vfs import workspace_mirror as mirror_api
    from iruka_vfs.sqlalchemy_models import VFSFileNode

    payload = raw_value if isinstance(raw_value, dict) else json.loads(raw_value)
    tenant_key = str(payload.get("tenant_key") or "default")
    embedded = "nodes" in payload
    dirty_content = {int(key) for key in payload.get("dirty_content_node_ids") or payload.get("dirty_node_ids") or []}
    dirty_structure = {int(key) for key in payload.get("dirty_structure_node_ids") or []}
    model = _virtual_file_node_model()
    if "shards_v1" in payload:
        if tables is None:
            raise IncompleteWorkspaceSnapshot("incomplete Redis mirror: missing shard data")
        nodes, paths, children_by_parent = tables
    else:
        rows = payload["nodes"] if embedded else _read_split_nodes(
            payload, raw_nodes_value, raw_dirty_nodes_value, dirty_content | dirty_structure
        )
        if model is VFSFileNode and not embedded:
            nodes = _SnapshotNodes(rows, tenant_key)
        else:
            # A custom constructor can require arguments or normalize its input.
            nodes = {int(key): _decode_node(model, item, tenant_key) for key, item in rows.items()}
        paths = {str(path): int(node_id) for path, node_id in (payload.get("path_to_id") or {}).items()}
        children_by_parent = {}
        for raw_parent, raw_child_ids in (payload.get("children_by_parent") or {}).items():
            parent_id = None if raw_parent == "null" else int(raw_parent)
            children_by_parent[parent_id] = [int(item) for item in raw_child_ids or []]
    if int(payload["root_id"]) not in nodes:
        raise IncompleteWorkspaceSnapshot("incomplete workspace snapshot: the root node is missing")
    return WorkspaceMirror(
        tenant_key=tenant_key,
        scope_key=str(payload.get("scope_key") or mirror_api.effective_workspace_scope()),
        workspace_id=int(payload["workspace_id"]),
        root_id=int(payload["root_id"]),
        session_id=int(payload["session_id"]),
        cwd_node_id=int(payload["cwd_node_id"]),
        nodes=nodes,
        path_to_id=paths,
        children_by_parent=children_by_parent,
        workspace_metadata=dict(payload.get("workspace_metadata") or {}),
        revision=int(payload.get("revision") or 1),
        checkpoint_revision=int(payload.get("checkpoint_revision") or 0),
        pending_checkpoint_id=payload.get("pending_checkpoint_id"),
        background_id=payload.get("background_id"),
        committed_checkpoint_id=payload.get("committed_checkpoint_id"),
        checkpoint_baseline_known=bool(payload.get("checkpoint_baseline_known") or payload.get("committed_checkpoint_id")),
        requires_node_delta=not embedded and tables is None and bool(raw_dirty_nodes_value),
        history_in_sql=history_in_sql(payload),
        content_bytes=payload.get("content_bytes") if model is VFSFileNode else None,
        dirty_content_node_ids=dirty_content,
        dirty_structure_node_ids=dirty_structure,
        dirty_session=bool(payload.get("dirty_session")),
        dirty_workspace_metadata=bool(payload.get("dirty_workspace_metadata")),
        next_temp_id=int(payload.get("next_temp_id") or -1),
        deleted_node_ids=[int(node_id) for node_id in list(payload.get("deleted_node_ids") or [])],
        agents={str(name): dict(state) for name, state in dict(payload.get("agents") or {}).items()},
    )


def clone_node(node):
    from iruka_vfs import workspace_mirror as mirror_api

    return _construct_row(
        _virtual_file_node_model(),
        id=int(node.id or 0),
        tenant_id=str(getattr(node, "tenant_id", "") or mirror_api.effective_tenant_key()),
        workspace_id=int(node.workspace_id),
        parent_id=int(node.parent_id) if node.parent_id is not None else None,
        name=str(node.name or ""),
        node_type=str(node.node_type or "file"),
        content_text=str(node.content_text or ""),
        version_no=int(node.version_no or 1),
        created_at=getattr(node, "created_at", None),
        updated_at=getattr(node, "updated_at", None),
    )
