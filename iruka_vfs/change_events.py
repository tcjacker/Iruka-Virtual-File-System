"""Change notifications: tell the host which paths of a workspace changed."""

from __future__ import annotations

import json
import logging
import threading
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from iruka_vfs.sdk.workspace_handle import VirtualWorkspace

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Listener:
    callback: Callable[[dict[str, Any]], None]
    workspace_id: int | None
    tenant_id: str | None
    owner: weakref.ReferenceType[VirtualWorkspace] | None

    def matches(self, event: dict[str, Any], scope_key: str) -> bool:
        if self.workspace_id is not None and self.workspace_id != event["workspace_id"]:
            return False
        if self.tenant_id is not None and self.tenant_id != event["tenant_id"]:
            return False
        if self.owner is None:
            return True
        # A handle may have subscribed before its first database call.
        owner = self.owner()
        return owner is not None and not owner.closed and owner._scope_key is not None and owner._scope_key == scope_key


_listeners_lock = threading.RLock()
_listeners: dict[object, _Listener] = {}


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
    return _register_listener(callback, workspace_id=workspace_id, tenant_id=tenant_id)


def _register_listener(
    callback: Callable[[dict[str, Any]], None],
    *,
    workspace_id: int | None,
    tenant_id: str | None,
    owner: VirtualWorkspace | None = None,
) -> Callable[[], None]:
    # Each subscription has its own token, even when the same callback is
    # registered twice. Neither the registry nor remove() keeps the handle alive.
    token = object()

    def remove() -> None:
        with _listeners_lock:
            _listeners.pop(token, None)

    listener = _Listener(
        callback,
        int(workspace_id) if workspace_id is not None else None,
        str(tenant_id) if tenant_id else None,
        weakref.ref(owner, lambda _ref: remove()) if owner is not None else None,
    )
    with _listeners_lock:
        if owner is not None and owner.closed:
            raise RuntimeError(f"workspace handle for workspace {owner.workspace_id} is closed")
        _listeners[token] = listener
    return remove


def _remove_handle_listeners(owner: VirtualWorkspace) -> None:
    """Release callbacks on close, including callbacks capturing the handle."""
    with _listeners_lock:
        for token, listener in list(_listeners.items()):
            if listener.owner is not None and listener.owner() is owner:
                _listeners.pop(token, None)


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
    from iruka_vfs import runtime_state

    events, mirror.pending_events = list(mirror.pending_events), []
    if not events:
        return
    with _listeners_lock:
        listeners = list(_listeners.values())
    for event in events:
        for listener in listeners:
            if not listener.matches(event, mirror.scope_key):
                continue
            # A callback may read another workspace. Keep its tenant, scope,
            # agent and mirror separate from the command that is still running.
            context = vars(runtime_state.active_workspace_context)
            previous = context.copy()
            context.clear()
            try:
                listener.callback(dict(event))
            except Exception:
                logger.exception(
                    "workspace change listener failed: workspace_id=%s kind=%s path=%s",
                    event["workspace_id"],
                    event["kind"],
                    event["path"],
                )
            finally:
                context.clear()
                context.update(previous)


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
