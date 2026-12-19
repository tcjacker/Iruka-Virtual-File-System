from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Callable
from typing import TypeVar

from iruka_vfs.change_events import dispatch_pending_changes
from iruka_vfs.models import WorkspaceMirror
from iruka_vfs.service_ops.state import get_workspace_state_store

T = TypeVar("T")
_LOCKED_WORKSPACE_REFS: ContextVar[frozenset[tuple[str, int, str | None]]] = ContextVar(
    "locked_workspace_refs",
    default=frozenset(),
)


_HELD_WORKSPACE_LOCKS: ContextVar[dict[tuple[str, int, str | None], object]] = ContextVar(
    "held_workspace_locks",
    default={},
)
logger = logging.getLogger(__name__)


class WorkspaceLockLostError(RuntimeError):
    """The workspace lock expired while it was held; the pending write was not made."""


def renew_workspace_lock(lock) -> bool:
    """Push the lock's expiry out again. False means it had already expired.

    A Redis lock expires on its own (``VFS_REDIS_LOCK_TIMEOUT_SECONDS``) so a crashed
    process cannot block a workspace for ever. Locks without an expiry report True.
    """
    reacquire = getattr(lock, "reacquire", None)
    if lock is None or reacquire is None:
        return True
    try:
        from redis.exceptions import LockError
    except ImportError:  # no redis package, so this is not a Redis lock
        return True

    try:
        reacquire()
    except LockError:
        return False
    return True


def release_workspace_lock(lock, workspace_id: int) -> None:
    try:
        lock.release()
    except Exception as exc:
        # Usually LockNotOwnedError: the lock ran out before the work was done.
        logger.warning(
            "workspace lock was no longer held at release: workspace_id=%s error=%s: %s",
            workspace_id,
            type(exc).__name__,
            exc,
        )


def _renew_before_write(lock, workspace_id: int) -> None:
    if not renew_workspace_lock(lock):
        raise WorkspaceLockLostError(
            f"workspace lock expired before the change to workspace {workspace_id} could be stored; "
            "nothing was written. Raise VFS_REDIS_LOCK_TIMEOUT_SECONDS if operations legitimately take this long"
        )


def _pin_mirror(store, workspace_ref, mirror):
    """Let the lock holder's reads reuse ``mirror`` (stores that reload on every read only)."""
    pin = getattr(store, "pin_mirror", None)
    return pin(workspace_ref, mirror) if pin is not None and mirror is not None else None


def _unpin_mirror(store, token) -> None:
    if token is not None:
        store.unpin_mirror(token)


@contextmanager
def mark_workspace_lock_held(workspace_ref, lock=None, mirror=None) -> object:
    ref_key = (workspace_ref.tenant_key, int(workspace_ref.workspace_id), workspace_ref.scope_key)
    current = _LOCKED_WORKSPACE_REFS.get()
    token = _LOCKED_WORKSPACE_REFS.set(current | {ref_key})
    held = _HELD_WORKSPACE_LOCKS.get()
    lock_token = _HELD_WORKSPACE_LOCKS.set({**held, ref_key: lock} if lock is not None else held)
    store = get_workspace_state_store() if mirror is not None else None
    pin_token = _pin_mirror(store, workspace_ref, mirror)
    try:
        yield
    finally:
        _unpin_mirror(store, pin_token)
        _HELD_WORKSPACE_LOCKS.reset(lock_token)
        _LOCKED_WORKSPACE_REFS.reset(token)


def _drop_stale_copy(store, workspace_ref) -> None:
    """After taking the lock: a copy kept from before it (a read snapshot) may be out of date."""
    invalidate = getattr(store, "invalidate_pinned_mirror", None)
    if invalidate is not None:
        invalidate(workspace_ref)


def _resolve_workspace_ref(store, workspace_id: int, *, tenant_key: str | None, scope_key: str | None):
    """Where the workspace's mirror lives, or None if it has none.

    The mirror itself is read after the lock is taken; reading it here as well would fetch
    and decode the whole workspace twice per change.
    """
    peek = getattr(store, "peek_workspace", None)
    if peek is not None:
        state = peek(workspace_id, tenant_key=tenant_key, scope_key=scope_key)
        return state.ref if state is not None else None
    current = store.get_workspace_mirror(workspace_id, tenant_key=tenant_key, scope_key=scope_key)
    return store.workspace_ref(mirror=current) if current is not None else None


def mutate_workspace_mirror(
    workspace_id: int,
    *,
    tenant_key: str | None = None,
    scope_key: str | None = None,
    mutate: Callable[[WorkspaceMirror], tuple[T, bool]],
    metadata_only: bool = False,
) -> T | None:
    """Apply ``mutate`` under the workspace lock and store the mirror if it reports a change.

    ``metadata_only``: the change touches no node (access mode, guidance state), so a store
    that keeps nodes apart from the metadata need not write the nodes again.
    """
    store = get_workspace_state_store()
    workspace_ref = _resolve_workspace_ref(store, workspace_id, tenant_key=tenant_key, scope_key=scope_key)
    if workspace_ref is None:
        return None
    ref_key = (workspace_ref.tenant_key, int(workspace_ref.workspace_id), workspace_ref.scope_key)
    lock = None
    needs_lock = ref_key not in _LOCKED_WORKSPACE_REFS.get()
    if needs_lock:
        lock = store.workspace_lock(workspace_ref=workspace_ref)
        if not lock.acquire(blocking=True):
            raise TimeoutError(f"failed to acquire workspace lock: {workspace_id}")
        _drop_stale_copy(store, workspace_ref)
    try:
        current = store.load_workspace_mirror(workspace_ref)
        if current is None:
            return None
        pin_token = _pin_mirror(store, workspace_ref, current)
        with current.lock:
            try:
                result, changed = mutate(current)
            except BaseException:
                current.pending_events.clear()
                # ``current`` may hold half of the change. Make later reads under this lock
                # fetch the stored mirror again instead of reusing it.
                invalidate = getattr(store, "invalidate_pinned_mirror", None)
                if invalidate is not None:
                    invalidate(workspace_ref)
                raise
            if changed:
                # Renewing also proves the lock is still ours. Without it, a write made
                # after the lock expired could overwrite another caller's change.
                _renew_before_write(lock if lock is not None else _HELD_WORKSPACE_LOCKS.get().get(ref_key), workspace_id)
                store_metadata = getattr(store, "set_workspace_metadata", None) if metadata_only else None
                (store_metadata or store.set_workspace_mirror)(current)
                dispatch_pending_changes(current)
            else:
                current.pending_events.clear()
            return result
    finally:
        _unpin_mirror(store, locals().get("pin_token"))
        if lock is not None:
            release_workspace_lock(lock, workspace_id)


def execute_workspace_mirror_transaction(
    workspace_id: int,
    *,
    tenant_key: str | None = None,
    scope_key: str | None = None,
    execute: Callable[[WorkspaceMirror, object], T],
) -> T | None:
    store = get_workspace_state_store()
    workspace_ref = _resolve_workspace_ref(store, workspace_id, tenant_key=tenant_key, scope_key=scope_key)
    if workspace_ref is None:
        return None
    ref_key = (workspace_ref.tenant_key, int(workspace_ref.workspace_id), workspace_ref.scope_key)
    lock = None
    needs_lock = ref_key not in _LOCKED_WORKSPACE_REFS.get()
    if needs_lock:
        lock = store.workspace_lock(workspace_ref=workspace_ref)
        if not lock.acquire(blocking=True):
            raise TimeoutError(f"failed to acquire workspace lock: {workspace_id}")
        _drop_stale_copy(store, workspace_ref)
    try:
        current = store.load_workspace_mirror(workspace_ref)
        if current is None:
            return None
        with mark_workspace_lock_held(workspace_ref, lock, current):
            return execute(current, workspace_ref)
    finally:
        if lock is not None:
            release_workspace_lock(lock, workspace_id)
