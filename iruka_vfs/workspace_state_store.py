from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Protocol

from iruka_vfs.models import WorkspaceMirror
from iruka_vfs.workspace_state_serialization import (
    deserialize_workspace_mirror,
    history_in_sql,
    redis_part_checksum,
    serialize_workspace_mirror_meta,
    serialize_workspace_nodes,
    verify_redis_parts,
)


class WorkspaceLock(Protocol):
    def acquire(self, blocking: bool = True) -> bool: ...

    def release(self) -> None: ...


@dataclass(frozen=True)
class WorkspaceStateRef:
    tenant_key: str
    workspace_id: int
    scope_key: str


@dataclass(frozen=True)
class WorkspacePeek:
    """What callers most often need to know about a workspace, without its file contents."""

    ref: WorkspaceStateRef
    workspace_metadata: dict
    dirty: bool
    session_id: int | None = None
    committed_checkpoint_id: str | None = None
    pending_checkpoint_id: str | None = None
    background_id: str | None = None
    history_in_sql: bool | None = False


def _peek_from_mirror(mirror: WorkspaceMirror) -> WorkspacePeek:
    return WorkspacePeek(
        ref=WorkspaceStateRef(str(mirror.tenant_key), int(mirror.workspace_id), str(mirror.scope_key)),
        workspace_metadata=dict(mirror.workspace_metadata or {}),
        dirty=_mirror_has_dirty_state(mirror),
        session_id=int(mirror.session_id) if mirror.session_id is not None else None,
        committed_checkpoint_id=mirror.committed_checkpoint_id,
        pending_checkpoint_id=mirror.pending_checkpoint_id,
        background_id=mirror.background_id,
        history_in_sql=mirror.history_in_sql,
    )


class WorkspaceStateStore(Protocol):
    def workspace_ref(
        self,
        *,
        mirror: WorkspaceMirror | None = None,
        workspace_id: int | None = None,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspaceStateRef: ...

    def get_workspace_mirror(
        self,
        workspace_id: int,
        *,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspaceMirror | None: ...

    def load_workspace_mirror(self, workspace_ref: WorkspaceStateRef) -> WorkspaceMirror | None: ...

    def set_workspace_mirror(self, mirror: WorkspaceMirror) -> WorkspaceStateRef: ...

    def delete_workspace_mirror(
        self,
        workspace_id: int,
        *,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> None: ...

    def workspace_lock(
        self,
        mirror: WorkspaceMirror | None = None,
        *,
        workspace_ref: WorkspaceStateRef | None = None,
        workspace_id: int | None = None,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspaceLock: ...

    def enqueue_workspace_checkpoint(
        self,
        workspace_ref: WorkspaceStateRef,
        *,
        due_at: float | None = None,
        force: bool = False,
    ) -> None: ...

    def pop_checkpoint(self, timeout_seconds: int) -> WorkspaceStateRef | None: ...

    def requeue_checkpoint(self, workspace_ref: WorkspaceStateRef) -> None: ...

    def clear_checkpoint_schedule(self, workspace_ref: WorkspaceStateRef) -> None: ...

    def get_checkpoint_due_at(self, workspace_ref: WorkspaceStateRef) -> float | None: ...

    def get_checkpoint_metrics(self) -> dict[str, int]: ...

    def get_dirty_workspace_count(self) -> int: ...

    def mark_workspace_dirty(self, workspace_ref: WorkspaceStateRef) -> None: ...

    def clear_workspace_dirty(self, workspace_ref: WorkspaceStateRef) -> None: ...

    def get_error_payload(self, workspace_ref: WorkspaceStateRef) -> dict[str, object] | None: ...

    def set_error_payload(self, workspace_ref: WorkspaceStateRef, payload: dict[str, object]) -> None: ...

    def clear_error_payload(self, workspace_ref: WorkspaceStateRef) -> None: ...

    def get_dead_letter_payload(self, workspace_ref: WorkspaceStateRef) -> dict[str, object] | None: ...

    def set_dead_letter_payload(self, workspace_ref: WorkspaceStateRef, payload: dict[str, object]) -> None: ...

    def clear_dead_letter_payload(self, workspace_ref: WorkspaceStateRef) -> None: ...

    def add_dead_letter(self, workspace_ref: WorkspaceStateRef) -> None: ...

    def remove_dead_letter(self, workspace_ref: WorkspaceStateRef) -> None: ...

    def get_dead_letter_count(self) -> int: ...

    def list_dead_letter_refs(self) -> list[WorkspaceStateRef]: ...

    def increment_retry_count(self, workspace_ref: WorkspaceStateRef) -> int: ...

    def clear_retry_count(self, workspace_ref: WorkspaceStateRef) -> None: ...


def _workspace_base_key(tenant_key: str, workspace_id: int, scope_key: str | None = None) -> str:
    from iruka_vfs.mirror.keys import workspace_base_key

    return workspace_base_key(tenant_key, workspace_id, scope_key)


def _workspace_index_key(tenant_key: str, workspace_id: int, scope_key: str | None = None) -> str:
    from iruka_vfs.mirror.keys import workspace_index_key

    return workspace_index_key(tenant_key, workspace_id, scope_key)


def _mirror_has_dirty_state(mirror: WorkspaceMirror) -> bool:
    from iruka_vfs import workspace_mirror as mirror_api

    return mirror_api.mirror_has_dirty_state(mirror)


def _serialize_nodes_payload(mirror: WorkspaceMirror, dirty_node_ids: set[int]) -> str:
    dirty_nodes = {
        int(node_id): mirror.nodes[int(node_id)]
        for node_id in dirty_node_ids
        if int(node_id) in mirror.nodes
    }
    return serialize_workspace_nodes(dirty_nodes)


def _queue_token(workspace_ref: WorkspaceStateRef) -> str:
    return f"{workspace_ref.tenant_key}|{workspace_ref.workspace_id}|{workspace_ref.scope_key}"


def _workspace_ref_from_token(token: str) -> WorkspaceStateRef | None:
    raw_value = str(token or "")
    if not raw_value:
        return None
    # Tenant identifiers can contain the separator. The id and scope cannot.
    parts = raw_value.rsplit("|", 2)
    if len(parts) != 3:
        return None
    try:
        return WorkspaceStateRef(tenant_key=parts[0], workspace_id=int(parts[1]), scope_key=parts[2])
    except ValueError:
        return None


def _debounced_due_at(pending: float | None) -> float:
    """When the checkpoint for a write should run.

    The first write of a burst schedules it one debounce interval ahead and the writes that
    follow leave it there, so a burst is saved once instead of once per write, and a steady
    stream of writes cannot push it back for ever.
    """
    from iruka_vfs import constants

    now = time.time()
    latest = now + max(float(constants.VFS_CHECKPOINT_DEBOUNCE_SECONDS), 0.0)
    if pending is not None and now < float(pending) <= latest:
        return float(pending)
    return latest


# Mirrors held by the caller that owns the workspace lock, by base key: [ref, mirror or None].
# While the lock is held nobody else can change the mirror in Redis, so every read inside
# that critical section can use the copy it already loaded instead of fetching and decoding
# the whole workspace again. None means "reload on next read" (after a failed change).
_PINNED_MIRRORS: ContextVar[dict[str, list] | None] = ContextVar("vfs_pinned_mirrors", default=None)


class _SnapshotExpired(Exception):
    """An incremental write must include the base snapshot after all."""


@contextmanager
def _mirror_transaction(client, workspace_ref, *, keep_keys: tuple[str, ...] = (), keep_fields=None):
    """Do not let a former lock owner publish after a pause in serialization.

    Renewing the lease before constructing the pipeline cannot protect the
    interval up to EXEC. WATCH the lease as well, checking the token on the
    pipeline's own connection. Also watch any node keys we plan to reuse:
    a clean snapshot can expire even while its owner holds the lock.
    """
    from iruka_vfs.mirror.mutation import WorkspaceLockLostError, held_workspace_lock

    def check_snapshot(connection):
        keys = keep_keys
        if keep_fields is not None:
            found = set(connection.hkeys(keep_keys[0]))
            expected = set(keep_fields)
            if found != expected:
                if not found and lock is not None:
                    raise _SnapshotExpired
                raise WorkspaceLockLostError("Redis mirror was replaced before publication")
            keys = keep_keys[1:]
        if keys and connection is not client:
            if connection.exists(*keys) != len(keys):
                raise _SnapshotExpired
        elif not all(_key_exists(connection, key) for key in keys):
            raise _SnapshotExpired

    lock = held_workspace_lock(workspace_ref)
    writer = client.pipeline(transaction=True) if hasattr(client, "pipeline") else client
    lease = lock is not None and hasattr(lock, "local")
    watch_fields = keep_fields is not None and hasattr(type(writer), "watch")
    if writer is client or not (lease or watch_fields):
        check_snapshot(client)
        yield writer
        if writer is not client:
            writer.execute()
        return

    from redis.exceptions import WatchError

    message = f"workspace {workspace_ref.workspace_id} lost its Redis lease before publication"
    try:
        if lease:
            writer.watch(lock.name, *keep_keys)
            owner = writer.get(lock.name)
            if isinstance(owner, str):
                owner = owner.encode()
            if owner is None or owner != lock.local.token:
                raise WorkspaceLockLostError(message)
        else:
            writer.watch(*keep_keys)
        check_snapshot(writer)
        writer.multi()
        yield writer
        writer.execute()
    except WatchError as exc:
        # A fallback write will verify the lease again. Never replay a
        # transaction on a connection failure alone (EXEC may have landed).
        if keep_keys and lock is not None:
            writer.reset()
            if not all(_key_exists(client, key) for key in keep_keys):
                raise _SnapshotExpired from exc
        raise WorkspaceLockLostError(message) from exc
    finally:
        writer.reset()


def _key_exists(client, key: str) -> bool:
    # GET of a large base snapshot transfers the whole tree to answer a yes/no question.
    return bool(client.exists(key) if hasattr(client, "exists") else client.get(key))


def _check_missing_mirror(client, base_key: str) -> None:
    """Keep a partial eviction from looking like an ordinary clean cache miss."""
    from iruka_vfs.errors import IncompleteWorkspaceSnapshot
    from iruka_vfs.mirror.keys import workspace_dirty_set_key, workspace_mirror_key

    key = workspace_dirty_set_key()
    if hasattr(client, "sismember"):
        dirty = client.sismember(key, base_key)
    else:
        dirty = hasattr(client, "smembers") and base_key in client.smembers(key)
    # A concurrent first publication may have appeared since the miss.
    if dirty and not _key_exists(client, workspace_mirror_key(base_key)):
        raise IncompleteWorkspaceSnapshot(
            "Redis lost the metadata of a dirty workspace. Restore the snapshot before retrying"
        )


class RedisWorkspaceStateStore:
    def __init__(self, *, redis_client_factory) -> None:
        from iruka_vfs.mirror.shards import ShardCache

        self._redis_client_factory = redis_client_factory
        self._shards = ShardCache()

    def pin_mirror(self, workspace_ref: WorkspaceStateRef, mirror: WorkspaceMirror):
        """Serve reads of this workspace from ``mirror`` until ``unpin_mirror``.

        Only for a caller that holds the workspace lock. Returns a token for ``unpin_mirror``,
        or None when the workspace is already pinned by an enclosing caller.
        """
        pins = _PINNED_MIRRORS.get()
        base_key = self._base_key(workspace_ref)
        if pins is not None and base_key in pins:
            return None
        return _PINNED_MIRRORS.set({**(pins or {}), base_key: [workspace_ref, mirror]})

    def unpin_mirror(self, token) -> None:
        if token is not None:
            _PINNED_MIRRORS.reset(token)

    def invalidate_pinned_mirror(self, workspace_ref: WorkspaceStateRef) -> None:
        """Forget the pinned copy (it may hold half of a change that failed); reload on next read."""
        pins = _PINNED_MIRRORS.get()
        entry = pins.get(self._base_key(workspace_ref)) if pins else None
        if entry is not None:
            entry[1] = None

    @staticmethod
    def _pinned_for(workspace_id: int, tenant_key: str, scope_key: str | None) -> WorkspaceMirror | None:
        pins = _PINNED_MIRRORS.get()
        if not pins:
            return None
        for ref, mirror in pins.values():
            if (
                mirror is not None
                and int(ref.workspace_id) == int(workspace_id)
                and str(ref.tenant_key) == str(tenant_key)
                and (scope_key is None or str(ref.scope_key) == str(scope_key))
            ):
                return mirror
        return None

    def _client(self):
        return self._redis_client_factory()

    def workspace_ref(
        self,
        *,
        mirror: WorkspaceMirror | None = None,
        workspace_id: int | None = None,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspaceStateRef:
        from iruka_vfs import workspace_mirror as mirror_api

        if mirror is not None:
            return WorkspaceStateRef(
                tenant_key=str(mirror.tenant_key),
                workspace_id=int(mirror.workspace_id),
                scope_key=str(mirror.scope_key),
            )
        if workspace_id is None:
            raise ValueError("workspace_id is required when mirror is not provided")
        return WorkspaceStateRef(
            tenant_key=mirror_api.effective_tenant_key(tenant_key),
            workspace_id=int(workspace_id),
            scope_key=mirror_api.effective_workspace_scope(scope_key),
        )

    def _base_key(self, workspace_ref: WorkspaceStateRef) -> str:
        return _workspace_base_key(workspace_ref.tenant_key, workspace_ref.workspace_id, workspace_ref.scope_key)

    def _lookup_base_key(self, tenant_key: str, workspace_id: int, scope_key: str | None) -> str:
        # The index is only a hint for callers without a database. Expiry
        # of that derived key must never hide a scoped writer's dirty tree.
        from iruka_vfs.mirror.keys import workspace_latest_index_key

        expected = _workspace_base_key(tenant_key, workspace_id, scope_key)
        if scope_key:
            return expected
        client = self._client()
        if client.get(_workspace_index_key(tenant_key, workspace_id, scope_key)) == expected:
            return expected
        return str(client.get(workspace_latest_index_key(tenant_key, workspace_id)) or expected)

    def get_workspace_mirror(
        self,
        workspace_id: int,
        *,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspaceMirror | None:
        from iruka_vfs import workspace_mirror as mirror_api

        # Nested path lookups during bootstrap have an active database but no
        # explicit scope argument. A miss there must stay a miss: the latest
        # index can point at another database with the same tenant and id.
        scope_key = scope_key or mirror_api.active_workspace_scope()
        resolved_tenant_key = mirror_api.effective_tenant_key(tenant_key)
        pinned = self._pinned_for(int(workspace_id), resolved_tenant_key, scope_key)
        if pinned is not None:
            return pinned
        return self._load_mirror_at(self._lookup_base_key(resolved_tenant_key, workspace_id, scope_key))

    def peek_workspace(
        self,
        workspace_id: int,
        *,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspacePeek | None:
        """Metadata and dirty state of a workspace, read from the small meta key only.

        Answering "which access mode?" or "anything to save?" with get_workspace_mirror
        fetches and decodes every file of the workspace.
        """
        from iruka_vfs import workspace_mirror as mirror_api
        from iruka_vfs.mirror.keys import workspace_mirror_key, workspace_mirror_shards_key

        scope_key = scope_key or mirror_api.active_workspace_scope()
        resolved_tenant_key = mirror_api.effective_tenant_key(tenant_key)
        resolved_scope_key = mirror_api.effective_workspace_scope(scope_key)
        pinned = self._pinned_for(int(workspace_id), resolved_tenant_key, scope_key)
        if pinned is not None:
            return _peek_from_mirror(pinned)
        client = self._client()
        base_key = self._lookup_base_key(resolved_tenant_key, workspace_id, scope_key)
        if base_key in (_PINNED_MIRRORS.get() or {}):
            from iruka_vfs.mirror.durability import durable_background

            if durable_background():
                # A read snapshot must pin the same data whose generation
                # ensure() checks, even if a backup is restored mid-read.
                snapshot = self._load_mirror_at(base_key)
                return _peek_from_mirror(snapshot) if snapshot is not None else None
        raw_value = client.get(workspace_mirror_key(str(base_key)))
        if not raw_value:
            _check_missing_mirror(client, base_key)
            return None
        payload = json.loads(raw_value)
        return WorkspacePeek(
            ref=WorkspaceStateRef(
                tenant_key=str(payload.get("tenant_key") or resolved_tenant_key),
                workspace_id=int(payload.get("workspace_id") or workspace_id),
                scope_key=str(payload.get("scope_key") or resolved_scope_key),
            ),
            workspace_metadata=self._shards.peek_metadata(client, workspace_mirror_shards_key(str(base_key)), payload),
            dirty=bool(
                payload.get("dirty_content_node_ids")
                or payload.get("dirty_structure_node_ids")
                or payload.get("deleted_node_ids")
                or payload.get("pending_checkpoint_id")
                or payload.get("background_id")
                or payload.get("dirty_session")
                or payload.get("dirty_workspace_metadata")
            ),
            session_id=int(payload["session_id"]) if payload.get("session_id") is not None else None,
            committed_checkpoint_id=payload.get("committed_checkpoint_id"),
            pending_checkpoint_id=payload.get("pending_checkpoint_id"),
            background_id=payload.get("background_id"),
            history_in_sql=history_in_sql(payload),
        )

    def load_workspace_mirror(self, workspace_ref: WorkspaceStateRef) -> WorkspaceMirror | None:
        return self._load_mirror_at(self._base_key(workspace_ref))

    def load_upgrade_candidate(self, workspace_ref: WorkspaceStateRef) -> WorkspaceMirror | None:
        """Read legacy history with its tree. Never pin this copy or use it for normal writes."""
        return self._read_mirror_at(self._base_key(workspace_ref), for_upgrade=True)

    def _load_mirror_at(self, base_key: str) -> WorkspaceMirror | None:
        pins = _PINNED_MIRRORS.get()
        entry = pins.get(base_key) if pins else None
        if entry is None:
            return self._read_mirror_at(base_key)
        if entry[1] is None:
            entry[1] = self._read_mirror_at(base_key)
        return entry[1]

    def _read_mirror_at(self, base_key: str, *, for_upgrade: bool = False) -> WorkspaceMirror | None:
        from iruka_vfs.errors import IncompleteWorkspaceSnapshot
        from iruka_vfs.file_history import deserialize_file_history
        from iruka_vfs.mirror.durability import durable_background, synchronous_writes
        from iruka_vfs.mirror.keys import (
            workspace_mirror_dirty_nodes_key,
            workspace_mirror_history_key,
            workspace_mirror_key,
            workspace_mirror_nodes_key,
            workspace_mirror_shards_key,
        )

        client = self._client()
        sync = synchronous_writes() and not for_upgrade
        keys = [
            workspace_mirror_key(base_key),
            workspace_mirror_nodes_key(base_key),
            workspace_mirror_dirty_nodes_key(base_key),
        ]
        if not sync:
            keys.append(workspace_mirror_history_key(base_key))
        # One round trip, and one consistent view of the keys a write replaces together.
        values = client.mget(keys) if hasattr(client, "mget") else [client.get(key) for key in keys]
        raw_value, raw_nodes_value, raw_dirty_nodes_value = values[:3]
        if not raw_value:
            _check_missing_mirror(client, base_key)
            return None
        payload = json.loads(raw_value)
        tables = None
        if "shards_v1" in payload:
            key = workspace_mirror_shards_key(base_key)
            tables = self._shards.read(client, key, payload)
            if tables is None:
                # A concurrent writer may even have changed the format.
                # Retry once with all keys in a single, consistent read.
                pipe = client.pipeline(transaction=True)
                pipe.mget(keys)
                pipe.hgetall(key)
                values, fields = pipe.execute()
                raw_value, raw_nodes_value, raw_dirty_nodes_value = values[:3]
                if not raw_value:
                    _check_missing_mirror(client, base_key)
                    return None
                payload = json.loads(raw_value)
                if "shards_v1" in payload:
                    tables = self._shards.read(client, key, payload, all_fields=fields)
        if tables is None and sync and not payload.get("node_snapshot_v1"):
            raise IncompleteWorkspaceSnapshot("unversioned Redis snapshot needs a committed SQL rebuild")
        checksums = {}
        if not sync and (durable_background() or "redis_parts_v1" in payload):
            checksums = verify_redis_parts(payload, raw_nodes_value, raw_dirty_nodes_value, values[3])
        mirror = deserialize_workspace_mirror(
            payload,
            raw_nodes_value=raw_nodes_value,
            raw_dirty_nodes_value=raw_dirty_nodes_value,
            tables=tables,
        )
        if not sync:
            mirror.file_history = deserialize_file_history(values[3], strict=for_upgrade)
        mirror.redis_checksums = checksums
        mirror.history_dirty = False
        return mirror

    def set_workspace_mirror(self, mirror: WorkspaceMirror) -> WorkspaceStateRef:
        return self._store_mirror(mirror, nodes_unchanged=False)

    def set_workspace_metadata(self, mirror: WorkspaceMirror) -> WorkspaceStateRef:
        """Store a mirror whose nodes are exactly what the last store wrote.

        For changes to the access mode, the working directory or the guidance state: only
        the small meta key is written, not every file. The caller holds the workspace lock
        and must not have touched ``mirror.nodes`` or the dirty node ids since loading it.
        """
        return self._store_mirror(mirror, nodes_unchanged=True)

    def _store_mirror(self, mirror: WorkspaceMirror, *, nodes_unchanged: bool) -> WorkspaceStateRef:
        try:
            return self._publish_mirror(mirror, nodes_unchanged=nodes_unchanged)
        except _SnapshotExpired:
            # The copy loaded under the lock still has all the nodes.
            mirror.nodes_snapshot_stale = True
            return self._publish_mirror(mirror, nodes_unchanged=False, force_full=True)

    def _publish_mirror(self, mirror: WorkspaceMirror, *, nodes_unchanged: bool, force_full=False) -> WorkspaceStateRef:
        from iruka_vfs import constants
        from iruka_vfs.change_events import encode_pending_changes, workspace_changes_channel
        from iruka_vfs.file_history import serialize_file_history
        from iruka_vfs.mirror.durability import durable_background, synchronous_writes
        from iruka_vfs.mirror.keys import workspace_mirror_dirty_nodes_key, workspace_mirror_key, workspace_mirror_nodes_key
        from iruka_vfs.mirror.keys import workspace_dirty_set_key, workspace_latest_index_key, workspace_mirror_history_key
        from iruka_vfs.mirror.keys import workspace_mirror_shards_key
        from iruka_vfs.mirror.shards import ShardMap, plan_write

        client = self._client()
        workspace_ref = self.workspace_ref(mirror=mirror)
        base_key = self._base_key(workspace_ref)
        shard_key = workspace_mirror_shards_key(base_key)
        plan = plan_write(
            client, shard_key, mirror, force_full=force_full,
            metadata_only=nodes_unchanged and not mirror.nodes_snapshot_stale,
        )
        dirty_node_ids = mirror.dirty_content_node_ids | mirror.dirty_structure_node_ids
        sync = synchronous_writes()
        background = durable_background()
        if sync and not mirror.committed_checkpoint_id:
            raise ValueError("cannot publish a synchronous snapshot without a committed checkpoint id")
        # Legacy mirrors keep a base and an optional content delta. A format
        # downgrade or SQL confirmation replaces that pair in its entirety.
        use_full_snapshot = (
            sync or isinstance(mirror.nodes, ShardMap) or mirror.nodes_snapshot_stale
            or (background and "nodes" not in mirror.redis_checksums)
            or (not nodes_unchanged and (
                not dirty_node_ids
                or bool(mirror.dirty_structure_node_ids)
                or any(int(node_id) <= 0 for node_id in dirty_node_ids)
            ))
        )
        # Everything below goes to Redis as one MULTI/EXEC, so a crash or a dropped
        # connection cannot leave the meta key and the node keys describing different states.
        dirty = _mirror_has_dirty_state(mirror)
        keep_keys = ()
        keep_fields = None
        if not force_full and isinstance(mirror.nodes, ShardMap):
            keep_keys = (shard_key,)
            keep_fields = mirror.nodes.snapshot.versions.values()
        if plan is not None:
            mirror.requires_node_delta = False
        elif use_full_snapshot:
            mirror.requires_node_delta = False
        else:
            keep_keys = (workspace_mirror_nodes_key(base_key),)
            if dirty_node_ids and not nodes_unchanged:
                mirror.requires_node_delta = True
            elif mirror.requires_node_delta:
                keep_keys += (workspace_mirror_dirty_nodes_key(base_key),)
        write_history = not sync and (mirror.history_dirty or (background and force_full))
        if background and not write_history and "history" in mirror.redis_checksums:
            keep_keys += (workspace_mirror_history_key(base_key),)
        with _mirror_transaction(client, workspace_ref, keep_keys=keep_keys, keep_fields=keep_fields) as writer:
            writer.set(_workspace_index_key(workspace_ref.tenant_key, workspace_ref.workspace_id, workspace_ref.scope_key), base_key)
            writer.set(workspace_latest_index_key(workspace_ref.tenant_key, workspace_ref.workspace_id), base_key)
            # Build the new manifest alongside the values that go into this
            # transaction. Metadata-only writes can retain all prior checksums.
            checksums = dict(mirror.redis_checksums) if background else {}
            if plan is not None:
                plan.queue(writer)
                if plan.replaced is None:
                    writer.delete(workspace_mirror_nodes_key(base_key))
                    writer.delete(workspace_mirror_dirty_nodes_key(base_key))
                checksums.pop("nodes", None)
                checksums.pop("delta", None)
            elif use_full_snapshot:
                raw_nodes = (
                    serialize_workspace_nodes(mirror.nodes, committed_checkpoint_id=mirror.committed_checkpoint_id)
                    if sync else serialize_workspace_nodes(mirror.nodes)
                )
                writer.set(workspace_mirror_nodes_key(base_key), raw_nodes)
                writer.delete(workspace_mirror_dirty_nodes_key(base_key))
                writer.delete(shard_key)
                if background:
                    checksums["nodes"] = redis_part_checksum(raw_nodes)
                    checksums.pop("delta", None)
            elif dirty_node_ids and not nodes_unchanged:
                raw_delta = _serialize_nodes_payload(mirror, dirty_node_ids)
                writer.set(workspace_mirror_dirty_nodes_key(base_key), raw_delta)
                if background:
                    checksums["delta"] = redis_part_checksum(raw_delta)
            if sync:
                # SQL alone owns history. Retire an older cache only after
                # the upgrade, including any imported versions, committed.
                writer.delete(workspace_mirror_history_key(base_key))
            elif write_history:
                raw_history = serialize_file_history(mirror)
                if raw_history:
                    writer.set(workspace_mirror_history_key(base_key), raw_history)
                    if background:
                        checksums["history"] = redis_part_checksum(raw_history)
                else:
                    writer.delete(workspace_mirror_history_key(base_key))
                    checksums.pop("history", None)
            meta_options = {"checksums": checksums} if background else {}
            if plan is not None:
                meta_options["shards"] = plan.snapshot.versions.values()
            if sync:
                meta_options["versioned"] = True
            raw_meta = serialize_workspace_mirror_meta(mirror, **meta_options)
            writer.set(workspace_mirror_key(base_key), raw_meta)
            # Recovery scans this set if a worker dies before queueing the save.
            # Its membership must be committed together with the new mirror.
            if dirty:
                writer.sadd(workspace_dirty_set_key(), base_key)
            else:
                from iruka_vfs.mirror import keys

                writer.srem(workspace_dirty_set_key(), base_key)
                # A crash just after a successful EXEC must not leave a
                # retry marker blocking all future writes to this workspace.
                writer.delete(keys.workspace_dead_letter_payload_key(base_key))
                writer.srem(keys.workspace_dead_letter_set_key(), base_key)
                writer.delete(keys.workspace_retry_count_key(base_key))
                writer.delete(keys.workspace_error_key(base_key))
            self._apply_mirror_ttl(
                writer,
                [
                    _workspace_index_key(workspace_ref.tenant_key, workspace_ref.workspace_id, workspace_ref.scope_key),
                    workspace_latest_index_key(workspace_ref.tenant_key, workspace_ref.workspace_id),
                    workspace_mirror_key(base_key),
                    workspace_mirror_nodes_key(base_key),
                    workspace_mirror_dirty_nodes_key(base_key),
                    workspace_mirror_history_key(base_key),
                    shard_key,
                ],
                dirty=dirty,
            )
            if constants.VFS_REDIS_PUBLISH_CHANGES and mirror.pending_events and hasattr(client, "publish"):
                channel = workspace_changes_channel()
                for message in encode_pending_changes(mirror):
                    writer.publish(channel, message)
        if plan is not None:
            self._shards.published(plan, mirror)
        elif isinstance(mirror.nodes, ShardMap):
            self._shards.forget(shard_key)
            # A later command in the same pinned session now starts from
            # the legacy format, whose hash was deleted in this transaction.
            mirror.nodes = dict(mirror.nodes)
            mirror.path_to_id = dict(mirror.path_to_id)
            mirror.children_by_parent = dict(mirror.children_by_parent)
        mirror.redis_checksums = checksums
        mirror.history_dirty = False
        mirror.history_in_sql = sync
        if use_full_snapshot or plan is not None:
            mirror.nodes_snapshot_stale = False
        pins = _PINNED_MIRRORS.get()
        pinned = pins.get(self._base_key(workspace_ref)) if pins else None
        if pinned is not None:
            pinned[1] = mirror  # what was just stored is what the lock holder reads next
        if dirty:
            self.enqueue_workspace_checkpoint(
                workspace_ref, due_at=_debounced_due_at(self.get_checkpoint_due_at(workspace_ref))
            )
        return workspace_ref

    @staticmethod
    def _apply_mirror_ttl(client, keys: list[str], *, dirty: bool) -> None:
        """Let a clean mirror expire; keep one with unsaved changes until it is checkpointed.

        A clean mirror can always be rebuilt from the repository, so letting it lapse only
        costs a reload. A dirty one holds the only copy of its changes, so it never expires.
        Every write renews the timer, so only idle workspaces lapse.
        """
        from iruka_vfs import constants

        ttl = int(constants.VFS_REDIS_MIRROR_TTL_SECONDS)
        if dirty or ttl <= 0:
            if hasattr(client, "persist"):
                for key in keys:
                    client.persist(key)
            return
        if hasattr(client, "expire"):
            for key in keys:
                client.expire(key, ttl)

    def delete_workspace_mirror(
        self,
        workspace_id: int,
        *,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> None:
        from iruka_vfs.mirror import keys

        ref = self.workspace_ref(workspace_id=workspace_id, tenant_key=tenant_key, scope_key=scope_key)
        self.invalidate_pinned_mirror(ref)
        client = self._client()
        base_key = self._base_key(ref)
        index = _workspace_index_key(ref.tenant_key, workspace_id, ref.scope_key)
        latest = keys.workspace_latest_index_key(ref.tenant_key, workspace_id)
        remove_latest = client.get(latest) == base_key
        with _mirror_transaction(client, ref) as writer:
            for key in (
                keys.workspace_mirror_key(base_key),
                keys.workspace_mirror_nodes_key(base_key),
                keys.workspace_mirror_dirty_nodes_key(base_key),
                keys.workspace_mirror_history_key(base_key),
                keys.workspace_mirror_shards_key(base_key),
                keys.workspace_error_key(base_key),
                keys.workspace_dead_letter_payload_key(base_key),
                keys.workspace_retry_count_key(base_key),
                keys.workspace_due_key(base_key),
                index,
            ):
                writer.delete(key)
            if remove_latest:
                writer.delete(latest)
            writer.srem(keys.workspace_dead_letter_set_key(), base_key)
            writer.srem(keys.workspace_enqueued_key(), base_key)
            writer.srem(keys.workspace_dirty_set_key(), base_key)
        self._shards.forget(keys.workspace_mirror_shards_key(base_key))

    def workspace_lock(
        self,
        mirror: WorkspaceMirror | None = None,
        *,
        workspace_ref: WorkspaceStateRef | None = None,
        workspace_id: int | None = None,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspaceLock:
        from iruka_vfs.mirror.keys import workspace_lock_key
        from iruka_vfs import workspace_mirror as mirror_api

        client = self._client()
        resolved_ref = workspace_ref or self.workspace_ref(
            mirror=mirror,
            workspace_id=workspace_id,
            tenant_key=tenant_key,
            scope_key=scope_key,
        )
        base_key = self._base_key(resolved_ref)
        from iruka_vfs import constants

        options = {
            "timeout": max(float(constants.VFS_REDIS_LOCK_TIMEOUT_SECONDS), 1.0),
            "blocking_timeout": max(float(constants.VFS_REDIS_LOCK_WAIT_SECONDS), 0.1),
        }
        try:
            # redis-py waits 0.1 s between attempts by default, which is longer than most
            # commands hold the lock.
            return client.lock(
                workspace_lock_key(base_key),
                sleep=max(float(constants.VFS_REDIS_LOCK_RETRY_SECONDS), 0.001),
                **options,
            )
        except TypeError:  # a stand-in client whose lock() has no retry interval
            return client.lock(workspace_lock_key(base_key), **options)

    def enqueue_workspace_checkpoint(
        self,
        workspace_ref: WorkspaceStateRef,
        *,
        due_at: float | None = None,
        force: bool = False,
    ) -> None:
        from iruka_vfs.mirror.keys import workspace_due_key, workspace_enqueued_key, workspace_queue_key

        client = self._client()
        base_key = self._base_key(workspace_ref)
        if not force and self.get_dead_letter_payload(workspace_ref):
            return
        scheduled_at = due_at if due_at is not None else time.time()
        client.set(workspace_due_key(base_key), str(scheduled_at))
        if int(client.sadd(workspace_enqueued_key(), base_key) or 0) == 1:
            client.rpush(workspace_queue_key(), _queue_token(workspace_ref))

    def pop_checkpoint(self, timeout_seconds: int) -> WorkspaceStateRef | None:
        from iruka_vfs.mirror.keys import workspace_queue_key

        item = self._client().blpop(workspace_queue_key(), timeout=max(int(timeout_seconds), 1))
        if not item:
            return None
        _, token = item
        return _workspace_ref_from_token(str(token))

    def requeue_checkpoint(self, workspace_ref: WorkspaceStateRef) -> None:
        from iruka_vfs.mirror.keys import workspace_queue_key

        self._client().rpush(workspace_queue_key(), _queue_token(workspace_ref))

    def requeue_overdue_checkpoints(self, *, overdue_seconds: float) -> int:
        """Put dirty workspaces whose checkpoint is long overdue back into the queue.

        A worker takes a workspace out of the queue before it saves it. If its process exits
        in between, nothing is left in the queue, and later writes do not add an entry either
        because the workspace still counts as enqueued: its changes would stay unsaved until
        someone called flush(). Returns how many were put back.
        """
        from iruka_vfs.mirror.keys import (
            workspace_dirty_set_key,
            workspace_due_key,
            workspace_enqueued_key,
            workspace_mirror_key,
            workspace_queue_key,
        )

        client = self._client()
        if not hasattr(client, "smembers"):
            return 0
        now = time.time()
        requeued = 0
        for raw_base_key in list(client.smembers(workspace_dirty_set_key()) or ()):
            base_key = raw_base_key.decode() if isinstance(raw_base_key, bytes) else str(raw_base_key)
            raw_due = client.get(workspace_due_key(base_key))
            if raw_due is None:
                # Dirty with no schedule (a process stopped between clearing and renewing it):
                # start the clock now, and requeue if nobody has dealt with it by next time.
                client.set(workspace_due_key(base_key), str(now))
                continue
            try:
                due_at = float(raw_due)
            except (TypeError, ValueError):
                due_at = 0.0
            if now - due_at < overdue_seconds:
                continue
            raw_meta = client.get(workspace_mirror_key(base_key))
            if not raw_meta:
                # The marker may be the last evidence of an unsaved write.
                # Only a clean publication or an explicit close can remove it.
                continue
            try:
                payload = json.loads(raw_meta)
                workspace_ref = WorkspaceStateRef(
                    tenant_key=str(payload["tenant_key"]),
                    workspace_id=int(payload["workspace_id"]),
                    scope_key=str(payload["scope_key"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if self.get_dead_letter_payload(workspace_ref):
                continue
            client.set(workspace_due_key(base_key), str(now))  # other workers see it as just scheduled
            client.sadd(workspace_enqueued_key(), base_key)
            client.rpush(workspace_queue_key(), _queue_token(workspace_ref))
            requeued += 1
        return requeued

    def clear_checkpoint_schedule(self, workspace_ref: WorkspaceStateRef) -> None:
        from iruka_vfs.mirror.keys import workspace_due_key, workspace_enqueued_key

        base_key = self._base_key(workspace_ref)
        client = self._client()
        client.srem(workspace_enqueued_key(), base_key)
        client.delete(workspace_due_key(base_key))

    def get_checkpoint_due_at(self, workspace_ref: WorkspaceStateRef) -> float | None:
        from iruka_vfs.mirror.keys import workspace_due_key

        base_key = self._base_key(workspace_ref)
        raw_value = self._client().get(workspace_due_key(base_key))
        if raw_value is None:
            return None
        try:
            return float(raw_value)
        except (TypeError, ValueError):
            return 0.0

    def get_checkpoint_metrics(self) -> dict[str, int]:
        from iruka_vfs.mirror.keys import (
            workspace_dead_letter_set_key,
            workspace_dirty_set_key,
            workspace_enqueued_key,
            workspace_queue_key,
        )

        client = self._client()
        queue_depth = 0
        enqueued = 0
        dirty = 0
        dead_letter = 0
        try:
            if hasattr(client, "llen"):
                queue_depth = int(client.llen(workspace_queue_key()) or 0)
            elif hasattr(client, "queues"):
                queue_depth = len(client.queues.get(workspace_queue_key(), []))
            if hasattr(client, "scard"):
                enqueued = int(client.scard(workspace_enqueued_key()) or 0)
                dirty = int(client.scard(workspace_dirty_set_key()) or 0)
                dead_letter = int(client.scard(workspace_dead_letter_set_key()) or 0)
            elif hasattr(client, "sets"):
                enqueued = len(client.sets.get(workspace_enqueued_key(), set()))
                dirty = len(client.sets.get(workspace_dirty_set_key(), set()))
                dead_letter = len(client.sets.get(workspace_dead_letter_set_key(), set()))
        except Exception:
            pass
        return {
            "checkpoint_queue_depth": int(queue_depth),
            "checkpoint_enqueued": int(enqueued),
            "checkpoint_dirty_workspaces": int(dirty),
            "checkpoint_dead_letter": int(dead_letter),
        }

    def get_dirty_workspace_count(self) -> int:
        from iruka_vfs.mirror.keys import workspace_dirty_set_key

        try:
            return int(self._client().scard(workspace_dirty_set_key()) or 0)
        except Exception:
            return 0

    def mark_workspace_dirty(self, workspace_ref: WorkspaceStateRef) -> None:
        from iruka_vfs.mirror.keys import workspace_dirty_set_key

        base_key = self._base_key(workspace_ref)
        self._client().sadd(workspace_dirty_set_key(), base_key)

    def clear_workspace_dirty(self, workspace_ref: WorkspaceStateRef) -> None:
        from iruka_vfs.mirror.keys import workspace_dirty_set_key

        base_key = self._base_key(workspace_ref)
        self._client().srem(workspace_dirty_set_key(), base_key)

    def get_error_payload(self, workspace_ref: WorkspaceStateRef) -> dict[str, object] | None:
        from iruka_vfs.mirror.keys import workspace_error_key

        base_key = self._base_key(workspace_ref)
        raw_value = self._client().get(workspace_error_key(base_key))
        if not raw_value:
            return None
        return dict(json.loads(raw_value))

    def set_error_payload(self, workspace_ref: WorkspaceStateRef, payload: dict[str, object]) -> None:
        from iruka_vfs.mirror.keys import workspace_error_key

        base_key = self._base_key(workspace_ref)
        self._client().set(workspace_error_key(base_key), json.dumps(payload, ensure_ascii=False))

    def clear_error_payload(self, workspace_ref: WorkspaceStateRef) -> None:
        from iruka_vfs.mirror.keys import workspace_error_key

        base_key = self._base_key(workspace_ref)
        self._client().delete(workspace_error_key(base_key))

    def get_dead_letter_payload(self, workspace_ref: WorkspaceStateRef) -> dict[str, object] | None:
        from iruka_vfs.mirror.keys import workspace_dead_letter_payload_key

        base_key = self._base_key(workspace_ref)
        raw_value = self._client().get(workspace_dead_letter_payload_key(base_key))
        if not raw_value:
            return None
        return dict(json.loads(raw_value))

    def set_dead_letter_payload(self, workspace_ref: WorkspaceStateRef, payload: dict[str, object]) -> None:
        from iruka_vfs.mirror.keys import workspace_dead_letter_payload_key

        base_key = self._base_key(workspace_ref)
        with _mirror_transaction(self._client(), workspace_ref) as writer:
            writer.set(workspace_dead_letter_payload_key(base_key), json.dumps(payload, ensure_ascii=False))

    def publish_dead_letter(self, workspace_ref: WorkspaceStateRef, payload: dict[str, object]) -> None:
        """Publish the failure and its retry-list membership in a single EXEC."""
        from iruka_vfs.mirror.keys import workspace_dead_letter_payload_key, workspace_dead_letter_set_key

        base_key = self._base_key(workspace_ref)
        with _mirror_transaction(self._client(), workspace_ref) as writer:
            writer.set(workspace_dead_letter_payload_key(base_key), json.dumps(payload, ensure_ascii=False))
            writer.sadd(workspace_dead_letter_set_key(), base_key)

    def clear_dead_letter_payload(self, workspace_ref: WorkspaceStateRef) -> None:
        from iruka_vfs.mirror.keys import workspace_dead_letter_payload_key

        base_key = self._base_key(workspace_ref)
        self._client().delete(workspace_dead_letter_payload_key(base_key))

    def add_dead_letter(self, workspace_ref: WorkspaceStateRef) -> None:
        from iruka_vfs.mirror.keys import workspace_dead_letter_set_key

        base_key = self._base_key(workspace_ref)
        self._client().sadd(workspace_dead_letter_set_key(), base_key)

    def remove_dead_letter(self, workspace_ref: WorkspaceStateRef) -> None:
        from iruka_vfs.mirror.keys import workspace_dead_letter_set_key

        base_key = self._base_key(workspace_ref)
        self._client().srem(workspace_dead_letter_set_key(), base_key)

    def get_dead_letter_count(self) -> int:
        from iruka_vfs.mirror.keys import workspace_dead_letter_set_key

        try:
            return int(self._client().scard(workspace_dead_letter_set_key()) or 0)
        except Exception:
            return 0

    def list_dead_letter_refs(self) -> list[WorkspaceStateRef]:
        from iruka_vfs.mirror.keys import workspace_dead_letter_payload_key, workspace_dead_letter_set_key

        client = self._client()
        set_key = workspace_dead_letter_set_key()
        if hasattr(client, "smembers"):
            base_keys = client.smembers(set_key)
        else:
            base_keys = getattr(client, "sets", {}).get(set_key, set())
        refs: list[WorkspaceStateRef] = []
        for base_key in sorted(str(item) for item in base_keys):
            raw_value = client.get(workspace_dead_letter_payload_key(base_key))
            if not raw_value:
                continue
            try:
                payload = dict(json.loads(raw_value))
                refs.append(
                    WorkspaceStateRef(
                        tenant_key=str(payload["tenant_key"]),
                        workspace_id=int(payload["workspace_id"]),
                        scope_key=str(payload["scope_key"]),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return refs

    def increment_retry_count(self, workspace_ref: WorkspaceStateRef) -> int:
        from iruka_vfs.mirror.keys import workspace_retry_count_key

        client = self._client()
        base_key = self._base_key(workspace_ref)
        retry_key = workspace_retry_count_key(base_key)
        return int(client.incr(retry_key) or 0) if hasattr(client, "incr") else int(client.get(retry_key) or 0) + 1

    def clear_retry_count(self, workspace_ref: WorkspaceStateRef) -> None:
        from iruka_vfs.mirror.keys import workspace_retry_count_key

        base_key = self._base_key(workspace_ref)
        self._client().delete(workspace_retry_count_key(base_key))

@dataclass
class _LocalCheckpointState:
    queue: deque[str]
    enqueued: set[str]
    dirty: set[str]
    due_at: dict[str, float]
    errors: dict[str, dict[str, object]]
    dead_letters: set[str]
    dead_letter_payloads: dict[str, dict[str, object]]
    retry_counts: dict[str, int]
    condition: threading.Condition


class _ThreadLockAdapter:
    def __init__(self, lock: threading.Lock | threading.RLock) -> None:
        self._lock = lock

    def acquire(self, blocking: bool = True) -> bool:
        return self._lock.acquire(blocking=blocking)

    def release(self) -> None:
        self._lock.release()


class LocalMemoryStateStore:
    def __init__(self, *, state) -> None:
        self._state = state

    def workspace_ref(
        self,
        *,
        mirror: WorkspaceMirror | None = None,
        workspace_id: int | None = None,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspaceStateRef:
        from iruka_vfs import workspace_mirror as mirror_api

        if mirror is not None:
            return WorkspaceStateRef(str(mirror.tenant_key), int(mirror.workspace_id), str(mirror.scope_key))
        if workspace_id is None:
            raise ValueError("workspace_id is required when mirror is not provided")
        return WorkspaceStateRef(
            tenant_key=mirror_api.effective_tenant_key(tenant_key),
            workspace_id=int(workspace_id),
            scope_key=mirror_api.effective_workspace_scope(scope_key),
        )

    def _base_key(self, workspace_ref: WorkspaceStateRef) -> str:
        return _workspace_base_key(workspace_ref.tenant_key, workspace_ref.workspace_id, workspace_ref.scope_key)

    def get_workspace_mirror(
        self,
        workspace_id: int,
        *,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspaceMirror | None:
        from iruka_vfs import workspace_mirror as mirror_api

        scope_key = scope_key or mirror_api.active_workspace_scope()
        resolved_tenant_key = mirror_api.effective_tenant_key(tenant_key)
        resolved_scope_key = mirror_api.effective_workspace_scope(scope_key)
        active = mirror_api.active_workspace_mirror(workspace_id)
        if active and active.tenant_key == resolved_tenant_key and active.scope_key == resolved_scope_key:
            return active
        base_key = self._state.local_workspace_indexes.get((resolved_tenant_key, int(workspace_id), resolved_scope_key))
        if not base_key and scope_key is None:
            base_key = self._state.local_workspace_indexes.get((resolved_tenant_key, int(workspace_id), None))
        if not base_key:
            return None
        return self._state.local_workspace_mirrors.get(base_key)

    def peek_workspace(
        self,
        workspace_id: int,
        *,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspacePeek | None:
        mirror = self.get_workspace_mirror(workspace_id, tenant_key=tenant_key, scope_key=scope_key)
        return _peek_from_mirror(mirror) if mirror is not None else None

    def load_workspace_mirror(self, workspace_ref: WorkspaceStateRef) -> WorkspaceMirror | None:
        return self._state.local_workspace_mirrors.get(self._base_key(workspace_ref))

    def set_workspace_mirror(self, mirror: WorkspaceMirror) -> WorkspaceStateRef:
        workspace_ref = self.workspace_ref(mirror=mirror)
        base_key = self._base_key(workspace_ref)
        self._state.local_workspace_mirrors[base_key] = mirror
        self._state.local_workspace_indexes[(workspace_ref.tenant_key, workspace_ref.workspace_id, workspace_ref.scope_key)] = base_key
        self._state.local_workspace_indexes[(workspace_ref.tenant_key, workspace_ref.workspace_id, None)] = base_key
        if _mirror_has_dirty_state(mirror):
            self.mark_workspace_dirty(workspace_ref)
            self.enqueue_workspace_checkpoint(
                workspace_ref, due_at=_debounced_due_at(self.get_checkpoint_due_at(workspace_ref))
            )
        else:
            self.clear_workspace_dirty(workspace_ref)
        return workspace_ref

    def delete_workspace_mirror(
        self,
        workspace_id: int,
        *,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> None:
        from iruka_vfs import workspace_mirror as mirror_api

        resolved_tenant_key = mirror_api.effective_tenant_key(tenant_key)
        resolved_scope_key = mirror_api.effective_workspace_scope(scope_key)
        index_key = (resolved_tenant_key, int(workspace_id), resolved_scope_key)
        base_key = self._state.local_workspace_indexes.pop(index_key, None)
        if not base_key:
            return
        self._state.local_workspace_mirrors.pop(base_key, None)
        workspace_ref = WorkspaceStateRef(resolved_tenant_key, int(workspace_id), resolved_scope_key)
        if self._state.local_workspace_indexes.get((resolved_tenant_key, int(workspace_id), None)) == base_key:
            self._state.local_workspace_indexes.pop((resolved_tenant_key, int(workspace_id), None), None)
        self.clear_error_payload(workspace_ref)
        self.clear_dead_letter_payload(workspace_ref)
        self.clear_retry_count(workspace_ref)
        self.clear_checkpoint_schedule(workspace_ref)
        self.clear_workspace_dirty(workspace_ref)

    def workspace_lock(
        self,
        mirror: WorkspaceMirror | None = None,
        *,
        workspace_ref: WorkspaceStateRef | None = None,
        workspace_id: int | None = None,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspaceLock:
        resolved_ref = workspace_ref or self.workspace_ref(
            mirror=mirror,
            workspace_id=workspace_id,
            tenant_key=tenant_key,
            scope_key=scope_key,
        )
        base_key = self._state.local_workspace_indexes.get(
            (resolved_ref.tenant_key, resolved_ref.workspace_id, resolved_ref.scope_key)
        ) or self._base_key(resolved_ref)
        with self._state.local_checkpoint_state.condition:
            lock = self._state.local_workspace_locks.setdefault(base_key, threading.Lock())
        return _ThreadLockAdapter(lock)

    def enqueue_workspace_checkpoint(
        self,
        workspace_ref: WorkspaceStateRef,
        *,
        due_at: float | None = None,
        force: bool = False,
    ) -> None:
        checkpoint = self._state.local_checkpoint_state
        base_key = _queue_token(workspace_ref)
        with checkpoint.condition:
            if not force and base_key in checkpoint.dead_letter_payloads:
                return
            checkpoint.due_at[base_key] = due_at if due_at is not None else time.time()
            if base_key not in checkpoint.enqueued:
                checkpoint.enqueued.add(base_key)
                checkpoint.queue.append(base_key)
                checkpoint.condition.notify_all()

    def pop_checkpoint(self, timeout_seconds: int) -> WorkspaceStateRef | None:
        checkpoint = self._state.local_checkpoint_state
        deadline = time.time() + max(int(timeout_seconds), 1)
        with checkpoint.condition:
            while True:
                if checkpoint.queue:
                    token = checkpoint.queue.popleft()
                    return _workspace_ref_from_token(token)
                remaining = deadline - time.time()
                if remaining <= 0:
                    return None
                checkpoint.condition.wait(timeout=remaining)

    def requeue_checkpoint(self, workspace_ref: WorkspaceStateRef) -> None:
        checkpoint = self._state.local_checkpoint_state
        with checkpoint.condition:
            checkpoint.queue.append(_queue_token(workspace_ref))
            checkpoint.condition.notify_all()

    def clear_checkpoint_schedule(self, workspace_ref: WorkspaceStateRef) -> None:
        checkpoint = self._state.local_checkpoint_state
        base_key = _queue_token(workspace_ref)
        with checkpoint.condition:
            checkpoint.enqueued.discard(base_key)
            checkpoint.due_at.pop(base_key, None)

    def get_checkpoint_due_at(self, workspace_ref: WorkspaceStateRef) -> float | None:
        return self._state.local_checkpoint_state.due_at.get(_queue_token(workspace_ref))

    def get_checkpoint_metrics(self) -> dict[str, int]:
        checkpoint = self._state.local_checkpoint_state
        with checkpoint.condition:
            return {
                "checkpoint_queue_depth": len(checkpoint.queue),
                "checkpoint_enqueued": len(checkpoint.enqueued),
                "checkpoint_dirty_workspaces": len(checkpoint.dirty),
                "checkpoint_dead_letter": len(checkpoint.dead_letters),
            }

    def get_dirty_workspace_count(self) -> int:
        return len(self._state.local_checkpoint_state.dirty)

    def mark_workspace_dirty(self, workspace_ref: WorkspaceStateRef) -> None:
        self._state.local_checkpoint_state.dirty.add(_queue_token(workspace_ref))

    def clear_workspace_dirty(self, workspace_ref: WorkspaceStateRef) -> None:
        self._state.local_checkpoint_state.dirty.discard(_queue_token(workspace_ref))

    def get_error_payload(self, workspace_ref: WorkspaceStateRef) -> dict[str, object] | None:
        return self._state.local_checkpoint_state.errors.get(_queue_token(workspace_ref))

    def set_error_payload(self, workspace_ref: WorkspaceStateRef, payload: dict[str, object]) -> None:
        self._state.local_checkpoint_state.errors[_queue_token(workspace_ref)] = dict(payload)

    def clear_error_payload(self, workspace_ref: WorkspaceStateRef) -> None:
        self._state.local_checkpoint_state.errors.pop(_queue_token(workspace_ref), None)

    def get_dead_letter_payload(self, workspace_ref: WorkspaceStateRef) -> dict[str, object] | None:
        return self._state.local_checkpoint_state.dead_letter_payloads.get(_queue_token(workspace_ref))

    def set_dead_letter_payload(self, workspace_ref: WorkspaceStateRef, payload: dict[str, object]) -> None:
        self._state.local_checkpoint_state.dead_letter_payloads[_queue_token(workspace_ref)] = dict(payload)

    def clear_dead_letter_payload(self, workspace_ref: WorkspaceStateRef) -> None:
        checkpoint = self._state.local_checkpoint_state
        base_key = _queue_token(workspace_ref)
        checkpoint.dead_letter_payloads.pop(base_key, None)
        checkpoint.dead_letters.discard(base_key)

    def add_dead_letter(self, workspace_ref: WorkspaceStateRef) -> None:
        self._state.local_checkpoint_state.dead_letters.add(_queue_token(workspace_ref))

    def remove_dead_letter(self, workspace_ref: WorkspaceStateRef) -> None:
        self._state.local_checkpoint_state.dead_letters.discard(_queue_token(workspace_ref))

    def get_dead_letter_count(self) -> int:
        return len(self._state.local_checkpoint_state.dead_letters)

    def list_dead_letter_refs(self) -> list[WorkspaceStateRef]:
        tokens = sorted(self._state.local_checkpoint_state.dead_letters)
        return [ref for ref in (_workspace_ref_from_token(token) for token in tokens) if ref is not None]

    def increment_retry_count(self, workspace_ref: WorkspaceStateRef) -> int:
        checkpoint = self._state.local_checkpoint_state
        base_key = _queue_token(workspace_ref)
        next_value = int(checkpoint.retry_counts.get(base_key) or 0) + 1
        checkpoint.retry_counts[base_key] = next_value
        return next_value

    def clear_retry_count(self, workspace_ref: WorkspaceStateRef) -> None:
        self._state.local_checkpoint_state.retry_counts.pop(_queue_token(workspace_ref), None)
