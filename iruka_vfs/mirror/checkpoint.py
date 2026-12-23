from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import logging
import threading
import time
import traceback

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from iruka_vfs.constants import (
    MEMORY_CACHE_FLUSH_BATCH,
    MEMORY_CACHE_FLUSH_INTERVAL_SECONDS,
    VFS_CHECKPOINT_DEBOUNCE_SECONDS,
    VFS_CHECKPOINT_MAX_FAILURES,
    VFS_CHECKPOINT_RETRY_BASE_SECONDS,
    VFS_CHECKPOINT_RETRY_MAX_SECONDS,
)
from iruka_vfs.dependency_resolution import resolve_vfs_repositories
from iruka_vfs.limits import shorten_for_log
from iruka_vfs.models import WorkspaceMirror
from iruka_vfs.service_ops.state import get_workspace_state_store
from iruka_vfs import runtime_state
from iruka_vfs.timeutil import utc_now


def mirror_has_dirty_state(mirror: WorkspaceMirror) -> bool:
    return bool(
        mirror.dirty_content_node_ids
        or mirror.dirty_structure_node_ids
        or mirror.dirty_session
        or mirror.dirty_workspace_metadata
    )


logger = logging.getLogger(__name__)


def _checkpoint_retry_delay_seconds(failure_count: int) -> float:
    exponent = max(int(failure_count) - 1, 0)
    return min(max(VFS_CHECKPOINT_RETRY_BASE_SECONDS, 0.01) * (2 ** exponent), max(VFS_CHECKPOINT_RETRY_MAX_SECONDS, 0.01))


def _clear_checkpoint_failure_state(workspace_ref) -> None:
    store = get_workspace_state_store()
    store.clear_retry_count(workspace_ref)
    store.clear_dead_letter_payload(workspace_ref)
    store.remove_dead_letter(workspace_ref)


def _record_checkpoint_failure(workspace_ref, *, reason: str, error_payload: dict[str, object]) -> tuple[bool, int]:
    store = get_workspace_state_store()
    failure_count = store.increment_retry_count(workspace_ref)
    max_failures = max(int(VFS_CHECKPOINT_MAX_FAILURES), 1)
    error_summary = shorten_for_log(
        str(error_payload.get("error_message") or error_payload.get("error") or error_payload.get("error_type") or "")
    )
    if failure_count >= max_failures:
        logger.error(
            "workspace checkpoint dead-lettered: workspace_id=%s tenant_id=%s reason=%s failures=%s error=%s; "
            "changes stay in the live mirror and are not persisted until workspace.flush() succeeds",
            workspace_ref.workspace_id,
            workspace_ref.tenant_key,
            reason,
            failure_count,
            error_summary,
        )
    else:
        logger.warning(
            "workspace checkpoint failed, will retry: workspace_id=%s tenant_id=%s reason=%s failures=%s/%s error=%s",
            workspace_ref.workspace_id,
            workspace_ref.tenant_key,
            reason,
            failure_count,
            max_failures,
            error_summary,
        )
    if failure_count >= max_failures:
        store.add_dead_letter(workspace_ref)
        store.set_dead_letter_payload(
            workspace_ref,
            {
                "workspace_id": int(workspace_ref.workspace_id),
                "tenant_key": str(workspace_ref.tenant_key),
                "scope_key": str(workspace_ref.scope_key),
                "failure_count": failure_count,
                "reason": reason,
                "last_failure": error_payload,
                "ts": utc_now().isoformat(),
                "retried_at": time.time(),  # the automatic retry counts its interval from here
            },
        )
        return True, failure_count
    return False, failure_count


def _blocked_retry_delay_seconds(error_payload: dict[str, object] | None) -> float | None:
    """Delay before retrying a checkpoint that another open transaction blocked, or None.

    A request that has not committed its bootstrap yet, or that holds a row lock, is not a
    fault of the workspace: it clears as soon as that request commits. Such failures are
    retried without counting towards the dead-letter limit, for a bounded time, so that a
    transaction that never ends is still reported.
    """
    from iruka_vfs import constants

    blocked_since = (error_payload or {}).get("blocked_since")
    if blocked_since is None:
        return None
    elapsed = max(time.time() - float(blocked_since), 0.0)
    if elapsed >= float(constants.VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS):
        return None
    base = max(VFS_CHECKPOINT_RETRY_BASE_SECONDS, 0.01)
    return min(max(base, elapsed / 2), max(VFS_CHECKPOINT_RETRY_MAX_SECONDS, 0.01))


def snapshot_workspace_checkpoint_metrics() -> dict[str, int]:
    return get_workspace_state_store().get_checkpoint_metrics()


def enqueue_workspace_checkpoint(workspace_ref, *, due_at: float | None = None, force: bool = False) -> None:
    scheduled_at = due_at if due_at is not None else time.time() + max(VFS_CHECKPOINT_DEBOUNCE_SECONDS, 0.0)
    get_workspace_state_store().enqueue_workspace_checkpoint(workspace_ref, due_at=scheduled_at, force=force)


def resolve_workspace_ref_for_flush(
    workspace_id: int,
    *,
    tenant_key: str,
    scope_key: str | None = None,
):
    store = get_workspace_state_store()
    mirror = None
    if scope_key:
        mirror = store.get_workspace_mirror(
            workspace_id,
            tenant_key=tenant_key,
            scope_key=scope_key,
        )
    if mirror is None:
        mirror = store.get_workspace_mirror(workspace_id, tenant_key=tenant_key)
    if mirror is None:
        return None
    return store.workspace_ref(mirror=mirror)


def _node_matches_payload(node, payload: dict[str, object]) -> bool:
    if node is None:
        return False
    return (
        int(node.parent_id) if node.parent_id is not None else None
    ) == payload["parent_id"] and str(node.name or "") == payload["name"] and str(
        node.node_type or "file"
    ) == str(payload["node_type"] or "file") and str(node.content_text or "") == str(
        payload["content_text"] or ""
    ) and int(node.version_no or 1) == int(payload["version_no"] or 1)


def _unsaved_ancestors(mirror: WorkspaceMirror, node_id: int) -> int:
    """How many directories above the node, counting upwards without a gap, are not in the database yet."""
    count = 0
    node = mirror.nodes.get(node_id)
    while node is not None and node.parent_id is not None and int(node.parent_id) < 0:
        count += 1
        if count > len(mirror.nodes):
            break  # a parent loop; the write reports it
        node = mirror.nodes.get(int(node.parent_id))
    return count


def _snapshot_dirty_batch_locked(mirror: WorkspaceMirror) -> dict[str, object]:
    structure = {int(node_id) for node_id in mirror.dirty_structure_node_ids}
    content = {int(node_id) for node_id in mirror.dirty_content_node_ids}
    # A node can only be written once its parent has an id in the database, so new
    # directories go before what is inside them. Taking the batch by id alone put the newest
    # nodes first: a new directory with more new files than one batch holds was left out of
    # every batch, and the checkpoint failed each time.
    dirty_ids = sorted(
        structure | content,
        key=lambda node_id: (_unsaved_ancestors(mirror, node_id), node_id not in structure, node_id),
    )[:MEMORY_CACHE_FLUSH_BATCH]
    dirty_content_ids = [node_id for node_id in dirty_ids if node_id in content]
    dirty_structure_ids = [node_id for node_id in dirty_ids if node_id in structure]
    dirty_payloads: list[dict[str, object]] = []
    for node_id in dirty_ids:
        node = mirror.nodes.get(node_id)
        if not node:
            continue
        dirty_payloads.append(
            {
                "node_id": int(node.id),
                "parent_id": int(node.parent_id) if node.parent_id is not None else None,
                "name": str(node.name or ""),
                "node_type": str(node.node_type or "file"),
                "content_text": str(node.content_text or ""),
                "version_no": int(node.version_no or 1),
            }
        )
    return {
        "snapshot_revision": int(mirror.revision),
        "dirty_content_ids": set(dirty_content_ids),
        "dirty_structure_ids": set(dirty_structure_ids),
        "dirty_ids": dirty_ids,
        "dirty_payloads": dirty_payloads,
        "session_dirty": bool(mirror.dirty_session),
        "metadata_dirty": bool(mirror.dirty_workspace_metadata),
        "cwd_node_id": int(mirror.cwd_node_id),
        "workspace_metadata": dict(mirror.workspace_metadata),
        "tenant_key": str(mirror.tenant_key),
        "workspace_id": int(mirror.workspace_id),
    }


def _remap_payload_node_ids(
    payloads: list[dict[str, object]],
    remapped_ids: list[tuple[int, int]],
) -> list[dict[str, object]]:
    if not remapped_ids:
        return payloads
    remap = {int(temp_id): int(real_id) for temp_id, real_id in remapped_ids}
    remapped_payloads: list[dict[str, object]] = []
    for payload in payloads:
        item = dict(payload)
        node_id = int(item["node_id"])
        parent_id = item["parent_id"]
        item["node_id"] = remap.get(node_id, node_id)
        if parent_id is not None:
            item["parent_id"] = remap.get(int(parent_id), int(parent_id))
        remapped_payloads.append(item)
    return remapped_payloads


def _confirm_flushed_snapshot_locked(
    current: WorkspaceMirror,
    *,
    snapshot: dict[str, object],
    remapped_ids: list[tuple[int, int]],
) -> None:
    from iruka_vfs import workspace_mirror as mirror_api

    snapshot_revision = int(snapshot["snapshot_revision"])
    flushed_payloads = _remap_payload_node_ids(list(snapshot["dirty_payloads"]), remapped_ids)
    remap = {int(temp_id): int(real_id) for temp_id, real_id in remapped_ids}
    content_ids = {remap.get(int(node_id), int(node_id)) for node_id in set(snapshot["dirty_content_ids"])}
    structure_ids = {remap.get(int(node_id), int(node_id)) for node_id in set(snapshot["dirty_structure_ids"])}

    for temp_id, real_id in remapped_ids:
        node = current.nodes.pop(temp_id, None)
        if not node:
            continue
        node.id = real_id
        if node.parent_id is not None:
            node.parent_id = remap.get(int(node.parent_id), int(node.parent_id))
        current.nodes[real_id] = node
        if current.cwd_node_id == temp_id:
            current.cwd_node_id = real_id
        for state in current.agents.values():
            if state.get("cwd") == temp_id:
                state["cwd"] = real_id

    for node in current.nodes.values():
        if node.parent_id is not None:
            node.parent_id = remap.get(int(node.parent_id), int(node.parent_id))

    mirror_api.rebuild_workspace_mirror_indexes_locked(current)

    from iruka_vfs.file_history import remap_file_history

    remap_file_history(current, remap)
    # The dirty sets still name the temporary ids. Move them to the real ids, otherwise
    # the discards below miss and a workspace that ever created a node stays dirty forever.
    # An id with no node behind it has nothing left to write, so it is dropped as well.
    current.dirty_content_node_ids = {
        remap.get(int(node_id), int(node_id)) for node_id in current.dirty_content_node_ids
    } & set(current.nodes)
    current.dirty_structure_node_ids = {
        remap.get(int(node_id), int(node_id)) for node_id in current.dirty_structure_node_ids
    } & set(current.nodes)

    for payload in flushed_payloads:
        node_id = int(payload["node_id"])
        current_node = current.nodes.get(node_id)
        if node_id in content_ids and _node_matches_payload(current_node, payload):
            current.dirty_content_node_ids.discard(node_id)
        if node_id in structure_ids and _node_matches_payload(current_node, payload):
            current.dirty_structure_node_ids.discard(node_id)

    if bool(snapshot["session_dirty"]) and int(current.cwd_node_id) == int(snapshot["cwd_node_id"]):
        current.dirty_session = False
    if bool(snapshot["metadata_dirty"]) and dict(current.workspace_metadata) == dict(snapshot["workspace_metadata"]):
        current.dirty_workspace_metadata = False

    current.checkpoint_revision = max(int(current.checkpoint_revision), snapshot_revision)
    # A store that keeps "all nodes as of the last full write" plus "the dirty nodes" can no
    # longer describe this mirror that way: nodes that just lost their dirty mark have their
    # latest content only among the dirty ones, and new nodes changed id. With more dirty
    # nodes than one batch, some stay dirty, and writing just those would leave the stored
    # mirror with the old content and the temporary ids.
    current.nodes_snapshot_stale = True


def announce_process_alive(store=None) -> None:
    """Tell the state store this process is alive (see WorkspaceMirror.bootstrap_owner)."""
    from iruka_vfs import constants

    touch = getattr(store or get_workspace_state_store(), "touch_process", None)
    if touch is None:
        return
    try:
        touch(runtime_state.process_id, max(float(constants.VFS_PROCESS_HEARTBEAT_SECONDS), 1.0) * 3)
    except Exception:
        logger.exception("could not record that this process is alive")


class SetupNotCommitted(RuntimeError):
    """The rows a mirror was built from are not in the database (yet).

    Nothing can be written for such a workspace: an UPDATE of a row that is not there changes
    nothing and reports no error, which would pass for a successful save.
    """


def _setup_rows_missing(db, repositories, mirror) -> bool:
    tenant_key = str(getattr(mirror, "tenant_key", None) or mirror.ref.tenant_key)
    workspace_id = int(getattr(mirror, "workspace_id", None) or mirror.ref.workspace_id)
    if repositories.session.get_active_session(db, workspace_id, tenant_key) is not None:
        return False
    return repositories.node.get_root(db, workspace_id, tenant_key) is None


def bootstrap_rows_lost(db, repositories, store, mirror, *, missing_since: float | None = None) -> bool:
    """True if the rows this mirror was built from are gone for good.

    ``mirror`` needs workspace_id, tenant_key, session_id and bootstrap_owner (a peek will
    do). The rows count as lost when they are missing and either the process that made them
    no longer reports in, or they have been missing since ``missing_since`` for longer than
    VFS_SETUP_COMMIT_GRACE_SECONDS: that process is alive, but its transaction was rolled
    back. Before that, a creator that is alive may simply not have committed yet.
    """
    from iruka_vfs import constants

    owner = str(getattr(mirror, "bootstrap_owner", "") or "")
    if not owner:
        return False
    waited_out = (
        missing_since is not None
        and time.time() - float(missing_since) >= float(constants.VFS_SETUP_COMMIT_GRACE_SECONDS)
    )
    if not waited_out:
        if owner == runtime_state.process_id:
            return False
        alive = getattr(store, "process_alive", None)
        if alive is None or alive(owner):
            return False
    return _setup_rows_missing(db, repositories, mirror)


def _restore_missing_rows(
    db, repositories, store, mirror: WorkspaceMirror, *, missing_since: float | None = None
) -> str:
    """Deal with a mirror that still names the process that built it.

    Returns "confirmed" when the rows are in the database (the creator committed),
    "restored" when they were lost and have been inserted again, and "" when the mirror
    names no creator or the database holds rows this function cannot judge. Raises
    SetupNotCommitted while the rows are missing and may still arrive: the creator is alive
    and the grace period (counted from ``missing_since``) has not passed.

    The rows go back under the ids the mirror already uses, so nothing in the mirror has
    to change and every process keeps the session id it knows. Should the creator still
    hold them in an open transaction, its uncommitted rows have the same primary keys: the
    insert then waits and fails, nothing is duplicated, and the next checkpoint looks again.
    """
    if not str(getattr(mirror, "bootstrap_owner", "") or ""):
        return ""
    tenant_key = str(mirror.tenant_key)
    workspace_id = int(mirror.workspace_id)
    session = repositories.session.get_active_session(db, workspace_id, tenant_key)
    if session is not None:
        return "confirmed" if int(session.id) == int(mirror.session_id) else ""
    if repositories.node.get_root(db, workspace_id, tenant_key) is not None:
        return ""
    restore_nodes = getattr(repositories.node, "restore_nodes", None)
    restore_session = getattr(repositories.session, "restore_session", None)
    if restore_nodes is None or restore_session is None:
        raise SetupNotCommitted(
            f"workspace {workspace_id} was set up in a transaction that is not in the database, and "
            "these repositories cannot write its rows again (no restore_nodes / restore_session)"
        )
    if not bootstrap_rows_lost(db, repositories, store, mirror, missing_since=missing_since):
        raise SetupNotCommitted(
            f"workspace {workspace_id} was set up in a transaction that has not been committed; "
            "nothing can be saved until it is. Commit the request session after ensure()"
        )

    saved = {int(node_id): node for node_id, node in mirror.nodes.items() if int(node_id) > 0}

    def depth(node_id: int) -> int:
        steps = 0
        current = saved.get(node_id)
        while current is not None and current.parent_id is not None and int(current.parent_id) in saved:
            steps += 1
            if steps > len(saved):
                raise ValueError(f"parent loop in workspace {workspace_id}")
            current = saved[int(current.parent_id)]
        return steps

    levels: dict[int, list[dict[str, object]]] = {}
    for node_id, node in saved.items():
        parent_id = int(node.parent_id) if node.parent_id is not None else None
        levels.setdefault(depth(node_id), []).append(
            {
                "node_id": node_id,
                # A parent that was never saved gets its id later; the node is dirty and
                # the write that follows moves it there.
                "parent_id": parent_id if parent_id in saved else None,
                "name": str(node.name or ""),
                "node_type": str(node.node_type or "file"),
                "content_text": str(node.content_text or ""),
                "version_no": int(node.version_no or 1),
            }
        )
    for level in sorted(levels):  # parents before children
        restore_nodes(db, tenant_key=tenant_key, workspace_id=workspace_id, payloads=levels[level])
    cwd_node_id = int(mirror.cwd_node_id) if int(mirror.cwd_node_id) in saved else int(mirror.root_id)
    restore_session(
        db,
        session_id=int(mirror.session_id),
        tenant_key=tenant_key,
        workspace_id=workspace_id,
        cwd_node_id=cwd_node_id,
    )
    logger.warning(
        "workspace %s (tenant %s) was set up in a transaction that was rolled back or ended before committing; "
        "its %s files and directories were written to the database again from the live mirror",
        workspace_id,
        tenant_key,
        len(saved),
    )
    return "restored"


def _checkpoint_session_maker_for(scope_key: str | None):
    """The session maker of the database a scope lives in, or None if this process has none.

    A scope registered through ensure_workspace_checkpoint_worker wins. When nothing has
    been registered at all, the process-wide default is used. When other scopes are
    registered but not this one, the workspace belongs to a database this process has
    never been given, and writing it to another database would be wrong.
    """
    makers = runtime_state.workspace_checkpoint_session_makers
    maker = makers.get(str(scope_key or ""))
    if maker is not None:
        return maker
    if makers:
        return None
    return runtime_state.workspace_checkpoint_session_maker


def _register_exit_hook() -> None:
    # The state lives in runtime_state: this module can be reloaded, and a second hook
    # would wait a second time for a lock the first one keeps.
    if runtime_state.checkpoint_exit_hook_registered:
        return
    import atexit

    atexit.register(_finish_checkpoint_work_at_exit)
    runtime_state.checkpoint_exit_hook_registered = True


def _finish_checkpoint_work_at_exit() -> None:
    """Let a checkpoint that is being written finish before the interpreter stops.

    The worker is a daemon thread: without this it is cut off wherever it is. Cut off
    in the middle of a write, it leaves the workspace lock in Redis until the lock expires
    (``VFS_REDIS_LOCK_TIMEOUT_SECONDS``), and other processes cannot use the workspace
    meanwhile; cut off just after taking an entry from the queue, it loses the entry.
    """
    from iruka_vfs import constants

    runtime_state.checkpoint_exiting.set()  # no new entry is started from here on
    wait_seconds = float(constants.VFS_CHECKPOINT_EXIT_WAIT_SECONDS)
    if wait_seconds > 0:
        with runtime_state.checkpoint_busy_changed:
            runtime_state.checkpoint_busy_changed.wait_for(
                lambda: not runtime_state.checkpoint_busy_workers, timeout=wait_seconds
            )


def ensure_workspace_checkpoint_worker(engine: Engine, scope_key: str | None = None) -> None:
    makers = runtime_state.workspace_checkpoint_session_makers
    if runtime_state.workspace_checkpoint_worker_started and (not scope_key or scope_key in makers):
        return
    with runtime_state.redis_client_lock:
        if scope_key and scope_key not in makers:
            makers[str(scope_key)] = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)
        if runtime_state.workspace_checkpoint_worker_started:
            return
        runtime_state.workspace_checkpoint_session_maker = sessionmaker(
            bind=engine,
            autoflush=False,
            autocommit=False,
            class_=Session,
        )
        import threading

        worker = threading.Thread(
            target=workspace_checkpoint_worker,
            args=(runtime_state.worker_generation,),
            name="vfs-workspace-checkpoint-worker",
            daemon=True,
        )
        worker.start()
        runtime_state.workspace_checkpoint_worker_started = True
        _register_exit_hook()


def workspace_checkpoint_worker(generation: int | None = None) -> None:
    from iruka_vfs import constants
    from iruka_vfs import workspace_mirror as mirror_api

    if runtime_state.workspace_checkpoint_session_maker is None:
        return
    if generation is None:
        generation = runtime_state.worker_generation

    def superseded() -> bool:
        return runtime_state.worker_generation != generation or runtime_state.checkpoint_exiting.is_set()

    store = get_workspace_state_store()
    next_orphan_check = 0.0
    next_beat = 0.0
    while not superseded():
        if time.time() >= next_beat:
            announce_process_alive(store)
            next_beat = time.time() + max(float(constants.VFS_PROCESS_HEARTBEAT_SECONDS), 1.0)
        if time.time() >= next_orphan_check:
            next_orphan_check = time.time() + min(
                _requeue_orphaned_checkpoints(store), _retry_dead_letters(store, superseded)
            )
        try:
            workspace_ref = store.pop_checkpoint(timeout_seconds=max(int(MEMORY_CACHE_FLUSH_INTERVAL_SECONDS), 1))
        except Exception:
            continue
        if not workspace_ref:
            continue
        with _announced_work():
            if superseded():
                # Reconfigured, or the process is exiting: hand the entry back untouched.
                try:
                    store.requeue_checkpoint(workspace_ref)
                except Exception:
                    pass
                return
            _process_checkpoint_entry(store, workspace_ref)


@contextmanager
def _announced_work():
    """Mark this worker thread as writing, so the exit hook waits for it.

    Enter this before looking at the exit flag: the exit hook sets the flag and then waits
    for the announced workers, so one of the two sees the other.
    """
    me = threading.get_ident()
    with runtime_state.checkpoint_busy_changed:
        runtime_state.checkpoint_busy_workers.add(me)
    try:
        yield
    finally:
        with runtime_state.checkpoint_busy_changed:
            runtime_state.checkpoint_busy_workers.discard(me)
            runtime_state.checkpoint_busy_changed.notify_all()


def _retry_dead_letters(store, superseded=lambda: False) -> float:
    """Try dead-lettered workspaces again. Returns the seconds until the next look.

    Most dead letters come from an outage that ends (the database restarts, the network
    comes back). Without this each one waits for somebody to call
    retry_dead_letter_workspace(), with its changes unsaved meanwhile.
    """
    from iruka_vfs import constants

    interval = float(constants.VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS)
    if interval <= 0:
        return 60.0
    try:
        refs = list(store.list_dead_letter_refs())
    except Exception:
        logger.exception("could not list dead-lettered workspaces")
        refs = []
    for workspace_ref in refs:
        if _checkpoint_session_maker_for(workspace_ref.scope_key) is None:
            continue  # a process connected to that workspace's database has to do it
        try:
            payload = dict(store.get_dead_letter_payload(workspace_ref) or {})
            if time.time() - float(payload.get("retried_at") or 0.0) < interval:
                continue
            # Stamp it first, so workers of other processes do not try at the same moment.
            payload["retried_at"] = time.time()
            payload["auto_retries"] = int(payload.get("auto_retries") or 0) + 1
            store.set_dead_letter_payload(workspace_ref, payload)
            with _announced_work():
                if superseded():
                    return interval
                ok, has_more_dirty = run_checkpoint_cycle(workspace_ref)
                while ok and has_more_dirty and not superseded():
                    ok, has_more_dirty = run_checkpoint_cycle(workspace_ref)
            if ok:
                logger.warning(
                    "dead-lettered workspace saved on automatic retry: workspace_id=%s tenant_id=%s",
                    workspace_ref.workspace_id,
                    workspace_ref.tenant_key,
                )
        except Exception:
            logger.exception(
                "automatic retry of dead-lettered workspace %s failed", workspace_ref.workspace_id
            )
    return max(min(interval / 4, 15.0), 1.0)


def _process_checkpoint_entry(store, workspace_ref) -> None:
    """One entry taken from the checkpoint queue: save it, put it back, or record the failure."""
    from iruka_vfs.cache.ops import cache_metric_inc

    try:
        if store.get_dead_letter_payload(workspace_ref):
            store.clear_checkpoint_schedule(workspace_ref)
            return
        if _checkpoint_session_maker_for(workspace_ref.scope_key) is None:
            # Another process, connected to that workspace's database, has to take it.
            time.sleep(max(VFS_CHECKPOINT_DEBOUNCE_SECONDS, 0.2))
            store.requeue_checkpoint(workspace_ref)
            cache_metric_inc("checkpoint_requeue")
            return
        due_at = store.get_checkpoint_due_at(workspace_ref)
        if due_at is not None:
            remaining = due_at - time.time()
            if remaining > 0:
                time.sleep(min(remaining, max(VFS_CHECKPOINT_DEBOUNCE_SECONDS, 0.01)))
                store.requeue_checkpoint(workspace_ref)
                cache_metric_inc("checkpoint_requeue")
                return
        try:
            ok, has_more_dirty = run_checkpoint_cycle(workspace_ref, only_if_due=True)
        except CheckpointNotDue:
            # Rescheduled while this worker waited for the workspace lock (another worker
            # has just failed and backed off, or a new write restarted the debounce).
            time.sleep(max(VFS_CHECKPOINT_DEBOUNCE_SECONDS, 0.01))
            store.requeue_checkpoint(workspace_ref)
            cache_metric_inc("checkpoint_requeue")
            return
        _after_cycle(store, workspace_ref, ok=ok, has_more_dirty=has_more_dirty)
    except Exception as exc:
        cache_metric_inc("flush_error")
        error_payload = {
            "ts": utc_now().isoformat(),
            "error_type": type(exc).__name__,
            "error_message": str(exc),
            "traceback": traceback.format_exc(limit=20),
        }
        store.set_error_payload(workspace_ref, error_payload)
        store.clear_checkpoint_schedule(workspace_ref)
        dead_lettered, failure_count = _record_checkpoint_failure(
            workspace_ref,
            reason="worker-exception",
            error_payload=error_payload,
        )
        if dead_lettered:
            cache_metric_inc("checkpoint_dead_letter")
            return
        enqueue_workspace_checkpoint(
            workspace_ref,
            due_at=time.time() + _checkpoint_retry_delay_seconds(failure_count),
            force=True,
        )
        cache_metric_inc("checkpoint_retry")


def _requeue_orphaned_checkpoints(store) -> float:
    """Put back checkpoints whose queue entry was lost. Returns the seconds until the next look."""
    from iruka_vfs import constants
    from iruka_vfs.cache.ops import cache_metric_inc as _cache_metric_inc

    overdue_seconds = float(constants.VFS_CHECKPOINT_ORPHAN_SECONDS)
    requeue = getattr(store, "requeue_overdue_checkpoints", None)
    if overdue_seconds <= 0 or requeue is None:
        return 60.0
    try:
        requeued = int(requeue(overdue_seconds=overdue_seconds) or 0)
    except Exception:
        logger.exception("could not look for orphaned workspace checkpoints")
        requeued = 0
    if requeued:
        logger.warning("requeued %s workspace checkpoint(s) whose queue entry was lost", requeued)
        for _ in range(requeued):
            _cache_metric_inc("checkpoint_orphan_requeue")
    return max(overdue_seconds / 2, 1.0)


def _after_cycle(store, workspace_ref, *, ok: bool, has_more_dirty: bool) -> None:
    """What the worker does with the outcome of one checkpoint cycle.

    A failed write leaves the mirror dirty, so "still dirty" must not be looked at first:
    that sent every failure back into the queue after one debounce interval, without
    backoff and without counting it, and the dead-letter set was never reached. Each such
    retry holds the workspace lock while it waits for the database.
    """
    from iruka_vfs.cache.ops import cache_metric_inc

    if not ok:
        if _checkpoint_session_maker_for(workspace_ref.scope_key) is None:
            cache_metric_inc("checkpoint_requeue")  # another process has to take it
            return
        _after_failed_cycle(store, workspace_ref)
        return
    if has_more_dirty:
        cache_metric_inc("checkpoint_requeue")
        return
    _clear_checkpoint_failure_state(workspace_ref)


def _after_failed_cycle(store, workspace_ref) -> None:
    """Schedule the retry of a checkpoint that could not be written, or dead-letter it."""
    from iruka_vfs.cache.ops import cache_metric_inc

    error_payload = store.get_error_payload(workspace_ref) or {"error_message": "flush returned false"}
    blocked_delay = _blocked_retry_delay_seconds(dict(error_payload))
    if blocked_delay is not None:
        enqueue_workspace_checkpoint(workspace_ref, due_at=time.time() + blocked_delay, force=True)
        cache_metric_inc("checkpoint_blocked_retry")
        return
    dead_lettered, failure_count = _record_checkpoint_failure(
        workspace_ref,
        reason="flush-returned-false",
        error_payload=dict(error_payload),
    )
    if dead_lettered:
        cache_metric_inc("checkpoint_dead_letter")
        store.clear_checkpoint_schedule(workspace_ref)
        return
    enqueue_workspace_checkpoint(
        workspace_ref,
        due_at=time.time() + _checkpoint_retry_delay_seconds(failure_count),
        force=True,
    )
    cache_metric_inc("checkpoint_retry")


class CheckpointNotDue(Exception):
    """The checkpoint was rescheduled to a later time while the caller waited for the lock."""


def run_checkpoint_cycle(workspace_ref, *, only_if_due: bool = False) -> tuple[bool, bool]:
    """Save the workspace's unsaved changes. Returns (written without error, still dirty).

    ``only_if_due`` is for the background worker: it raises ``CheckpointNotDue``, leaving the
    schedule alone, if the checkpoint turns out to be scheduled for later once the workspace
    lock is held. An explicit flush always writes.
    """
    store = get_workspace_state_store()
    if _workspace_is_clean(store, workspace_ref):
        # Already saved by an earlier flush: no need to load the workspace to find that out.
        # A write that lands after the schedule is cleared queues its own checkpoint; one that
        # landed just before is caught by the second look.
        store.clear_checkpoint_schedule(workspace_ref)
        has_more_dirty = _workspace_still_dirty(store, workspace_ref)
        if has_more_dirty:
            enqueue_workspace_checkpoint(workspace_ref)
        return True, has_more_dirty
    ok = flush_workspace_mirror(None, workspace_ref=workspace_ref, only_if_due=only_if_due)
    store.clear_checkpoint_schedule(workspace_ref)
    has_more_dirty = _workspace_still_dirty(store, workspace_ref)
    if has_more_dirty:
        enqueue_workspace_checkpoint(workspace_ref)
    return ok, has_more_dirty


def _workspace_is_clean(store, workspace_ref) -> bool:
    """True only when the mirror is there and known to have nothing unsaved."""
    peek = getattr(store, "peek_workspace", None)
    if peek is None:
        return False
    state = peek(
        workspace_ref.workspace_id,
        tenant_key=workspace_ref.tenant_key,
        scope_key=workspace_ref.scope_key,
    )
    return state is not None and not state.dirty


def _workspace_still_dirty(store, workspace_ref) -> bool:
    peek = getattr(store, "peek_workspace", None)
    if peek is not None:
        state = peek(
            workspace_ref.workspace_id,
            tenant_key=workspace_ref.tenant_key,
            scope_key=workspace_ref.scope_key,
        )
        return bool(state and state.dirty)
    current = store.load_workspace_mirror(workspace_ref)
    return bool(current and mirror_has_dirty_state(current))


def _apply_db_lock_timeout(db: Session) -> None:
    """Bound row-lock waits of a checkpoint transaction (PostgreSQL only).

    A checkpoint holds the workspace lock while it writes. If a request transaction holds a
    lock on one of those rows and is itself waiting for the workspace lock, the database
    cannot see the cycle; without a bound both would wait forever.
    """
    from iruka_vfs import constants

    timeout_ms = int(constants.VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS)
    if timeout_ms <= 0:
        return
    try:
        dialect_name = db.get_bind().dialect.name
    except Exception:
        return
    if dialect_name != "postgresql":
        return
    from sqlalchemy import text

    db.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": f"{timeout_ms}ms"})


def _blocked_by_open_transaction(exc: BaseException) -> bool:
    """PostgreSQL: a row-lock wait that timed out (55P03), or a parent row that is not visible
    yet because the transaction that inserted it has not committed (23503)."""
    return str(getattr(getattr(exc, "orig", None), "sqlstate", "") or "") in {"55P03", "23503"}


def flush_workspace_mirror(mirror: WorkspaceMirror | None, *, workspace_ref=None, only_if_due: bool = False) -> bool:
    from iruka_vfs.cache.ops import cache_metric_inc
    from iruka_vfs import workspace_mirror as mirror_api

    from iruka_vfs.mirror.mutation import release_workspace_lock, renew_workspace_lock

    store = get_workspace_state_store()
    resolved_ref = workspace_ref or store.workspace_ref(mirror=mirror)
    session_maker = _checkpoint_session_maker_for(resolved_ref.scope_key)
    if session_maker is None:
        return False
    transaction = _load_checkpoint_transaction_context(
        store, mirror=mirror, workspace_ref=resolved_ref, only_if_due=only_if_due
    )
    if transaction is None:
        return True
    mirror = transaction["mirror"]
    lock = transaction["lock"]
    # The lock is held from here on, so the mirror just loaded stays the stored one:
    # let the reads below reuse it instead of fetching the workspace again.
    pin = getattr(store, "pin_mirror", None)
    pin_token = pin(resolved_ref, mirror) if pin is not None else None
    try:
        with mirror.lock:
            snapshot = _snapshot_dirty_batch_locked(mirror)
            dirty_ids = list(snapshot["dirty_ids"])
            if not dirty_ids and not bool(snapshot["session_dirty"]) and not bool(snapshot["metadata_dirty"]):
                store.clear_workspace_dirty(resolved_ref)
                return True

        db = session_maker()
        try:
            _apply_db_lock_timeout(db)
            repositories = resolve_vfs_repositories()
            missing_since = (store.get_error_payload(resolved_ref) or {}).get("setup_missing_since")
            rows_state = _restore_missing_rows(db, repositories, store, mirror, missing_since=missing_since)
            remapped_ids: list[tuple[int, int]] = []
            pending_payloads = [dict(item) for item in list(snapshot["dirty_payloads"])]
            while pending_payloads:
                next_round: list[dict[str, object]] = []
                progress_made = False
                for payload in pending_payloads:
                    parent_id = payload["parent_id"]
                    if parent_id is not None and int(parent_id) < 0:
                        remapped_parent_id = next(
                            (real_id for temp_id, real_id in remapped_ids if int(temp_id) == int(parent_id)),
                            None,
                        )
                        if remapped_parent_id is None:
                            next_round.append(payload)
                            continue
                        payload["parent_id"] = remapped_parent_id

                    progress_made = True
                    node_id = int(payload["node_id"])
                    if node_id > 0:
                        repositories.node.update_node_content(
                            db,
                            node_id=node_id,
                            tenant_key=str(snapshot["tenant_key"]),
                            parent_id=payload["parent_id"],
                            name=payload["name"],
                            node_type=payload["node_type"],
                            content_text=payload["content_text"],
                            version_no=payload["version_no"],
                        )
                        cache_metric_inc("flush_ok")
                        continue

                    row = repositories.node.create_node(
                        db,
                        tenant_key=str(snapshot["tenant_key"]),
                        workspace_id=int(snapshot["workspace_id"]),
                        parent_id=payload["parent_id"],
                        name=payload["name"],
                        node_type=payload["node_type"],
                        content_text=payload["content_text"],
                        version_no=payload["version_no"],
                    )
                    remapped_ids.append((node_id, int(row.id)))
                    cache_metric_inc("flush_ok")
                if not progress_made:
                    raise ValueError("flush could not remap temporary parent ids")
                pending_payloads = next_round

            if bool(snapshot["session_dirty"]):
                repositories.session.update_session_cwd(
                    db,
                    session_id=int(mirror.session_id),
                    tenant_key=str(snapshot["tenant_key"]),
                    cwd_node_id=int(snapshot["cwd_node_id"]),
                )
            if bool(snapshot["metadata_dirty"]):
                repositories.workspace.update_workspace_metadata(
                    db,
                    workspace_id=int(snapshot["workspace_id"]),
                    tenant_key=str(snapshot["tenant_key"]),
                    metadata_json=dict(snapshot["workspace_metadata"]),
                )
            db.commit()
        except Exception as exc:
            db.rollback()
            cache_metric_inc("flush_error")
            blocked_since = None
            setup_missing_since = None
            previous = store.get_error_payload(resolved_ref) or {}
            if isinstance(exc, SetupNotCommitted):
                # Not a fault of the workspace either: retried like a blocked checkpoint.
                first_time = not previous.get("setup_missing_since")
                setup_missing_since = previous.get("setup_missing_since") or time.time()
                blocked_since = previous.get("blocked_since") or setup_missing_since
                # Retried every second or so until the commit arrives: say it once.
                logger.log(logging.WARNING if first_time else logging.DEBUG, "checkpoint postponed: %s", exc)
            elif _blocked_by_open_transaction(exc):
                setup_missing_since = previous.get("setup_missing_since")
                blocked_since = previous.get("blocked_since") or time.time()
                logger.warning(
                    "checkpoint postponed: rows of workspace %s (tenant %s) are locked by, or not yet "
                    "committed by, another transaction. Commit the request session after ensure() "
                    "and before long-running work.",
                    resolved_ref.workspace_id,
                    resolved_ref.tenant_key,
                )
            store.set_error_payload(
                resolved_ref,
                {
                    "workspace_id": int(snapshot["workspace_id"]) if "snapshot" in locals() else None,
                    "tenant_key": str(snapshot["tenant_key"]) if "snapshot" in locals() else None,
                    "ts": utc_now().isoformat(),
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                    "traceback": traceback.format_exc(limit=20),
                    **({"blocked_since": blocked_since} if blocked_since is not None else {}),
                    **({"setup_missing_since": setup_missing_since} if setup_missing_since is not None else {}),
                    # Written while the workspace lock is still held: a worker that was
                    # waiting for the lock sees it and does not try again back to back.
                    "retry_not_before": time.time()
                    + (
                        _blocked_retry_delay_seconds({"blocked_since": blocked_since})
                        or max(VFS_CHECKPOINT_RETRY_BASE_SECONDS, 0.01)
                    ),
                },
            )
            return False
        try:
            # The database work above may have outlasted the lock. Take it again before
            # touching the mirror; whatever changed meanwhile is picked up by the reload
            # below, and only nodes that still match what was written lose their dirty mark.
            if not renew_workspace_lock(lock):
                logger.warning(
                    "workspace lock expired during checkpoint, re-acquiring: workspace_id=%s tenant_id=%s",
                    resolved_ref.workspace_id,
                    resolved_ref.tenant_key,
                )
                if not lock.acquire(blocking=True):
                    raise TimeoutError(f"failed to re-acquire workspace lock: {resolved_ref.workspace_id}")
                if pin_token is not None:
                    store.invalidate_pinned_mirror(resolved_ref)  # someone else may have written
            current = store.load_workspace_mirror(resolved_ref)
            if not current:
                store.clear_workspace_dirty(resolved_ref)
                store.clear_error_payload(resolved_ref)
                return True
            with current.lock:
                _confirm_flushed_snapshot_locked(current, snapshot=snapshot, remapped_ids=remapped_ids)
                if rows_state:
                    current.bootstrap_owner = ""  # its rows are in the database for good
                mirror_api.set_workspace_mirror(current)
                store.clear_error_payload(resolved_ref)
                _clear_checkpoint_failure_state(resolved_ref)
        finally:
            db.close()
    finally:
        if pin_token is not None:
            store.unpin_mirror(pin_token)
        release_workspace_lock(lock, resolved_ref.workspace_id)
    return True


def _load_checkpoint_transaction_context(
    store, *, mirror: WorkspaceMirror | None, workspace_ref, only_if_due: bool = False
):
    # The copy read before the lock is thrown away below, so do not read one at all.
    lock = store.workspace_lock(mirror=mirror, workspace_ref=workspace_ref)
    if not lock.acquire(blocking=True):
        return None
    if only_if_due:
        # While this worker waited for the lock, another one may have tried, failed and
        # backed off. Trying again at once would hold the lock for another database wait,
        # back to back with the first, and starve the requests waiting for the workspace.
        due_at = store.get_checkpoint_due_at(workspace_ref)
        not_before = (store.get_error_payload(workspace_ref) or {}).get("retry_not_before")
        latest = max(float(due_at or 0.0), float(not_before or 0.0))
        if latest - time.time() > 0.05:
            try:
                lock.release()
            except Exception:
                pass
            raise CheckpointNotDue(str(workspace_ref.workspace_id))
    invalidate = getattr(store, "invalidate_pinned_mirror", None)
    if invalidate is not None:
        invalidate(workspace_ref)  # a read snapshot taken before the lock may be out of date
    current = store.load_workspace_mirror(workspace_ref)
    if not current:
        try:
            lock.release()
        except Exception:
            pass
        store.clear_workspace_dirty(workspace_ref)
        return None
    return {"mirror": current, "lock": lock}
