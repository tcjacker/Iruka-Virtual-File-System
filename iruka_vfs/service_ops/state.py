from __future__ import annotations

import logging
import queue
import sys
import threading
import time
from collections import deque
from types import SimpleNamespace
from typing import Any

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from iruka_vfs.constants import ASYNC_COMMAND_LOGGING
from iruka_vfs.dependency_resolution import resolve_workspace_state_backend
from iruka_vfs.dependencies import get_vfs_dependencies
from iruka_vfs.runtime_seed import WorkspaceSeed
from iruka_vfs import runtime_state
from iruka_vfs.workspace_state_store import (
    LocalMemoryStateStore,
    RedisWorkspaceStateStore,
    _LocalCheckpointState,
)

logger = logging.getLogger(__name__)

_workspace_cache_lock = threading.Lock()
_workspace_cache: dict[tuple[str, int], dict[str, Any]] = {}

_log_lock = threading.Lock()
_log_engine: Engine | None = None
_log_session_maker: sessionmaker | None = None
# One per database scope, so a command log goes to the database its workspace lives in.
_log_session_makers: dict[str, sessionmaker] = {}
_log_queue: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=5000)
_log_worker_started = False
_log_worker_generation = -1
_LOG_WORKER_POLL_SECONDS = 1.0
_LOG_WAITING_MAX = 2000
_ephemeral_command_lock = threading.Lock()
_ephemeral_command_id = 1_000_000_000
_ephemeral_patch_lock = threading.Lock()
_ephemeral_patch_id = 2_000_000_000
_redis_client_lock = threading.Lock()
_redis_client: Any | None = None


def get_cached_workspace_state(scope_key: str, workspace_id: int) -> dict[str, Any] | None:
    with _workspace_cache_lock:
        item = _workspace_cache.get((scope_key, workspace_id))
        if not item:
            return None
        return dict(item)


def set_cached_workspace_state(scope_key: str, workspace_id: int, payload: dict[str, Any]) -> None:
    with _workspace_cache_lock:
        _workspace_cache[(scope_key, workspace_id)] = dict(payload)


def clear_cached_workspace_state(scope_key: str, workspace_id: int) -> None:
    with _workspace_cache_lock:
        _workspace_cache.pop((scope_key, workspace_id), None)


def register_runtime_seed(workspace_id: int, tenant_key: str, workspace_seed: WorkspaceSeed) -> None:
    with runtime_state.runtime_seed_lock:
        runtime_state.runtime_seeds[(tenant_key, int(workspace_id))] = workspace_seed


def get_registered_runtime_seed(workspace_id: int, tenant_key: str) -> WorkspaceSeed | None:
    with runtime_state.runtime_seed_lock:
        return runtime_state.runtime_seeds.get((tenant_key, int(workspace_id)))


def _log_worker_current() -> bool:
    return _log_worker_started and _log_worker_generation == runtime_state.worker_generation


def ensure_async_log_worker(engine: Engine, repositories, scope_key: str | None = None) -> None:
    global _log_engine, _log_session_maker, _log_worker_started, _log_worker_generation, _log_queue
    if not ASYNC_COMMAND_LOGGING:
        return
    if _log_worker_current() and (not scope_key or scope_key in _log_session_makers):
        return
    with _log_lock:
        if not _log_worker_current():
            # First start, or dependencies were configured again. The previous worker wrote
            # through the previous repositories: give this one a queue of its own, and the
            # old one stops once it has emptied the queue it was started with.
            _log_session_makers.clear()
            _log_queue = queue.Queue(maxsize=5000)
            _log_engine = engine
            _log_session_maker = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)
            _log_worker_generation = runtime_state.worker_generation
            worker = threading.Thread(
                target=_virtual_command_log_worker,
                args=(repositories, _log_worker_generation, _log_queue, _log_session_maker),
                name="vfs-command-log-worker",
                daemon=True,
            )
            worker.start()
            _log_worker_started = True
        if scope_key and scope_key not in _log_session_makers:
            _log_session_makers[str(scope_key)] = sessionmaker(
                bind=engine, autoflush=False, autocommit=False, class_=Session
            )


def enqueue_virtual_command_log(payload: dict[str, Any], scope_key: str | None = None) -> None:
    if not ASYNC_COMMAND_LOGGING or not _log_worker_current():
        return
    try:
        _log_queue.put_nowait((str(scope_key or ""), payload))
    except queue.Full:
        return


def _session_not_visible(exc: BaseException) -> bool:
    """PostgreSQL 23503: the shell session a log row points at is not in the database (yet)."""
    return str(getattr(getattr(exc, "orig", None), "sqlstate", "") or "") == "23503"


def _insert_command_logs(repositories, session_maker, payloads: list[dict[str, Any]]) -> BaseException | None:
    db = session_maker()
    try:
        repositories.command_log.bulk_insert_command_logs(db, payloads)
        return None
    except Exception as exc:
        db.rollback()
        return exc
    finally:
        db.close()


def _write_command_logs(repositories, session_maker, payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Insert the logs; return the ones whose shell session is not in the database yet.

    The session row is created by the request that set the workspace up. Commands run
    before that request commits are logged against a row no other connection can see, and
    the insert fails on the foreign key. Those logs are kept and tried again; one failing
    session must not take the logs of the others in the batch with it, so after such a
    failure each session is written on its own.
    """
    exc = _insert_command_logs(repositories, session_maker, payloads)
    if exc is None:
        return []
    if not _session_not_visible(exc):
        logger.warning("dropped %s command log(s): %s: %s", len(payloads), type(exc).__name__, str(exc)[:300])
        return []
    by_session: dict[Any, list[dict[str, Any]]] = {}
    for payload in payloads:
        by_session.setdefault(payload.get("session_id"), []).append(payload)
    if len(by_session) == 1:
        return payloads
    waiting: list[dict[str, Any]] = []
    for group in by_session.values():
        exc = _insert_command_logs(repositories, session_maker, group)
        if exc is None:
            continue
        if _session_not_visible(exc):
            waiting.extend(group)
        else:
            logger.warning("dropped %s command log(s): %s: %s", len(group), type(exc).__name__, str(exc)[:300])
    return waiting


def _virtual_command_log_worker(repositories, generation: int, log_queue, default_session_maker) -> None:
    from iruka_vfs import constants

    # (first failure, scope, payload) of logs waiting for their session row to be committed.
    waiting: deque[tuple[float, str, dict[str, Any]]] = deque()

    def retired() -> bool:
        return runtime_state.worker_generation != generation or log_queue is not _log_queue

    def write(entries: list[tuple[float, str, dict[str, Any]]]) -> None:
        is_retired = retired()
        by_scope: dict[str, list[tuple[float, dict[str, Any]]]] = {}
        for first_failed, scope_key, payload in entries:
            by_scope.setdefault(scope_key, []).append((first_failed, payload))
        keep_seconds = float(constants.VFS_COMMAND_LOG_RETRY_SECONDS)
        for scope_key, items in by_scope.items():
            session_maker = (None if is_retired else _log_session_makers.get(scope_key)) or default_session_maker
            first_seen = {id(payload): first_failed for first_failed, payload in items}
            not_written = _write_command_logs(repositories, session_maker, [payload for _, payload in items])
            now = time.time()
            expired = 0
            for payload in not_written:
                first_failed = first_seen[id(payload)] or now
                if is_retired or now - first_failed >= keep_seconds or len(waiting) >= _LOG_WAITING_MAX:
                    expired += 1
                else:
                    waiting.append((first_failed, scope_key, payload))
            if expired:
                logger.warning(
                    "dropped %s command log(s): their shell session is not in the database. The request "
                    "that set the workspace up did not commit within %s seconds, or was rolled back.",
                    expired,
                    keep_seconds,
                )

    def retry_waiting() -> None:
        nonlocal next_retry
        next_retry = time.time() + _LOG_WORKER_POLL_SECONDS
        if waiting:
            again = list(waiting)
            waiting.clear()
            write(again)

    next_retry = 0.0
    while True:
        try:
            first = log_queue.get(timeout=_LOG_WORKER_POLL_SECONDS)
        except queue.Empty:
            retry_waiting()
            # Retired by configure_vfs_dependencies (or by a reload of this module): a newer
            # worker owns a newer queue, and this one has nothing left to write.
            if retired() and not waiting:
                return
            continue
        batch = [first]
        while len(batch) < 100:
            try:
                batch.append(log_queue.get_nowait())
            except queue.Empty:
                break
        write([(0.0, scope_key, payload) for scope_key, payload in batch])
        if time.time() >= next_retry:
            retry_waiting()


def next_ephemeral_command_id() -> int:
    global _ephemeral_command_id
    with _ephemeral_command_lock:
        _ephemeral_command_id += 1
        return _ephemeral_command_id


def next_ephemeral_patch_id() -> int:
    global _ephemeral_patch_id
    with _ephemeral_patch_lock:
        _ephemeral_patch_id += 1
        return _ephemeral_patch_id


def get_redis_client():
    global _redis_client
    settings = get_vfs_dependencies().settings
    if _redis_client is not None:
        return _redis_client
    if runtime_state.redis_client is not None:
        _redis_client = runtime_state.redis_client
        return _redis_client
    try:
        service_module = sys.modules.get("iruka_vfs.service")
        override_client = getattr(service_module, "_redis_client", None) if service_module is not None else None
        if override_client is not None:
            _redis_client = override_client
            runtime_state.redis_client = override_client
            return _redis_client
    except Exception:
        pass
    with _redis_client_lock:
        if _redis_client is None:
            try:
                import redis
            except ImportError as exc:
                raise RuntimeError(
                    "the Redis workspace state store needs the 'redis' package: "
                    'install it with pip install "iruka-vfs[redis]", or use runtime_profile="ephemeral-local"'
                ) from exc
            _redis_client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
            runtime_state.redis_client = _redis_client
        return _redis_client


def get_workspace_state_store():
    if runtime_state.workspace_state_store is not None:
        return runtime_state.workspace_state_store
    dependencies = get_vfs_dependencies()
    store = dependencies.workspace_state_store
    if store is None:
        backend = resolve_workspace_state_backend(dependencies)
        if backend == "local-memory":
            store = build_local_memory_workspace_state_store()
        else:
            store = RedisWorkspaceStateStore(redis_client_factory=get_redis_client)
    runtime_state.workspace_state_store = store
    return store


def workspace_state_backend_name() -> str:
    return str(resolve_workspace_state_backend(get_vfs_dependencies()))


def workspace_state_uses_redis() -> bool:
    return workspace_state_backend_name() == "redis"


def build_local_memory_workspace_state_store():
    checkpoint_state = _LocalCheckpointState(
        queue=deque(runtime_state.local_checkpoint_queue),
        enqueued=runtime_state.local_checkpoint_enqueued,
        dirty=runtime_state.local_dirty_workspaces,
        due_at=runtime_state.local_checkpoint_due_at,
        errors=runtime_state.local_workspace_errors,
        dead_letters=runtime_state.local_dead_letter_workspaces,
        dead_letter_payloads=runtime_state.local_dead_letter_payloads,
        retry_counts=runtime_state.local_retry_counts,
        condition=runtime_state.local_checkpoint_condition,
    )
    runtime_state.local_checkpoint_queue = checkpoint_state.queue
    return LocalMemoryStateStore(state=SimpleNamespace(
        local_workspace_mirrors=runtime_state.local_workspace_mirrors,
        local_workspace_indexes=runtime_state.local_workspace_indexes,
        local_workspace_locks=runtime_state.local_workspace_locks,
        local_checkpoint_state=checkpoint_state,
    ))
