from __future__ import annotations

import os
import re


REGEX_META_CHARS = re.compile(r"[.\^\$\*\+\?\{\}\[\]\|\\\(\)]")
ASYNC_COMMAND_LOGGING = os.getenv("VFS_ASYNC_COMMAND_LOGGING", "1") != "0"
MEMORY_CACHE_ENABLED = os.getenv("VFS_MEMORY_CACHE_ENABLED", "1") != "0"
MEMORY_CACHE_MAX_BYTES = int(os.getenv("VFS_MEMORY_CACHE_MAX_BYTES", str(32 * 1024 * 1024)))
MEMORY_CACHE_MAX_FILES = int(os.getenv("VFS_MEMORY_CACHE_MAX_FILES", "300"))
MEMORY_CACHE_FLUSH_INTERVAL_SECONDS = float(os.getenv("VFS_MEMORY_CACHE_FLUSH_INTERVAL_SECONDS", "0.25"))
MEMORY_CACHE_FLUSH_BATCH = int(os.getenv("VFS_MEMORY_CACHE_FLUSH_BATCH", "64"))
VFS_CHECKPOINT_DEBOUNCE_SECONDS = float(os.getenv("VFS_CHECKPOINT_DEBOUNCE_SECONDS", "0.20"))
VFS_CHECKPOINT_MAX_FAILURES = int(os.getenv("VFS_CHECKPOINT_MAX_FAILURES", "5"))
VFS_CHECKPOINT_RETRY_BASE_SECONDS = float(os.getenv("VFS_CHECKPOINT_RETRY_BASE_SECONDS", "0.25"))
VFS_CHECKPOINT_RETRY_MAX_SECONDS = float(os.getenv("VFS_CHECKPOINT_RETRY_MAX_SECONDS", "5.0"))
VFS_COMMAND_LOG_MAX_STDOUT_CHARS = int(os.getenv("VFS_COMMAND_LOG_MAX_STDOUT_CHARS", "8000"))
VFS_COMMAND_LOG_MAX_STDERR_CHARS = int(os.getenv("VFS_COMMAND_LOG_MAX_STDERR_CHARS", "4000"))
VFS_COMMAND_LOG_MAX_ARTIFACT_CHARS = int(os.getenv("VFS_COMMAND_LOG_MAX_ARTIFACT_CHARS", "2000"))
VFS_IN_MEMORY_COMMAND_LOG_MAX = int(os.getenv("VFS_IN_MEMORY_COMMAND_LOG_MAX", "2000"))
# Limits. 0 disables the one it is set on.
VFS_MAX_FILE_BYTES = int(os.getenv("VFS_MAX_FILE_BYTES", str(8 * 1024 * 1024)))
VFS_COMMAND_MAX_OUTPUT_CHARS = int(os.getenv("VFS_COMMAND_MAX_OUTPUT_CHARS", "100000"))
VFS_OUTLINE_MAX_ENTRIES = int(os.getenv("VFS_OUTLINE_MAX_ENTRIES", "80"))
VFS_REGEX_MAX_PATTERN_CHARS = int(os.getenv("VFS_REGEX_MAX_PATTERN_CHARS", "512"))
VFS_REGEX_REJECT_NESTED_REPEAT = os.getenv("VFS_REGEX_REJECT_NESTED_REPEAT", "1") != "0"
VFS_SEARCH_TIME_BUDGET_SECONDS = float(os.getenv("VFS_SEARCH_TIME_BUDGET_SECONDS", "5.0"))
# Redis workspace lock: how long it is held without being renewed, and how long a caller waits for it.
VFS_REDIS_LOCK_TIMEOUT_SECONDS = float(os.getenv("VFS_REDIS_LOCK_TIMEOUT_SECONDS", "30"))
VFS_REDIS_LOCK_WAIT_SECONDS = float(os.getenv("VFS_REDIS_LOCK_WAIT_SECONDS", "5"))
# How long a caller sleeps between attempts while another caller holds the lock.
VFS_REDIS_LOCK_RETRY_SECONDS = float(os.getenv("VFS_REDIS_LOCK_RETRY_SECONDS", "0.01"))
# PostgreSQL only: how long a checkpoint waits for a row lock held by another transaction
# (usually a request that has not committed yet) before it gives up and is retried. 0 = wait forever.
# How long a checkpoint that another open transaction keeps blocking is retried before
# those failures start counting towards the dead-letter limit. 0 = they count at once.
VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS = float(os.getenv("VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS", "600"))
# A dirty workspace whose checkpoint is this long overdue has lost its place in the queue
# (the process that took it exited); any worker puts it back. 0 turns the check off.
VFS_CHECKPOINT_ORPHAN_SECONDS = float(os.getenv("VFS_CHECKPOINT_ORPHAN_SECONDS", "15"))
# How long ensure() / bootstrap_snapshot() wait for another caller that is setting up the
# same workspace before giving up with TimeoutError.
VFS_BOOTSTRAP_LOCK_WAIT_SECONDS = float(os.getenv("VFS_BOOTSTRAP_LOCK_WAIT_SECONDS", "120"))
# A process tells the state store it is alive this often; it counts as gone after three
# missed beats. Used to tell a workspace whose creator crashed before committing from one
# whose creator is still working.
VFS_PROCESS_HEARTBEAT_SECONDS = float(os.getenv("VFS_PROCESS_HEARTBEAT_SECONDS", "10"))
# A workspace whose setup rows are still not in the database this long after a checkpoint
# first missed them is taken to have been rolled back, even if the process that set it up is
# still running: the rows are then written again from the mirror. Until then the checkpoint
# is postponed, because the request that set the workspace up may simply not have committed.
VFS_SETUP_COMMIT_GRACE_SECONDS = float(os.getenv("VFS_SETUP_COMMIT_GRACE_SECONDS", "60"))
# A command log whose shell session is not in the database yet (the request that set the
# workspace up has not committed) is kept in memory and tried again for this long. 0 = dropped at once.
VFS_COMMAND_LOG_RETRY_SECONDS = float(os.getenv("VFS_COMMAND_LOG_RETRY_SECONDS", "120"))
# A dead-lettered workspace is tried again this often by the background worker, and leaves
# the dead-letter list when the write succeeds. 0 = only retry_dead_letter_workspace() does.
VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS = float(os.getenv("VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS", "60"))
# At interpreter exit, how long to wait for a checkpoint that is being written. 0 = do not wait.
VFS_CHECKPOINT_EXIT_WAIT_SECONDS = float(os.getenv("VFS_CHECKPOINT_EXIT_WAIT_SECONDS", "5"))
VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS = int(os.getenv("VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS", "3000"))
# File history kept in the live mirror: versions per file, and characters per workspace. 0 = off / no cap.
VFS_FILE_HISTORY_MAX_VERSIONS = int(os.getenv("VFS_FILE_HISTORY_MAX_VERSIONS", "5"))
VFS_FILE_HISTORY_MAX_CHARS = int(os.getenv("VFS_FILE_HISTORY_MAX_CHARS", str(2 * 1024 * 1024)))
# Publish each change on a Redis pub/sub channel (Redis state store only).
VFS_REDIS_PUBLISH_CHANGES = os.getenv("VFS_REDIS_PUBLISH_CHANGES", "1") != "0"
# Whole-workspace limits. 0 switches a limit off.
VFS_MAX_WORKSPACE_NODES = int(os.getenv("VFS_MAX_WORKSPACE_NODES", "10000"))
VFS_MAX_WORKSPACE_BYTES = int(os.getenv("VFS_MAX_WORKSPACE_BYTES", str(64 * 1024 * 1024)))
# How long a clean (fully checkpointed) mirror may sit in Redis untouched. 0 keeps it forever.
VFS_REDIS_MIRROR_TTL_SECONDS = int(os.getenv("VFS_REDIS_MIRROR_TTL_SECONDS", str(7 * 24 * 3600)))
VFS_FAILURE_LOG_MAX_CHARS = int(os.getenv("VFS_FAILURE_LOG_MAX_CHARS", "300"))
VFS_ROOT = "/workspace"
VFS_ACCESS_MODE_HOST = "host"
VFS_ACCESS_MODE_AGENT = "agent"
