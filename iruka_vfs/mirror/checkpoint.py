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
    VFS_ROOT,
    MEMORY_CACHE_FLUSH_BATCH,
    MEMORY_CACHE_FLUSH_INTERVAL_SECONDS,
    VFS_CHECKPOINT_DEBOUNCE_SECONDS,
    VFS_CHECKPOINT_MAX_FAILURES,
    VFS_CHECKPOINT_RETRY_BASE_SECONDS,
    VFS_CHECKPOINT_RETRY_MAX_SECONDS,
)
from iruka_vfs.dependency_resolution import resolve_vfs_repositories
from iruka_vfs.errors import WorkspaceRowsMissing
from iruka_vfs.limits import shorten_for_log
from iruka_vfs.mirror.receipt import CheckpointReceipt
from iruka_vfs.models import WorkspaceMirror
from iruka_vfs.service_ops.state import get_workspace_state_store
from iruka_vfs import runtime_state
from iruka_vfs.timeutil import utc_now


def mirror_has_dirty_state(mirror: WorkspaceMirror) -> bool:
    return bool(
        mirror.dirty_content_node_ids
        or mirror.dirty_structure_node_ids
        or getattr(mirror, "deleted_node_ids", None)
        or mirror.pending_checkpoint_id
        or mirror.background_id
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


@contextmanager
def _try_checkpoint_status_lock(store, ref):
    """A failure observed outside the lock may have been resolved already."""
    from iruka_vfs.mirror.mutation import _drop_stale_copy, mark_workspace_lock_held, release_workspace_lock

    lock = store.workspace_lock(workspace_ref=ref)
    if not lock.acquire(blocking=False):
        yield False
        return
    try:
        with mark_workspace_lock_held(ref, lock):
            _drop_stale_copy(store, ref)
            yield True
    finally:
        release_workspace_lock(lock, ref.workspace_id)


def _record_checkpoint_failure(workspace_ref, *, reason: str, error_payload: dict[str, object]) -> tuple[bool, int]:
    store = get_workspace_state_store()
    with _try_checkpoint_status_lock(store, workspace_ref) as acquired:
        if not acquired:
            return False, 1  # Try again after the base delay, without charging this attempt.
        if _workspace_is_clean(store, workspace_ref):
            # A later owner saved it before this worker could report failure.
            store.clear_error_payload(workspace_ref)
            _clear_checkpoint_failure_state(workspace_ref)
            return False, 0
        return _record_failure_locked(store, workspace_ref, reason, error_payload)


def _record_failure_locked(store, workspace_ref, reason: str, error_payload: dict[str, object]) -> tuple[bool, int]:
    failure_count = store.increment_retry_count(workspace_ref)
    max_failures = max(int(VFS_CHECKPOINT_MAX_FAILURES), 1)
    error_summary = shorten_for_log(
        str(error_payload.get("error_message") or error_payload.get("error") or error_payload.get("error_type") or "")
    )
    if failure_count < max_failures:
        logger.warning(
            "workspace checkpoint failed, will retry: workspace_id=%s tenant_id=%s reason=%s failures=%s/%s error=%s",
            workspace_ref.workspace_id,
            workspace_ref.tenant_key,
            reason,
            failure_count,
            max_failures,
            error_summary,
        )
        return False, failure_count

    payload = {
        "workspace_id": int(workspace_ref.workspace_id),
        "tenant_key": str(workspace_ref.tenant_key),
        "scope_key": str(workspace_ref.scope_key),
        "failure_count": failure_count,
        "reason": reason,
        "last_failure": error_payload,
        "ts": utc_now().isoformat(),
        "retried_at": time.time(),  # the automatic retry counts its interval from here
    }
    publish = getattr(store, "publish_dead_letter", None)
    if publish is not None:
        publish(workspace_ref, payload)
    else:
        store.add_dead_letter(workspace_ref)
        store.set_dead_letter_payload(workspace_ref, payload)
    logger.error(
        "workspace checkpoint dead-lettered: workspace_id=%s tenant_id=%s reason=%s failures=%s error=%s; "
        "save unconfirmed, retry workspace.flush() to reconcile the live mirror",
        workspace_ref.workspace_id,
        workspace_ref.tenant_key,
        reason,
        failure_count,
        error_summary,
    )
    return True, failure_count


def _blocked_retry_delay_seconds(error_payload: dict[str, object] | None) -> float | None:
    """Delay before retrying a checkpoint that another open transaction blocked, or None.

    A request that holds a lock on one of the rows is not a fault of the workspace: it
    clears as soon as that request commits. Such failures are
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
    mirror = store.get_workspace_mirror(workspace_id, tenant_key=tenant_key, scope_key=scope_key)
    if mirror is None:
        return None
    return store.workspace_ref(mirror=mirror)


def _dirty_ancestor_counts(mirror: WorkspaceMirror, structure: set[int]) -> dict[int, int]:
    """Count pending moves and inserts above each changed path in the final tree."""
    counts: dict[int, int] = {}
    for node_id in structure:
        chain = []
        while node_id not in counts:
            node = mirror.nodes[node_id]
            if node.parent_id is None:
                counts[node_id] = 0
                break
            chain.append(node_id)
            if len(chain) > len(mirror.nodes):
                raise ValueError("cycle in workspace directory tree")
            node_id = int(node.parent_id)
        for child in reversed(chain):
            counts[child] = counts[node_id] + int(node_id in structure)
            node_id = child
    return counts


def _snapshot_dirty_batch_locked(mirror: WorkspaceMirror, *, include_all: bool = False) -> dict[str, object]:
    structure = {int(node_id) for node_id in mirror.dirty_structure_node_ids}
    content = {int(node_id) for node_id in mirror.dirty_content_node_ids}
    # Parents must be saved before their descendants, including moves of existing
    # directories. Moving x under its former child y before moving y out of x
    # would leave a cycle in the database between batches.
    all_dirty = structure | content
    ancestors = _dirty_ancestor_counts(mirror, structure)
    dirty_ids = sorted(
        all_dirty,
        key=lambda node_id: (node_id not in structure, ancestors.get(node_id, 0), node_id),
    )
    if not include_all:
        dirty_ids = dirty_ids[:max(1, MEMORY_CACHE_FLUSH_BATCH)]
    # Rows are deleted only in a pass that also writes every pending change: a file moved
    # out of a directory still points at it in the database until its own row is written,
    # and deleting the directory before that would fail on the foreign key (or take the
    # file with it).
    deleted_ids = (
        [int(node_id) for node_id in mirror.deleted_node_ids] if len(dirty_ids) == len(all_dirty) else []
    )
    home_id = mirror.path_to_id.get(VFS_ROOT)
    dirty_payloads: list[dict[str, object]] = []
    for node_id in dirty_ids:
        node = mirror.nodes.get(node_id)
        if node is None:
            raise ValueError(f"incomplete workspace snapshot: missing dirty node {node_id}")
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
        "dirty_ids": dirty_ids,
        "dirty_payloads": dirty_payloads,
        "deleted_ids": deleted_ids,
        "home_node_id": int(home_id if home_id is not None else mirror.root_id),
        "cwd_exists": int(mirror.cwd_node_id) in mirror.nodes,
        "session_dirty": bool(mirror.dirty_session),
        "metadata_dirty": bool(mirror.dirty_workspace_metadata),
        "cwd_node_id": int(mirror.cwd_node_id),
        "workspace_metadata": dict(mirror.workspace_metadata),
        "tenant_key": str(mirror.tenant_key),
        "workspace_id": int(mirror.workspace_id),
    }


def _stage_reused_paths(db, repository, mirror: WorkspaceMirror) -> bool:
    """Stage name collisions only for repositories with immediate path constraints."""
    stage = getattr(repository, "stage_reused_paths", None)
    if stage is None or not mirror.dirty_structure_node_ids:
        return False
    structure = mirror.dirty_structure_node_ids
    vacating_ids = {node_id for node_id in structure if node_id > 0}
    vacating_ids.update(mirror.deleted_node_ids)
    if not vacating_ids:
        return False  # only new nodes
    destinations = {}
    for node_id in structure:
        node = mirror.nodes.get(node_id)
        if node is not None and node.parent_id is not None and node.parent_id > 0:
            destinations[(int(node.parent_id), str(node.name))] = node_id
    if not destinations:
        return False  # a new parent has no pre-existing children
    return stage(
        db, tenant_key=mirror.tenant_key, workspace_id=mirror.workspace_id,
        vacating_ids=vacating_ids, destinations=destinations,
    )


def _lock_checkpoint_session(db, repositories, mirror):
    tenant_key = str(mirror.tenant_key)
    workspace_id = int(mirror.workspace_id)
    lock_session = getattr(repositories.session, "lock_checkpoint_session", None)
    if lock_session is None:
        if mirror.pending_checkpoint_id:
            raise RuntimeError("this session repository cannot recover a pending checkpoint")
        session = repositories.session.get_active_session(db, workspace_id, tenant_key)
        payload = None
    else:
        session, payload = lock_session(db, workspace_id, tenant_key)
    if session is not None and int(session.id) == int(mirror.session_id):
        receipt = CheckpointReceipt.matching(mirror.pending_checkpoint_id, payload)
        if receipt is None and mirror.checkpoint_baseline_known and lock_session is not None:
            # A restored dirty backup can have an intact tree and queue but
            # predate a later successful checkpoint. Never replay it over SQL.
            latest_id = payload["id"] if payload is not None else None
            if latest_id != mirror.committed_checkpoint_id:
                raise RuntimeError(
                    f"workspace {workspace_id} has a stale checkpoint baseline. "
                    "Copy pending edits before calling refresh() to reload the committed tree"
                )
        return session, receipt
    if session is not None or repositories.node.get_root(db, workspace_id, tenant_key) is not None:
        raise WorkspaceRowsMissing(f"workspace {workspace_id} is missing its active session {mirror.session_id}")
    raise WorkspaceRowsMissing(
        f"workspace {workspace_id} (tenant {tenant_key}) has a live mirror but neither its shell session "
        "nor its root directory is in the database. Its changes cannot be saved. "
        "Copy any unsaved files before rebuilding the workspace"
    )


def _require_checkpoint_nodes(db, repository, mirror, snapshot) -> None:
    require = getattr(repository, "require_workspace_nodes", None)
    if require is None:
        return
    ids = {mirror.root_id}
    for payload in snapshot["dirty_payloads"]:
        ids.update(key for key in (payload["node_id"], payload["parent_id"]) if key and key > 0)
    if snapshot["session_dirty"] or snapshot["deleted_ids"]:
        ids.add(snapshot["home_node_id"])
        if snapshot["cwd_exists"] and snapshot["cwd_node_id"] > 0:
            ids.add(snapshot["cwd_node_id"])
    require(db, tenant_key=mirror.tenant_key, workspace_id=mirror.workspace_id, node_ids=ids)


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
    from iruka_vfs.mirror.durability import synchronous_writes

    # A handle-only flush still needs the right database to check for
    # background writes. Register the binding without starting a sync worker.
    makers = runtime_state.workspace_checkpoint_session_makers
    if runtime_state.workspace_checkpoint_worker_started and (not scope_key or scope_key in makers):
        return
    with runtime_state.redis_client_lock:
        if scope_key and scope_key not in makers:
            makers[str(scope_key)] = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)
        if synchronous_writes() or runtime_state.workspace_checkpoint_worker_started:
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
    if runtime_state.workspace_checkpoint_session_maker is None:
        return
    if generation is None:
        generation = runtime_state.worker_generation

    def superseded() -> bool:
        return runtime_state.worker_generation != generation or runtime_state.checkpoint_exiting.is_set()

    store = get_workspace_state_store()
    next_orphan_check = 0.0
    while not superseded():
        try:
            if time.time() >= next_orphan_check:
                next_orphan_check = time.time() + min(
                    _requeue_orphaned_checkpoints(store), _retry_dead_letters(store, superseded)
                )
            workspace_ref = store.pop_checkpoint(timeout_seconds=max(int(MEMORY_CACHE_FLUSH_INTERVAL_SECONDS), 1))
            if not workspace_ref:
                continue
            with _announced_work():
                if superseded():
                    # Reconfigured, or exiting: hand the entry back untouched.
                    store.requeue_checkpoint(workspace_ref)
                    return
                _process_checkpoint_entry(store, workspace_ref)
        except Exception:
            # The store can disappear after a pop, even while recording
            # the failure. The dirty set survives a lost queue entry.
            if superseded():
                return
            logger.exception("checkpoint worker could not reach the queue or record a failure, retrying")
            runtime_state.checkpoint_exiting.wait(1.0)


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


def _claim_dead_letter_retry(store, ref, interval: float) -> bool:
    """A list entry can be stale: a successful flush may have removed it."""
    with _try_checkpoint_status_lock(store, ref) as acquired:
        if not acquired:
            return False
        payload = store.get_dead_letter_payload(ref)
        now = time.time()
        if not payload or now - float(payload.get("retried_at") or 0.0) < interval:
            return False
        if _workspace_is_clean(store, ref):
            _clear_checkpoint_failure_state(ref)
            return False
        store.set_dead_letter_payload(ref, {
            **payload, "retried_at": now, "auto_retries": int(payload.get("auto_retries") or 0) + 1,
        })
        return True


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
            if not _claim_dead_letter_retry(store, workspace_ref, interval):
                continue
            with _announced_work():
                if superseded():
                    return interval
                ok, has_more_dirty = run_checkpoint_cycle(workspace_ref)
                while ok and has_more_dirty and not superseded():
                    ok, has_more_dirty = run_checkpoint_cycle(workspace_ref)
            if ok and not has_more_dirty:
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
        if not failure_count:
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
        _cache_metric_inc("checkpoint_orphan_requeue", requeued)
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
    if not failure_count:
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
    """PostgreSQL: a row-lock wait that timed out (55P03)."""
    return str(getattr(getattr(exc, "orig", None), "sqlstate", "") or "") == "55P03"


def _write_checkpoint_batch(db, repositories, mirror, snapshot) -> CheckpointReceipt:
    """Apply a dependency-ordered snapshot without committing the transaction."""
    _require_checkpoint_nodes(db, repositories.node, mirror, snapshot)
    remap: dict[int, int] = {}
    pending_deletes = set(mirror.deleted_node_ids)
    for payload in snapshot["dirty_payloads"]:
        # The snapshot orders structural changes by the number of dirty
        # ancestors. A missing parent here would make this batch incomplete.
        parent_id = payload["parent_id"]
        if parent_id is not None and parent_id < 0:
            if parent_id not in remap:
                raise ValueError(f"checkpoint is missing temporary parent {parent_id}")
            parent_id = remap[parent_id]
        node_id = payload["node_id"]
        fields = dict(
            tenant_key=snapshot["tenant_key"],
            parent_id=parent_id,
            name=payload["name"],
            node_type=payload["node_type"],
            content_text=payload["content_text"],
            version_no=payload["version_no"],
        )
        if node_id > 0:
            updated = repositories.node.update_node_content(db, node_id=node_id, **fields)
            if updated is False:
                raise WorkspaceRowsMissing(f"workspace {mirror.workspace_id} is missing node {node_id}")
            continue

        row = repositories.node.create_node(db, workspace_id=snapshot["workspace_id"], **fields)
        # SQLite can reuse the id of a row removed outside the VFS.
        # Never let a later update or deletion mistake this insert
        # for the missing row, even if it is in a different batch.
        real_id = int(row.id)
        if real_id in mirror.nodes or real_id in pending_deletes:
            raise WorkspaceRowsMissing(
                f"workspace {mirror.workspace_id} is missing node {real_id}; its id was reused"
            )
        remap[node_id] = real_id

    deleted_ids = list(snapshot["deleted_ids"])
    # The session row may only name a directory that has a row: one made in this
    # pass under its new id, and /workspace in place of one that is being deleted
    # or is not written yet.
    cwd_node_id = int(snapshot["cwd_node_id"])
    cwd_node_id = remap.get(cwd_node_id, cwd_node_id)
    cwd_is_saved = cwd_node_id > 0 and bool(snapshot["cwd_exists"])
    if bool(snapshot["session_dirty"]) or deleted_ids:
        updated = repositories.session.update_session_cwd(
            db,
            session_id=int(mirror.session_id),
            tenant_key=str(snapshot["tenant_key"]),
            cwd_node_id=cwd_node_id if cwd_is_saved else int(snapshot["home_node_id"]),
        )
        if updated is False:
            raise WorkspaceRowsMissing(f"workspace {mirror.workspace_id} is missing session {mirror.session_id}")
        if cwd_node_id < 0 and bool(snapshot["cwd_exists"]):
            snapshot["session_dirty"] = False  # written again once the directory has a row
    if deleted_ids:
        from iruka_vfs.runtime.filesystem import delete_repository_nodes

        db.flush()  # the updates above first: they move rows out of what is deleted
        delete_repository_nodes(
            db,
            repositories.node,
            tenant_key=str(snapshot["tenant_key"]),
            workspace_id=int(snapshot["workspace_id"]),
            node_ids=deleted_ids,
        )
    if bool(snapshot["metadata_dirty"]):
        updated = repositories.workspace.update_workspace_metadata(
            db,
            workspace_id=int(snapshot["workspace_id"]),
            tenant_key=str(snapshot["tenant_key"]),
            metadata_json=dict(snapshot["workspace_metadata"]),
        )
        if updated is False:
            raise WorkspaceRowsMissing(f"workspace {mirror.workspace_id} is missing its metadata row")
    return CheckpointReceipt.for_batch(snapshot, remap)


def _commit_or_recover(db, mirror, lock) -> CheckpointReceipt:
    from iruka_vfs import workspace_mirror as mirror_api
    from iruka_vfs.mirror.durability import durable_background
    from iruka_vfs.mirror.background import advance_checkpoint, check_base, generation
    from iruka_vfs.mirror.mutation import _renew_before_write

    _apply_db_lock_timeout(db)
    repositories = resolve_vfs_repositories()
    session, receipt = _lock_checkpoint_session(db, repositories, mirror)
    if receipt is not None:
        if durable_background() and generation(session) not in (None, mirror.background_id):
            raise WorkspaceRowsMissing("a newer background write superseded this checkpoint")
        # The earlier transaction committed. Its new rows must be reconciled
        # before examining paths or selecting another batch of temporary ids.
        require = getattr(repositories.node, "require_workspace_nodes", None)
        if require is not None:
            ids = {receipt.remap.get(key, key) for key in receipt.written}
            require(db, tenant_key=mirror.tenant_key, workspace_id=mirror.workspace_id,
                    node_ids=ids | {mirror.root_id})
        logger.info("recovering committed checkpoint for workspace %s", mirror.workspace_id)
        return receipt

    # A previous attempt with no matching receipt rolled back. Recompute
    # this batch from the latest live state, which can include later edits.
    if durable_background():
        check_base(session, mirror)
    elif mirror.background_id:
        raise RuntimeError("pending SQL background work requires its original persistence profile")
    with mirror.lock:
        # Immediate path constraints can force interdependent moves, inserts
        # and deletes to finish together. Never commit a staged name.
        include_all = _stage_reused_paths(db, repositories.node, mirror)
        snapshot = _snapshot_dirty_batch_locked(mirror, include_all=include_all)
    receipt = _write_checkpoint_batch(db, repositories, mirror, snapshot)
    if getattr(repositories.session, "lock_checkpoint_session", None) is not None:
        payload = receipt.payload()
        if durable_background():
            total = advance_checkpoint(db, session, mirror, receipt)
            if total is not None:
                payload["history_chars"] = total
        repositories.session.save_checkpoint_receipt(db, session, payload)
        db.flush()
        # Publish only the intent before COMMIT. A worker that disappears
        # after this point leaves enough information to decide the outcome.
        _renew_before_write(lock, mirror.workspace_id)
        with mirror.lock:
            mirror.pending_checkpoint_id = receipt.id
            mirror_api.set_workspace_metadata(mirror)
        _renew_before_write(lock, mirror.workspace_id)
    db.commit()
    return receipt


def _report_checkpoint_error(store, resolved_ref, exc) -> None:
    from iruka_vfs.cache.ops import cache_metric_inc

    cache_metric_inc("flush_error")
    blocked_since = None
    previous = store.get_error_payload(resolved_ref) or {}
    if _blocked_by_open_transaction(exc):
        blocked_since = previous.get("blocked_since") or time.time()
        logger.warning(
            "checkpoint postponed: a row of workspace %s (tenant %s) is locked by another "
            "transaction, most likely a request that changed the workspace row and has not "
            "committed yet.",
            resolved_ref.workspace_id,
            resolved_ref.tenant_key,
        )
    elif isinstance(exc, WorkspaceRowsMissing):
        logger.error("checkpoint failed: %s", exc)
    store.set_error_payload(
        resolved_ref,
        {
            "workspace_id": resolved_ref.workspace_id,
            "tenant_key": resolved_ref.tenant_key,
            "ts": utc_now().isoformat(),
            "error_type": type(exc).__name__,
            "error_message": str(exc),
            "traceback": traceback.format_exc(limit=20),
            **({"blocked_since": blocked_since} if blocked_since is not None else {}),
            # Written while the workspace lock is still held: a worker that was
            # waiting for the lock sees it and does not try again back to back.
            "retry_not_before": time.time()
            + (
                _blocked_retry_delay_seconds({"blocked_since": blocked_since})
                or max(VFS_CHECKPOINT_RETRY_BASE_SECONDS, 0.01)
            ),
        },
    )


def flush_workspace_mirror(mirror: WorkspaceMirror | None, *, workspace_ref=None, only_if_due: bool = False) -> bool:
    from iruka_vfs import workspace_mirror as mirror_api
    from iruka_vfs.cache.ops import cache_metric_inc
    from iruka_vfs.mirror.durability import synchronous_writes
    from iruka_vfs.mirror.mutation import (
        _drop_stale_copy, mark_workspace_lock_held, release_workspace_lock, renew_workspace_lock,
    )

    if synchronous_writes():
        return False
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
    mirror, lock = transaction["mirror"], transaction["lock"]
    try:
        with mark_workspace_lock_held(resolved_ref, lock, mirror):
            if not mirror_has_dirty_state(mirror):
                store.clear_workspace_dirty(resolved_ref)
                return True
            db = session_maker()
            try:
                pending_id = mirror.pending_checkpoint_id
                receipt = _commit_or_recover(db, mirror, lock)
            except Exception as exc:
                db.rollback()
                _drop_stale_copy(store, resolved_ref)
                _report_checkpoint_error(store, resolved_ref, exc)
                return False
            finally:
                db.close()

            # Never apply an old mapping to a replacement mirror. A later
            # owner will recover the receipt if this lease expired in COMMIT.
            if not renew_workspace_lock(lock):
                logger.warning("checkpoint lost its lease before confirmation: workspace_id=%s", mirror.workspace_id)
                _drop_stale_copy(store, resolved_ref)
                return False
            with mirror.lock:
                receipt.confirm_locked(mirror)
                mirror_api.set_workspace_mirror(mirror)
                store.clear_error_payload(resolved_ref)
                if not mirror_has_dirty_state(mirror):
                    _clear_checkpoint_failure_state(resolved_ref)
            cache_metric_inc("flush_ok", len(receipt.written))
            if pending_id == receipt.id:
                cache_metric_inc("checkpoint_recovered")
            return True
    except BaseException:
        # In particular, never let a failed Redis EXEC leave a surrounding
        # read snapshot looking clean when confirmation did not reach Redis.
        _drop_stale_copy(store, resolved_ref)
        raise
    finally:
        release_workspace_lock(lock, resolved_ref.workspace_id)


def _load_checkpoint_transaction_context(
    store, *, mirror: WorkspaceMirror | None, workspace_ref, only_if_due: bool = False
):
    from iruka_vfs.mirror.mutation import _drop_stale_copy, release_workspace_lock

    lock = store.workspace_lock(mirror=mirror, workspace_ref=workspace_ref)
    if not lock.acquire(blocking=True):
        raise TimeoutError(f"failed to acquire workspace lock: {workspace_ref.workspace_id}")
    try:
        if only_if_due:
            # Another worker may have backed off while we waited for the lock.
            due_at = store.get_checkpoint_due_at(workspace_ref)
            not_before = (store.get_error_payload(workspace_ref) or {}).get("retry_not_before")
            latest = max(float(due_at or 0.0), float(not_before or 0.0))
            if latest - time.time() > 0.05:
                raise CheckpointNotDue(str(workspace_ref.workspace_id))
        _drop_stale_copy(store, workspace_ref)
        current = store.load_workspace_mirror(workspace_ref)
        if current is not None:
            return {"mirror": current, "lock": lock}
        store.clear_workspace_dirty(workspace_ref)
    except BaseException:
        release_workspace_lock(lock, workspace_ref.workspace_id)
        raise
    release_workspace_lock(lock, workspace_ref.workspace_id)
    return None
