from __future__ import annotations

from collections import OrderedDict, deque
import queue
import threading
from weakref import WeakValueDictionary
from typing import Any

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker


workspace_cache_lock = threading.Lock()
workspace_cache: dict[tuple[str, int], dict[str, Any]] = {}
runtime_seed_lock = threading.Lock()
runtime_seeds: dict[tuple[str, str, int], Any] = {}

log_lock = threading.Lock()
log_engine: Engine | None = None
log_session_maker: sessionmaker | None = None
log_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=5000)
log_worker_started = False

ephemeral_command_lock = threading.Lock()
ephemeral_command_id = 1_000_000_000
ephemeral_patch_lock = threading.Lock()
ephemeral_patch_id = 2_000_000_000

# Bumped by configure_vfs_dependencies. A background worker remembers the value it was
# started with and exits once it changes, so a reconfigured process is not left with
# workers still acting on the previous store, engine or session maker.
worker_generation = 0

workspace_checkpoint_worker_started = False
# Worker threads that are dealing with a queue entry right now; the exit hook waits for them.
checkpoint_busy_workers: set[int] = set()
checkpoint_busy_changed = threading.Condition()
checkpoint_exiting = threading.Event()
checkpoint_exit_hook_registered = False
workspace_checkpoint_session_maker: sessionmaker | None = None
# One session maker per database scope, so a checkpoint writes to the database its workspace lives in.
workspace_checkpoint_session_makers: dict[str, sessionmaker] = {}
redis_client_lock = threading.Lock()
redis_client: Any | None = None
workspace_state_store = None
vfs_repositories = None
active_workspace_context = threading.local()

local_workspace_mirrors: dict[str, Any] = {}
local_workspace_indexes: dict[tuple[str, int, str], str] = {}
# A closing workspace and anyone already waiting to reopen it must share a lock.
# The registry can forget it as soon as the last holder or waiter is gone.
local_workspace_locks: WeakValueDictionary = WeakValueDictionary()
local_checkpoint_condition = threading.Condition()
local_checkpoint_queue = deque()
local_checkpoint_enqueued: set[str] = set()
local_dirty_workspaces: set[str] = set()
local_checkpoint_due_at: dict[str, float] = {}
local_workspace_errors: dict[str, dict[str, object]] = {}
local_dead_letter_workspaces: set[str] = set()
local_dead_letter_payloads: dict[str, dict[str, object]] = {}
local_retry_counts: dict[str, int] = {}

mem_cache_lock = threading.Lock()
mem_cache_entries: dict[int, Any] = {}
mem_cache_lru: OrderedDict[int, None] = OrderedDict()
mem_cache_dirty_ids: set[int] = set()
mem_cache_current_bytes = 0
mem_cache_worker_started = False
mem_cache_session_maker: sessionmaker | None = None
mem_cache_metrics: dict[str, int] = {
    "cache_hit": 0,
    "cache_miss": 0,
    "write_ops": 0,
    "flush_ok": 0,
    "flush_conflict": 0,
    "flush_error": 0,
    "checkpoint_retry": 0,
    "checkpoint_dead_letter": 0,
    "checkpoint_recovered": 0,
    "checkpoint_orphan_requeue": 0,
    "checkpoint_blocked_retry": 0,
    "checkpoint_requeue": 0,
    "evicted": 0,
}
