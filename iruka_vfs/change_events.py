"""Change notifications: tell the host which paths of a workspace changed."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

_listeners_lock = threading.Lock()
_listeners: list[tuple[Callable[[dict[str, Any]], None], int | None, str | None]] = []


def add_change_listener(
    callback: Callable[[dict[str, Any]], None],
    *,
    workspace_id: int | None = None,
    tenant_id: str | None = None,
) -> Callable[[], None]:
    """Call ``callback(event)`` after each stored change made in this process.

    ``event`` is ``{"workspace_id", "tenant_id", "kind", "path", "node_type", "version"}``
    with ``kind`` one of ``created``, ``modified``, ``deleted``, ``moved`` (a move also
    carries ``old_path``). ``workspace_id`` / ``tenant_id`` narrow what is delivered.
    Returns a function that removes the listener.

    The callback runs in the thread that made the change, while that workspace is still
    locked: keep it short, hand real work to a queue, and do not call back into the same
    workspace from it. An exception raised by a callback is logged and otherwise ignored.
    """
    entry = (callback, int(workspace_id) if workspace_id is not None else None, str(tenant_id) if tenant_id else None)
    with _listeners_lock:
        _listeners.append(entry)

    def remove() -> None:
        with _listeners_lock:
            if entry in _listeners:
                _listeners.remove(entry)

    return remove


def record_change(mirror, kind: str, path: str, *, node_type: str, version: int | None, old_path: str | None = None) -> None:
    """Queue an event on the mirror; it is delivered once the change has been stored."""
    event: dict[str, Any] = {
        "workspace_id": int(mirror.workspace_id),
        "tenant_id": str(mirror.tenant_key),
        "kind": kind,
        "path": str(path),
        "node_type": str(node_type or "file"),
        "version": int(version) if version is not None else None,
    }
    if old_path is not None:
        event["old_path"] = str(old_path)
    mirror.pending_events.append(event)


def encode_pending_changes(mirror) -> list[str]:
    return [json.dumps(event, ensure_ascii=False) for event in mirror.pending_events]


def dispatch_pending_changes(mirror) -> None:
    events, mirror.pending_events = list(mirror.pending_events), []
    if not events:
        return
    with _listeners_lock:
        listeners = list(_listeners)
    for event in events:
        for callback, workspace_id, tenant_id in listeners:
            if workspace_id is not None and workspace_id != event["workspace_id"]:
                continue
            if tenant_id is not None and tenant_id != event["tenant_id"]:
                continue
            try:
                callback(dict(event))
            except Exception:
                logger.exception(
                    "workspace change listener failed: workspace_id=%s kind=%s path=%s",
                    event["workspace_id"],
                    event["kind"],
                    event["path"],
                )


def workspace_changes_channel() -> str:
    """The Redis pub/sub channel changes are published on (Redis state store only).

    Each message is one event as JSON, the same shape a listener receives. Subscribe with
    your own Redis client to follow changes made by other processes.
    """
    from iruka_vfs.dependencies import get_vfs_dependencies

    return f"{get_vfs_dependencies().settings.redis_key_namespace}:vfs:changes"


__all__ = [
    "add_change_listener",
    "dispatch_pending_changes",
    "encode_pending_changes",
    "record_change",
    "workspace_changes_channel",
]
