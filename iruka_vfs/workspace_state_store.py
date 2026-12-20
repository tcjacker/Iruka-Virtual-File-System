from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from contextvars import ContextVar
from typing import Any, Protocol

from iruka_vfs.models import WorkspaceMirror
from iruka_vfs.workspace_state_serialization import (
    deserialize_workspace_mirror,
    serialize_workspace_mirror_meta,
    serialize_workspace_nodes,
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
    bootstrap_owner: str = ""


def _peek_from_mirror(mirror: WorkspaceMirror) -> WorkspacePeek:
    return WorkspacePeek(
        ref=WorkspaceStateRef(str(mirror.tenant_key), int(mirror.workspace_id), str(mirror.scope_key)),
        workspace_metadata=dict(mirror.workspace_metadata or {}),
        dirty=_mirror_has_dirty_state(mirror),
        session_id=int(mirror.session_id) if mirror.session_id is not None else None,
        bootstrap_owner=str(getattr(mirror, "bootstrap_owner", "") or ""),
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
    parts = raw_value.split("|", 2)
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


class RedisWorkspaceStateStore:
    def __init__(self, *, redis_client_factory) -> None:
        self._redis_client_factory = redis_client_factory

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

    def touch_process(self, process_id: str, ttl_seconds: float) -> None:
        """Record that the process is alive for the next ``ttl_seconds``."""
        from iruka_vfs.mirror.keys import process_alive_key

        key = process_alive_key(process_id)
        try:
            self._client().set(key, "1", ex=max(int(ttl_seconds), 1))
        except TypeError:  # a stand-in client whose set() takes no expiry
            self._client().set(key, "1")

    def process_alive(self, process_id: str) -> bool:
        from iruka_vfs.mirror.keys import process_alive_key

        return bool(self._client().get(process_alive_key(process_id)))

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

    def get_workspace_mirror(
        self,
        workspace_id: int,
        *,
        tenant_key: str | None = None,
        scope_key: str | None = None,
    ) -> WorkspaceMirror | None:
        from iruka_vfs import workspace_mirror as mirror_api

        resolved_tenant_key = mirror_api.effective_tenant_key(tenant_key)
        resolved_scope_key = mirror_api.effective_workspace_scope(scope_key)
        pinned = self._pinned_for(int(workspace_id), resolved_tenant_key, scope_key)
        if pinned is not None:
            return pinned
        client = self._client()
        base_key = client.get(_workspace_index_key(resolved_tenant_key, workspace_id, resolved_scope_key))
        if not base_key and scope_key is None:
            from iruka_vfs.mirror.keys import workspace_latest_index_key

            base_key = client.get(workspace_latest_index_key(resolved_tenant_key, workspace_id))
        if not base_key:
            return None
        # Load from the key the index points at. When the lookup fell back to the
        # latest-index (no scope given), that key belongs to the scope the mirror was
        # stored under, which is not necessarily the default scope resolved above.
        return self._load_mirror_at(str(base_key))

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
        from iruka_vfs.mirror.keys import workspace_mirror_key

        resolved_tenant_key = mirror_api.effective_tenant_key(tenant_key)
        resolved_scope_key = mirror_api.effective_workspace_scope(scope_key)
        pinned = self._pinned_for(int(workspace_id), resolved_tenant_key, scope_key)
        if pinned is not None:
            return _peek_from_mirror(pinned)
        client = self._client()
        base_key = client.get(_workspace_index_key(resolved_tenant_key, workspace_id, resolved_scope_key))
        if not base_key and scope_key is None:
            from iruka_vfs.mirror.keys import workspace_latest_index_key

            base_key = client.get(workspace_latest_index_key(resolved_tenant_key, workspace_id))
        if not base_key:
            return None
        raw_value = client.get(workspace_mirror_key(str(base_key)))
        if not raw_value:
            return None
        payload = json.loads(raw_value)
        return WorkspacePeek(
            ref=WorkspaceStateRef(
                tenant_key=str(payload.get("tenant_key") or resolved_tenant_key),
                workspace_id=int(payload.get("workspace_id") or workspace_id),
                scope_key=str(payload.get("scope_key") or resolved_scope_key),
            ),
            workspace_metadata=dict(payload.get("workspace_metadata") or {}),
            dirty=bool(
                payload.get("dirty_content_node_ids")
                or payload.get("dirty_structure_node_ids")
                or payload.get("dirty_session")
                or payload.get("dirty_workspace_metadata")
            ),
            session_id=int(payload["session_id"]) if payload.get("session_id") is not None else None,
            bootstrap_owner=str(payload.get("bootstrap_owner") or ""),
        )

    def load_workspace_mirror(self, workspace_ref: WorkspaceStateRef) -> WorkspaceMirror | None:
        return self._load_mirror_at(self._base_key(workspace_ref))

    def _load_mirror_at(self, base_key: str) -> WorkspaceMirror | None:
        pins = _PINNED_MIRRORS.get()
        entry = pins.get(base_key) if pins else None
        if entry is None:
            return self._read_mirror_at(base_key)
        if entry[1] is None:
            entry[1] = self._read_mirror_at(base_key)
        return entry[1]

    def _read_mirror_at(self, base_key: str) -> WorkspaceMirror | None:
        from iruka_vfs.file_history import deserialize_file_history
        from iruka_vfs.mirror.keys import (
            workspace_mirror_dirty_nodes_key,
            workspace_mirror_history_key,
            workspace_mirror_key,
            workspace_mirror_nodes_key,
        )

        client = self._client()
        keys = [
            workspace_mirror_key(base_key),
            workspace_mirror_nodes_key(base_key),
            workspace_mirror_dirty_nodes_key(base_key),
            workspace_mirror_history_key(base_key),
        ]
        # One round trip, and one consistent view of the keys a write replaces together.
        values = client.mget(keys) if hasattr(client, "mget") else [client.get(key) for key in keys]
        raw_value, raw_nodes_value, raw_dirty_nodes_value, raw_history_value = values
        if not raw_value:
            return None
        mirror = deserialize_workspace_mirror(
            raw_value,
            raw_nodes_value=raw_nodes_value,
            raw_dirty_nodes_value=raw_dirty_nodes_value,
        )
        mirror.file_history = deserialize_file_history(raw_history_value)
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
        from iruka_vfs import constants
        from iruka_vfs.change_events import encode_pending_changes, workspace_changes_channel
        from iruka_vfs.file_history import serialize_file_history
        from iruka_vfs.mirror.keys import workspace_mirror_dirty_nodes_key, workspace_mirror_key, workspace_mirror_nodes_key
        from iruka_vfs.mirror.keys import workspace_latest_index_key, workspace_mirror_history_key

        client = self._client()
        workspace_ref = self.workspace_ref(mirror=mirror)
        base_key = self._base_key(workspace_ref)
        dirty_node_ids = mirror.dirty_content_node_ids | mirror.dirty_structure_node_ids
        use_full_snapshot = bool(getattr(mirror, "nodes_snapshot_stale", False)) or (not nodes_unchanged) and (
            not dirty_node_ids
            or bool(mirror.dirty_structure_node_ids)
            or any(int(node_id) <= 0 for node_id in dirty_node_ids)
            or not client.get(workspace_mirror_nodes_key(base_key))
        )
        # Everything below goes to Redis as one MULTI/EXEC, so a crash or a dropped
        # connection cannot leave the meta key and the node keys describing different states.
        writer = client.pipeline(transaction=True) if hasattr(client, "pipeline") else client
        writer.set(_workspace_index_key(workspace_ref.tenant_key, workspace_ref.workspace_id, workspace_ref.scope_key), base_key)
        writer.set(workspace_latest_index_key(workspace_ref.tenant_key, workspace_ref.workspace_id), base_key)
        writer.set(workspace_mirror_key(base_key), serialize_workspace_mirror_meta(mirror))
        if use_full_snapshot:
            writer.set(workspace_mirror_nodes_key(base_key), serialize_workspace_nodes(mirror.nodes))
            writer.delete(workspace_mirror_dirty_nodes_key(base_key))
        elif dirty_node_ids and not nodes_unchanged:
            writer.set(
                workspace_mirror_dirty_nodes_key(base_key),
                _serialize_nodes_payload(mirror, dirty_node_ids),
            )
        if mirror.history_dirty:
            raw_history = serialize_file_history(mirror)
            if raw_history:
                writer.set(workspace_mirror_history_key(base_key), raw_history)
            else:
                writer.delete(workspace_mirror_history_key(base_key))
        dirty = _mirror_has_dirty_state(mirror)
        self._apply_mirror_ttl(
            writer,
            [
                _workspace_index_key(workspace_ref.tenant_key, workspace_ref.workspace_id, workspace_ref.scope_key),
                workspace_latest_index_key(workspace_ref.tenant_key, workspace_ref.workspace_id),
                workspace_mirror_key(base_key),
                workspace_mirror_nodes_key(base_key),
                workspace_mirror_dirty_nodes_key(base_key),
                workspace_mirror_history_key(base_key),
            ],
            dirty=dirty,
        )
        if constants.VFS_REDIS_PUBLISH_CHANGES and mirror.pending_events and hasattr(client, "publish"):
            channel = workspace_changes_channel()
            for message in encode_pending_changes(mirror):
                writer.publish(channel, message)
        if writer is not client:
            writer.execute()
        mirror.history_dirty = False
        if use_full_snapshot:
            mirror.nodes_snapshot_stale = False
        pins = _PINNED_MIRRORS.get()
        pinned = pins.get(self._base_key(workspace_ref)) if pins else None
        if pinned is not None:
            pinned[1] = mirror  # what was just stored is what the lock holder reads next
        if dirty:
            self.mark_workspace_dirty(workspace_ref)
            self.enqueue_workspace_checkpoint(
                workspace_ref, due_at=_debounced_due_at(self.get_checkpoint_due_at(workspace_ref))
            )
        else:
            self.clear_workspace_dirty(workspace_ref)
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
        from iruka_vfs.mirror.keys import (
            workspace_latest_index_key,
            workspace_mirror_dirty_nodes_key,
            workspace_mirror_key,
            workspace_mirror_nodes_key,
        )

        from iruka_vfs import workspace_mirror as mirror_api
        resolved_tenant_key = mirror_api.effective_tenant_key(tenant_key)
        resolved_scope_key = mirror_api.effective_workspace_scope(scope_key)
        client = self._client()
        workspace_ref = WorkspaceStateRef(
            tenant_key=resolved_tenant_key,
            workspace_id=int(workspace_id),
            scope_key=resolved_scope_key,
        )
        self.invalidate_pinned_mirror(workspace_ref)
        base_key = client.get(_workspace_index_key(resolved_tenant_key, workspace_id, resolved_scope_key))
        if not base_key:
            return
        base_key = str(base_key)
        writer = client.pipeline(transaction=True) if hasattr(client, "pipeline") else client
        writer.delete(workspace_mirror_key(base_key))
        writer.delete(workspace_mirror_nodes_key(base_key))
        writer.delete(workspace_mirror_dirty_nodes_key(base_key))
        writer.delete(f"{base_key}:mirror-history")
        if writer is not client:
            writer.execute()
        self.clear_error_payload(workspace_ref)
        self.clear_dead_letter_payload(workspace_ref)
        self.remove_dead_letter(workspace_ref)
        self.clear_retry_count(workspace_ref)
        self.clear_checkpoint_schedule(workspace_ref)
        client.delete(_workspace_index_key(resolved_tenant_key, workspace_id, resolved_scope_key))
        latest_key = workspace_latest_index_key(resolved_tenant_key, workspace_id)
        if str(client.get(latest_key) or "") == base_key:
            client.delete(latest_key)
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
        from iruka_vfs.mirror.keys import workspace_lock_key
        from iruka_vfs import workspace_mirror as mirror_api

        client = self._client()
        resolved_ref = workspace_ref or self.workspace_ref(
            mirror=mirror,
            workspace_id=workspace_id,
            tenant_key=tenant_key,
            scope_key=scope_key,
        )
        base_key = str(client.get(_workspace_index_key(resolved_ref.tenant_key, resolved_ref.workspace_id, resolved_ref.scope_key)) or "")
        if not base_key:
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
                client.srem(workspace_dirty_set_key(), base_key)  # the mirror is gone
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
        self._client().set(workspace_dead_letter_payload_key(base_key), json.dumps(payload, ensure_ascii=False))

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

    def touch_process(self, process_id: str, ttl_seconds: float) -> None:
        return None

    def process_alive(self, process_id: str) -> bool:
        return True  # this store is never shared with another process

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

        active = mirror_api.active_workspace_mirror(workspace_id)
        if active:
            return active
        resolved_tenant_key = mirror_api.effective_tenant_key(tenant_key)
        resolved_scope_key = mirror_api.effective_workspace_scope(scope_key)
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
        self._state.local_workspace_locks.pop(base_key, None)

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
