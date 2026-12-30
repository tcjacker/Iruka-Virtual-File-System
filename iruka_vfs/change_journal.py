"""Ordered, bounded change replay for persistent workspaces.

A file transaction writes the journal before commit. Redis and callbacks are
live notifications. The retained window and consumer progress live in SQL.
"""
from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from iruka_vfs import constants
from iruka_vfs.errors import ChangeHistoryExpired, WorkspaceRowsMissing
from iruka_vfs.models import WorkspaceMirror
from iruka_vfs.sqlalchemy_models import VFSChangeCursor, VFSChangeEvent


# The public API rejects blank consumer names. Reserve one row per trimmed
# workspace so missing data is distinguishable from intentional eviction.
_TRIMMED_THROUGH = ""


def _scope(workspace_id: int, tenant: str):
    return VFSChangeEvent.workspace_id == workspace_id, VFSChangeEvent.tenant_id == tenant


def append_changes(own: Session, mirror: WorkspaceMirror, session) -> None:
    """Stage events in the caller's transaction under its SQL session lock."""
    if not mirror.pending_events:
        return
    workspace_id, tenant = mirror.workspace_id, mirror.tenant_key
    if (session.workspace_id, session.tenant_id) != (workspace_id, tenant):
        raise ValueError("change journal and locked workspace differ")
    # The workspace lock in SQL serializes sequence allocation even if Redis
    # restarts during COMMIT. The index survives a replacement shell session.
    keep = constants.VFS_CHANGE_JOURNAL_MAX_EVENTS
    if keep < 0:
        raise ValueError("VFS_CHANGE_JOURNAL_MAX_EVENTS must be non-negative")
    scope = _scope(workspace_id, tenant)
    last = own.scalar(
        select(VFSChangeEvent.sequence)
        .where(*scope)
        .order_by(VFSChangeEvent.sequence.desc())
        .limit(1)
    ) or 0
    cutoff = last + len(mirror.pending_events) - keep if keep else 0
    rows = []
    for sequence, event in enumerate(mirror.pending_events, start=last + 1):
        payload = dict(event)
        if (payload.pop("workspace_id"), payload.pop("tenant_id")) != (workspace_id, tenant):
            raise ValueError("change event belongs to another workspace")
        event_id = payload.pop("event_id", None) or uuid4().hex
        payload.pop("sequence", None)
        event.update(sequence=sequence, event_id=event_id)
        if sequence <= cutoff:
            # A single recursive operation can exceed the entire window.
            # Its live events still need identities and their true positions.
            continue
        rows.append({
            "workspace_id": workspace_id, "tenant_id": tenant, "sequence": sequence,
            "event_id": event_id, "payload": payload,
        })
        # Recursive operations can emit a change for every node. Bound the
        # extra insert buffer while keeping the whole command in one commit.
        if len(rows) == 1000:
            own.execute(insert(VFSChangeEvent), rows)
            rows.clear()
    if rows:
        own.execute(insert(VFSChangeEvent), rows)
    if cutoff > 0:
        marker = own.get(VFSChangeCursor, (workspace_id, tenant, _TRIMMED_THROUGH))
        if marker is None or marker.sequence < cutoff:
            if last:
                own.execute(delete(VFSChangeEvent).where(*scope, VFSChangeEvent.sequence <= cutoff))
            if marker is None:
                marker = VFSChangeCursor(workspace_id=workspace_id, tenant_id=tenant, consumer=_TRIMMED_THROUGH)
                own.add(marker)
            marker.sequence = cutoff


def _check_limit(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("limit must be an integer between 1 and 1000")


def _check_consumer(consumer: str) -> None:
    if not isinstance(consumer, str) or not consumer.strip() or len(consumer) > 128 or "\x00" in consumer:
        raise ValueError("consumer must be a non-blank name of at most 128 characters")


def _position(workspace_id, tenant, consumer):
    return func.coalesce(select(VFSChangeCursor.sequence).where(
        VFSChangeCursor.workspace_id == workspace_id, VFSChangeCursor.tenant_id == tenant,
        VFSChangeCursor.consumer == consumer,
    ).scalar_subquery(), 0)


def _expiration(own, workspace_id, tenant, after, consumer):
    """Read both bounds, the retention marker and the tail identity in one snapshot."""
    scope = _scope(workspace_id, tenant)
    first = select(VFSChangeEvent.sequence).where(*scope).order_by(VFSChangeEvent.sequence).limit(1)
    bounds = own.execute(
        select(
            VFSChangeEvent.sequence, VFSChangeEvent.event_id, first.correlate(None).scalar_subquery(),
            _position(workspace_id, tenant, _TRIMMED_THROUGH),
        ).where(*scope).order_by(VFSChangeEvent.sequence.desc()).limit(1)
    ).one_or_none()
    if bounds is None:
        return None
    last, event_id, earliest, trimmed = bounds
    if after >= trimmed:
        return None
    if earliest != trimmed + 1:
        raise RuntimeError(f"change journal is missing sequence {trimmed + 1} for workspace {workspace_id}")
    return ChangeHistoryExpired(
        workspace_id=workspace_id, tenant_id=tenant, consumer=consumer, after=after,
        earliest_sequence=earliest, latest_sequence=last, latest_event_id=event_id,
    )


def _page(
    own: Session, workspace_id: int, tenant_key: str, after: int, limit: int, *, consumer: str | None = None,
) -> list[dict[str, Any]]:
    # A simultaneous cursor recovery and trim must not combine an old cursor
    # with a newer page. Each page is one read with no lock across callbacks.
    position = _position(workspace_id, tenant_key, consumer) if consumer is not None else after
    columns = (VFSChangeEvent, position) if consumer is not None else (VFSChangeEvent,)
    rows = own.execute(
        select(*columns)
        .where(*_scope(workspace_id, tenant_key), VFSChangeEvent.sequence > position)
        .order_by(VFSChangeEvent.sequence)
        .limit(limit)
    ).all()
    if not rows:
        return []
    if consumer is not None:
        after = rows[0][1]
    # A trim only ever removes a prefix. Treat a hole *within* this page as
    # corruption even when the reader is also behind the retention window.
    first = rows[0][0].sequence
    events = []
    for expected, record in enumerate(rows, start=first):
        row = record[0]
        if row.sequence != expected:
            raise RuntimeError(f"change journal is missing sequence {expected} for workspace {workspace_id}")
        events.append({
            **row.payload, "workspace_id": row.workspace_id, "tenant_id": row.tenant_id,
            "sequence": row.sequence, "event_id": row.event_id,
        })
    if first != after + 1:
        expired = _expiration(own, workspace_id, tenant_key, after, consumer)
        if expired is not None:
            raise expired
        raise RuntimeError(f"change journal is missing sequence {after + 1} for workspace {workspace_id}")
    return events


def read_changes(
    db: Session, workspace_id: int, tenant_key: str, *, after: int = 0, limit: int = 100
) -> list[dict[str, Any]]:
    """Read a bounded page after an exclusive sequence without advancing a consumer."""
    from iruka_vfs.service_ops.bootstrap import _setup_session

    _check_limit(limit)
    if type(after) is not int or not 0 <= after <= 2**63 - 1:
        raise ValueError("after must be a non-negative 64-bit sequence")
    with _setup_session(db) as own:
        return _page(own, workspace_id, tenant_key, after, limit)


def _acknowledge(db: Session, consumer: str, event: dict[str, Any]) -> bool:
    """Advance by one or stop if another delivery already acknowledged this event."""
    from iruka_vfs.mirror.durability import lock_committed_session
    from iruka_vfs.service_ops.bootstrap import _setup_session

    workspace_id, tenant, sequence = event["workspace_id"], event["tenant_id"], event["sequence"]
    with _setup_session(db) as own:
        # Serialize the first insert too, without keeping a lock across user code.
        if lock_committed_session(own, workspace_id, tenant) is None:
            raise WorkspaceRowsMissing(f"workspace {workspace_id} has no committed shell session")
        # A callback can outlive deletion and recreation of the same workspace id.
        current_id = own.scalar(select(VFSChangeEvent.event_id).where(
            VFSChangeEvent.workspace_id == workspace_id, VFSChangeEvent.tenant_id == tenant,
            VFSChangeEvent.sequence == sequence,
        ))
        cursor = own.get(VFSChangeCursor, (workspace_id, tenant, consumer))
        if current_id is None:
            # The callback may have been running while a newer write trimmed
            # this event. Never acknowledge an event whose identity is gone.
            after = cursor.sequence if cursor is not None else 0
            if after >= sequence:
                return False
            expired = _expiration(own, workspace_id, tenant, after, consumer)
            if expired is not None:
                raise expired
        if current_id != event["event_id"]:
            raise RuntimeError("change journal was replaced during delivery")
        if cursor is None:
            cursor = VFSChangeCursor(workspace_id=workspace_id, tenant_id=tenant, consumer=consumer, sequence=0)
            own.add(cursor)
        if cursor.sequence >= sequence:
            return False
        if cursor.sequence != sequence - 1:
            raise RuntimeError("change cursor moved backwards during delivery")
        cursor.sequence = sequence
        own.commit()
        return True


def deliver_changes(
    db: Session, workspace_id: int, tenant_key: str, *,
    consumer: str, callback: Callable[[dict[str, Any]], Any], limit: int = 100,
) -> int:
    """Call a synchronous consumer in order. Commit each success before the next callback.

    Callbacks can run more than once after a crash or with competing callers.
    Use event_id as an idempotency key. No SQL transaction spans a callback.
    """
    from iruka_vfs.service_ops.bootstrap import _setup_session

    _check_limit(limit)
    _check_consumer(consumer)
    if not callable(callback):
        raise TypeError("callback must be callable")
    with _setup_session(db) as own:
        events = _page(own, workspace_id, tenant_key, 0, limit, consumer=consumer)

    handled = 0
    for event in events:
        result = callback(dict(event))
        if inspect.isawaitable(result) or inspect.isasyncgen(result) or inspect.isgenerator(result):
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError("callback must finish synchronously before its event can be acknowledged")
        handled += 1
        if not _acknowledge(db, consumer, event):
            break
    return handled


def recover_change_cursor(
    db: Session, workspace_id: int, tenant_key: str, *, expired: ChangeHistoryExpired, resume_from: str,
) -> int:
    """Advance an expired consumer only if its position and observed journal still match."""
    from iruka_vfs.mirror.durability import lock_committed_session
    from iruka_vfs.service_ops.bootstrap import _setup_session

    if not isinstance(expired, ChangeHistoryExpired) or expired.consumer is None:
        raise ValueError("expected a ChangeHistoryExpired from a named consumer")
    if (expired.workspace_id, expired.tenant_id) != (workspace_id, tenant_key):
        raise ValueError("this change cursor belongs to a different workspace")
    consumer = expired.consumer
    _check_consumer(consumer)
    if not 0 <= expired.after < expired.earliest_sequence - 1 < expired.latest_sequence:
        raise ValueError("invalid change history bounds")
    if resume_from not in ("earliest", "latest"):
        raise ValueError("resume_from must be 'earliest' or 'latest'")
    target = expired.earliest_sequence - 1 if resume_from == "earliest" else expired.latest_sequence
    with _setup_session(db) as own:
        if lock_committed_session(own, workspace_id, tenant_key) is None:
            raise WorkspaceRowsMissing(f"workspace {workspace_id} has no committed shell session")
        cursor = own.get(VFSChangeCursor, (workspace_id, tenant_key, consumer))
        after = cursor.sequence if cursor is not None else 0
        if after != expired.after:
            raise RuntimeError("consumer progress changed during recovery, retry delivery")
        current = _expiration(own, workspace_id, tenant_key, after, consumer)
        if (
            current is None or expired.earliest_sequence > current.earliest_sequence
            or expired.latest_sequence > current.latest_sequence
        ):
            raise RuntimeError("change journal was replaced during recovery")
        if target < current.earliest_sequence - 1 or expired.latest_sequence < current.earliest_sequence:
            # The selected starting point or the event identifying the old
            # snapshot expired while the caller was rebuilding its state.
            raise current
        observed_id = own.scalar(select(VFSChangeEvent.event_id).where(
            *_scope(workspace_id, tenant_key), VFSChangeEvent.sequence == expired.latest_sequence,
        ))
        if observed_id != expired.latest_event_id:
            raise RuntimeError("change journal was replaced during recovery")
        if cursor is None:
            cursor = VFSChangeCursor(workspace_id=workspace_id, tenant_id=tenant_key, consumer=consumer)
            own.add(cursor)
        cursor.sequence = target
        own.commit()
        return target
