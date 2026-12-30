from __future__ import annotations

import logging
import queue
import sqlite3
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
_workspace_cache: dict[tuple[str, str, int], dict[str, Any]] = {}

_log_lock = threading.Lock()
_log_engine: Engine | None = None
_log_session_maker: sessionmaker | None = None
# One per database scope, so a command log goes to the database its workspace lives in.
_log_session_makers: dict[str, sessionmaker] = {}
_log_queue: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=5000)
_log_worker_started = False
_log_worker_generation = -1
_LOG_WORKER_POLL_SECONDS = 1.0
_LOG_WRITE_ATTEMPTS = 3
_LOG_RETRY_DELAY_SECONDS = 0.2
_ephemeral_command_lock = threading.Lock()
_ephemeral_command_id = 1_000_000_000
_ephemeral_patch_lock = threading.Lock()
_ephemeral_patch_id = 2_000_000_000
_redis_client_lock = threading.Lock()
_redis_client: Any | None = None


def _workspace_key(scope_key: str, workspace_id: int, tenant_key: str | None) -> tuple[str, str, int]:
    from iruka_vfs.mirror.context import effective_tenant_key

    return scope_key, effective_tenant_key(tenant_key), int(workspace_id)


def get_cached_workspace_state(scope_key: str, workspace_id: int, *, tenant_key: str | None = None) -> dict[str, Any] | None:
    key = _workspace_key(scope_key, workspace_id, tenant_key)
    with _workspace_cache_lock:
        item = _workspace_cache.get(key)
        if not item:
            return None
        return dict(item)


def set_cached_workspace_state(
    scope_key: str, workspace_id: int, payload: dict[str, Any], *, tenant_key: str | None = None
) -> None:
    key = _workspace_key(scope_key, workspace_id, tenant_key)
    with _workspace_cache_lock:
        _workspace_cache[key] = dict(payload)


def clear_cached_workspace_state(scope_key: str, workspace_id: int, *, tenant_key: str | None = None) -> None:
    key = _workspace_key(scope_key, workspace_id, tenant_key)
    with _workspace_cache_lock:
        _workspace_cache.pop(key, None)


def register_runtime_seed(
    workspace_id: int, tenant_key: str, workspace_seed: WorkspaceSeed, *, scope_key: str | None = None
) -> None:
    from iruka_vfs.mirror.context import effective_workspace_scope

    scope = scope_key or effective_workspace_scope()
    with runtime_state.runtime_seed_lock:
        runtime_state.runtime_seeds[(scope, tenant_key, int(workspace_id))] = workspace_seed


def get_registered_runtime_seed(workspace_id: int, tenant_key: str, *, scope_key: str | None = None) -> WorkspaceSeed | None:
    from iruka_vfs.mirror.context import active_workspace_scope

    scope = scope_key or active_workspace_scope()
    with runtime_state.runtime_seed_lock:
        if scope:
            return runtime_state.runtime_seeds.get((scope, tenant_key, int(workspace_id)))
        # Legacy callers without a database context can only resolve an unambiguous seed.
        matches = [
            seed for (_, tenant, number), seed in runtime_state.runtime_seeds.items()
            if tenant == tenant_key and number == int(workspace_id)
        ]
        return matches[0] if len(matches) == 1 else None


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


def _sqlite_is_busy(exc: BaseException) -> bool:
    """SQLite has one writer per file: another connection held the write lock past the timeout."""
    code = getattr(getattr(exc, "orig", None), "sqlite_errorcode", None)
    return isinstance(code, int) and code & 0xFF == sqlite3.SQLITE_BUSY


def _write_command_logs(repositories, session_maker, payloads: list[dict[str, Any]]) -> None:
    """Insert the logs. They are a record, not state: a batch that cannot be written is dropped.

    A busy SQLite file is the one failure that passes by itself (a slow save is still being
    written), so only that is tried again, a few times.
    """
    db = session_maker()
    try:
        for attempt in range(1, _LOG_WRITE_ATTEMPTS + 1):
            try:
                repositories.command_log.bulk_insert_command_logs(db, payloads)
                return
            except Exception as exc:
                db.rollback()
                if attempt < _LOG_WRITE_ATTEMPTS and _sqlite_is_busy(exc):
                    time.sleep(_LOG_RETRY_DELAY_SECONDS)
                    continue
                logger.warning("dropped %s command log(s): %s: %s", len(payloads), type(exc).__name__, str(exc)[:300])
                return
    finally:
        db.close()


def _virtual_command_log_worker(repositories, generation: int, log_queue, default_session_maker) -> None:
    def retired() -> bool:
        return runtime_state.worker_generation != generation or log_queue is not _log_queue

    while True:
        try:
            first = log_queue.get(timeout=_LOG_WORKER_POLL_SECONDS)
        except queue.Empty:
            # Retired by configure_vfs_dependencies (or by a reload of this module): a newer
            # worker owns a newer queue, and this one has nothing left to write.
            if retired():
                return
            continue
        batch = [first]
        while len(batch) < 100:
            try:
                batch.append(log_queue.get_nowait())
            except queue.Empty:
                break
        is_retired = retired()
        by_scope: dict[str, list[dict[str, Any]]] = {}
        for scope_key, payload in batch:
            by_scope.setdefault(scope_key, []).append(payload)
        for scope_key, payloads in by_scope.items():
            session_maker = (None if is_retired else _log_session_makers.get(scope_key)) or default_session_maker
            _write_command_logs(repositories, session_maker, payloads)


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
