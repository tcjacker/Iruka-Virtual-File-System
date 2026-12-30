# API Upgrade Guide

[中文说明](./api-upgrade-guide.zh-CN.md)

This guide covers moving host integrations onto the converged `VirtualWorkspace` API. `write_file`, `tree`, `access_mode`, `create_workspace_handle`, and `VirtualWorkspaceHandle` warned with `DeprecationWarning` from 0.2.1 and were removed in `0.3.0`; calling one now raises `AttributeError` (`ImportError` for an import). The table below lists what replaces each. For an agent turn spanning requests in background mode, use `bash` for each command and `flush()` at the end.

## Access modes are gone (unreleased)

A workspace no longer has a `host` or an `agent` mode. Commands and host writes may be called at any time, from several threads or processes; each runs under the workspace lock.

| Before | Now |
|---|---|
| `enter_agent_mode(db)` before `bash` | not needed; the call still works, warns with `DeprecationWarning`, and saves unless `flush=False` |
| `enter_host_mode(db)` at the end of a turn | `workspace.flush()`; the old call warns and saves |
| `PermissionError` from `write` / `edit` while an agent works | they run, between two commands |
| `PermissionError` from `bash` in `host` mode | it runs |
| `get_workspace_access_mode` / `set_workspace_access_mode` | deprecated; the first always answers `"host"`, the second only saves |
| `metadata_json["virtual_access_mode"]` | no longer written; an old value is removed at the next `ensure` |

What changes for a host that relied on the old behaviour:

- In background mode, `run` and `agent_session` request a checkpoint at the end. If the first command needs a host write to be visible in `virtual_file_nodes`, call `workspace.flush()` beforehand and check for `True`.
- A host write during an agent turn used to be refused. If your flow counted on that refusal to keep the host out, serialize those calls yourself.
- Several agents can share a workspace: pass `agent="name"` to `run`, `bash` or `agent_session` and each name gets its own working directory and task guidance. Calls without a name share one, as before.

## Setup commits on its own connection (unreleased)

`ensure()` and `bootstrap_snapshot()` no longer insert the workspace's rows through the session you pass. They write and commit them on a connection of the library's own, and publish the workspace only after that commit.

| Before | Now |
|---|---|
| add the workspace row, `ensure(db)`, then `db.commit()` | add the workspace row, `db.commit()`, then `ensure(db)` |
| setup rolled back together with the request | setup stays; the next `ensure()` finds it and adds nothing |
| `flush()` returned `False` until the request committed | `flush()` works right after `ensure()` |
| rows lost with a rolled-back setup were written again from the live workspace | cannot happen; rows that disappear later are an error (see below) |

- A workspace row that is not committed gives `iruka_vfs.WorkspaceNotCommittedError` from `ensure()`.
- Before creating or rebuilding a mirror, commit or roll back any edits to the workspace row’s `metadata_json`. If SQLAlchemy still tracks pending metadata changes, `ensure(db)`, `bootstrap_snapshot(db)` and `refresh(db)` raise `WorkspaceNotCommittedError` to protect those edits.
- `refresh(db)` rebuilds the mirror from committed SQL data, including pending edits in the built-in background recovery record. For old versions or adapters with unsaved Redis-only edits, confirm `flush(db)` before refreshing.
- Both built-in persistent modes require independent connections. For other profiles that share a SQLite connection, finish host writes before setup, refresh or flush. Checkpoints and a `flush()` without an argument cannot inspect the request session.
- Creating the workspace row and setting the workspace up are no longer one transaction. If the request fails after `ensure()`, the directories and seed files stay in the database, attached to the committed workspace row.
- A session bound to a single connection (a test fixture that wraps everything in one outer transaction) no longer shares that connection with the library: the row has to be committed for real.
- `VFS_SETUP_COMMIT_GRACE_SECONDS`, `VFS_PROCESS_HEARTBEAT_SECONDS` and `VFS_COMMAND_LOG_RETRY_SECONDS` are gone, with the waiting they configured. `restore_nodes` / `restore_session` on a custom repository are no longer called.
- In background mode, a checkpoint that needs missing rows returns `False` from `flush()`. The error payload reports `WorkspaceRowsMissing`. Repeated failures move the workspace to the dead-letter list.
- Durable workspaces remember which seed paths have already been imported. After a saved move or deletion, reopening the workspace or rebuilding an expired Redis mirror leaves the old path absent. To put a file back, write it explicitly.
- A custom `WorkspaceRepository` must return the row from `get_workspace` on a fresh session; `ensure()` uses it to check that the row is committed.
- Custom `update_node_content` and `update_session_cwd` methods should return `False` for a missing row and `True` on success. For compatibility, the library treats `None` from older adapters as success.
- The optional `require_workspace_nodes(db, *, tenant_key, workspace_id, node_ids)` checks that node and parent IDs still belong to this workspace. The SQLAlchemy adapter raises `iruka_vfs.errors.WorkspaceRowsMissing` if a row disappeared or its ID was reused in another workspace.
- Repositories with immediate uniqueness checks on sibling names can follow the SQLAlchemy adapter’s optional `stage_reused_paths` method. When a path is reused, it stages temporary names and the checkpoint commits all pending changes in one transaction, which can exceed the usual batch size.

## Choosing a durability mode and upgrading Redis mirrors (unreleased)

The built-in `persistent` profile now commits a recovery record in SQL even with the default `durability="background"`. Choose `durability="sync"` when direct SQL readers need the file, history and named agent tables to be current as soon as a write returns. Both modes recover acknowledged changes after Redis data loss.

```python
from iruka_vfs import build_profile_dependencies, configure_vfs_dependencies

configure_vfs_dependencies(
    build_profile_dependencies(settings=settings, runtime_profile="persistent", durability="sync")
)
```

The same keyword works with `VFSDependencies` and `build_profile_persistent_dependencies`. Both modes require the built-in models, the built-in `pgsql` or `sqlalchemy` repository, Redis and database transactions on independent connections. For SQLite, use `repository_backend="sqlalchemy"` and a file database. Enable `PRAGMA foreign_keys=ON` on every SQLite connection for cascading deletes. Ephemeral profiles and custom adapters do not gain these SQL guarantees.

### Rollout and downgrade

1. Pause writes. With the old background configuration, check that `workspace.flush(db)` returns `True` for each workspace with pending changes, including dead letters. Resolve failures before proceeding. Sync refuses a dirty background mirror.
2. Stop all old processes, including checkpoint workers. Back up SQL and the complete Redis snapshot together. To carry over history and named agents, keep the original mirror and its history key intact. Delay `close(db)`, `refresh(db)` and Redis cleanup until import is complete.
3. Install all six additional tables before starting the new version, even if you keep the default mode. They are `virtual_background_nodes`, `virtual_background_writes`, `virtual_named_agents`, `virtual_file_versions`, `virtual_change_events` and `virtual_change_cursors`. On PostgreSQL, run the [migration](../sql/virtual_fs_sync_postgresql.sql) in one transaction in the schema containing `vfs_workspaces`. Alternatively, run the following once on your SQLAlchemy engine.

   ```python
   from iruka_vfs.sqlalchemy_models import Base

   Base.metadata.create_all(engine)
   ```

   Upgrading from the five-table release adds only `virtual_background_nodes` and the command retention index. The PostgreSQL migration includes the index. When upgrading existing tables via `create_all`, run the following separately.

   ```sql
   CREATE INDEX IF NOT EXISTS idx_virtual_commands_retention
       ON virtual_shell_commands (tenant_id, session_id, id);
   ```

   **Before running any commands**, agree on `VFS_COMMAND_LOG_MAX_ENTRIES` across processes. The first command, including a verification command in the next step, trims old rows. Set the limit to `0` or archive old logs first if you need them all.

4. To migrate history and named agents held only in Redis, first run the new version in `sync` mode with other writers stopped. Call `workspace.ensure(db)` for each workspace before any background access. The first call attempts to import data from a clean old mirror whose checkpoint receipt matches SQL. Verify known versions with `workspace.history(db, path, include_content=True)` and directories with `workspace.run(db, "pwd", agent="writer")`.
5. Before resuming writes, choose a common `VFS_CHANGE_JOURNAL_MAX_EVENTS` limit. If you have an existing journal larger than the new default of `10000`, archive older events or set the limit to `0` before the next file change if you need to keep them.
6. Stop the migration process. Start all application processes and workers together on the same version and selected mode. You can now use `background` again. To switch from background to sync later, finish all checkpoints under the original mode first.

The new sync runtime also checks for a pending upgrade on first access through `close(db)` or `refresh(db)`. Prefer `ensure(db)` so you can verify the import first. If the old history key is malformed, migration raises `iruka_vfs.IncompleteWorkspaceSnapshot` and keeps the key intact. Restore a consistent backup and retry.

The old Redis history key carries no SQL receipt. Use a complete, trusted snapshot from one point in time. Import checks each file's current ID, version and content against SQL, but mixing keys from different backups can still import the wrong earlier text. Missing history or agent state cannot be reconstructed from old SQL alone. The new version records events and command logs for new operations. It cannot reconstruct missing earlier records.

**Downgrading** requires another pause. Confirm background saves and release clean persistent mirrors with `workspace.close(db)` on the current version, then stop all current processes before starting older ones. Older readers may fail on the new shards. `VFS_REDIS_SHARD_MIN_NODES=0` alone leaves existing shards in Redis. Closing an ephemeral workspace discards its data. Older writers cannot maintain the new SQL history, agent state and journal.

### SQL transactions and command logs

Each host write and each shell command chain commits its own transaction before Redis publication. Rolling back the host request leaves these commits in place. Both modes check SQL when loading the workspace and require a commit for every command, including each `shell.run(...)` inside `agent_session`. Database durability settings determine what a successful commit survives.

Every returned command result has a positive `command_id` identifying a committed `virtual_shell_commands` row. A read-only command also writes a log. A nonzero exit records the failure and can still commit earlier successful steps in the chain. The log, file events and any changes to the workspace commit together. If the log insert fails before commit, that transaction rolls back. Neither mode uses the async logging queue, even with `VFS_ASYNC_COMMAND_LOGGING=1`.

Each log includes the command, parsed segments, agent name when supplied, exit code, timestamps, output and a summary of artifacts. `VFS_COMMAND_LOG_MAX_STDOUT_CHARS` (default `8000`) and `VFS_COMMAND_LOG_MAX_STDERR_CHARS` (default `4000`) bound logged output. `VFS_COMMAND_LOG_MAX_ARTIFACT_CHARS` (default `2000`) controls when the summary is shortened. The log uses `␀` for NUL characters. These settings leave the command response unchanged. Built-in SQL logs keep the newest `VFS_COMMAND_LOG_MAX_ENTRIES` commands per tenant and workspace across all sessions (default `10000`, `0` for unlimited). The next command trims excess rows in the same transaction, ordered by command ID. Archive existing logs before upgrading or set the limit to zero to preserve them. Expired IDs are no longer queryable. Change-event retention is independent.

Both modes preserve the tree, contents, versions, retained history, workspace metadata, default working directory, named agents’ directories and task guidance. A named agent’s `cd` or verification read can change its state without emitting a file event. A deleted working directory falls back to `/workspace`. Redis provides locks and the live mirror. Live notifications are best effort.

| `iruka_vfs.WorkspaceDurabilityError.committed` | Action |
| --- | --- |
| `False` | No commit for this operation. Resolve the cause and retry if needed. |
| `None` | SQL outcome unknown. Read back the affected paths and check versions before attempting another write. |
| `True` | SQL committed. Restore connectivity and read again. Do not repeat the original mutation. |

A successful `flush()` cannot resolve an earlier ambiguous result. Blindly retrying `append` can append the same text twice.

### Background checkpoint recovery

In `background`, each write replaces one row in `virtual_background_writes` for the workspace and tenant. The row tracks pending edits, retained history and agent state. Above 16 dirty nodes the foreground transaction moves pending nodes into `virtual_background_nodes`. Further writes replace only affected nodes until the last batch clears the backlog. It is committed with the generation marker `_iruka_background_v1` in `VFSShellSession.env_json`, the events and any command log. Direct reads of `virtual_file_nodes`, `virtual_file_versions` and `virtual_named_agents` can lag behind the workspace API. In `sync`, the foreground transaction updates those tables directly.

The background worker records `pending_checkpoint_id` in Redis before each batch. Each SQL batch writes the file rows, updates the remaining recovery record and saves a receipt under `_iruka_checkpoint_v1` in the session. The final batch updates history and named agents and removes the recovery row and generation marker. Preserve both reserved session fields in host code. If the worker crashes after commit, the next worker can use the receipt to confirm temporary node IDs without inserting duplicates.

The pending row contains only references to previous bodies already saved in `virtual_file_versions`. The manifest still scales with pending IDs and unsaved history. PostgreSQL rejects names longer than 255 characters and NUL in names, file bodies or historical versions before committing the recovery record.

After losing Redis or restoring an old snapshot, reconnect to the same database and call `workspace.ensure(db)` or read the workspace. The library rebuilds from the checkpointed tree and the pending SQL record. To bring the file, history and agent tables up to date, check that `workspace.flush(db)` returns `True`. Retry a failed checkpoint after resolving its cause. Repeating the original command can duplicate its effects.

If parts of a Redis snapshot are missing or belong to different publications, the library can raise `iruka_vfs.IncompleteWorkspaceSnapshot`. For a workspace already protected by the SQL recovery record, pause writers and use `workspace.refresh(db)` to rebuild the mirror. Check the files and run `workspace.flush(db)` before resuming writes.

Older releases and adapters that only store a checkpoint receipt still require the original mirror for edits that have yet to reach SQL. If `iruka_vfs.IncompleteWorkspaceSnapshot` indicates missing data during migration, pause writers, preserve the remaining keys and restore a consistent backup.

## Recommended Public Path

```python
from iruka_vfs import build_workspace_seed, create_workspace
```

Methods on the returned handle:

- `workspace.ensure(db, *, include_tree=True)` — optional preflight
- `workspace.bootstrap_snapshot(db, *, include_tree=True, chunk_size=1000)` — same as `ensure`, with batched inserts for a brand-new workspace
- `workspace.run(db, raw_cmd)`
- `workspace.agent_session(db)` — context manager yielding a shell with `run(raw_cmd, *, db=None)`
- `workspace.write(db, path, content, *, overwrite=True)`
- `workspace.append(db, path, content)`
- `workspace.edit(db, path, old_text, new_text, *, replace_all=False)`
- `workspace.read_file(db, path)`
- `workspace.read_directory(db, path, *, recursive=True)`
- `workspace.file_tree(db, path="/workspace")`
- `workspace.refresh(db)`
- `workspace.flush()`
- `workspace.close(db)`
- `workspace.history(db, path, *, include_content=False)` / `workspace.restore(db, path, version)`
- `workspace.on_change(callback)` — returns a function that stops the notifications
- `workspace.read_changes(db, *, after=0, limit=100)` and `workspace.deliver_changes(db, *, consumer, callback, limit=100)`
- `workspace.recover_change_cursor(db, *, expired, resume_from)` for an expired named consumer

## Old-To-New Mapping

| Old API (removed in 0.3.0 unless noted) | New API | Notes |
|---|---|---|
| `iruka_vfs.create_workspace_handle(...)` | `iruka_vfs.create_workspace(...)` | Same arguments |
| `iruka_vfs.VirtualWorkspaceHandle` | `iruka_vfs.VirtualWorkspace` | Same class |
| `workspace.enter_agent_mode(db); workspace.bash(db, cmd); workspace.enter_host_mode(db)` | `workspace.run(db, cmd)` for one command, `with workspace.agent_session(db) as shell:` for several, or `bash` per command and `flush()` at the end | Same result payload. The two `enter_*` calls are deprecated and only save |
| `workspace.write_file(db, path, content, overwrite=True)` | `workspace.write(db, path, content)` | Different payload, see below |
| `workspace.write_file(db, path, content)` then checking `conflict` | `workspace.write(db, path, content, overwrite=False)` | Raises `FileExistsError` instead of returning a conflict payload |
| `workspace.access_mode(db)` | remove | There is no mode |
| `workspace.tree(db)` | `workspace.file_tree(db)` or `workspace.ensure(db, include_tree=True)["tree"]` | `file_tree` is structured, `ensure` returns the rendered text |

## Behaviour Differences To Check

### `run` versus `bash`

With the built-in persistent profile, both methods commit the command transaction before returning. In background mode, `bash` leaves the main file tables to a later checkpoint. `run` calls `flush` after the command, even if it raised.

If that save raises:

- the command also failed: the command's exception is raised, with the save failure attached through `add_note`
- the command succeeded: the save exception is raised

In background mode, a `False` result from `flush()` leaves the checkpoint unconfirmed. A background worker retries it.

Both cases log `saving the workspace after <action> failed` with `workspace_id`, `tenant_id`, `action_name`, and the exception types.

### `agent_session`

```python
with workspace.agent_session(db) as shell:
    shell.run("cat /workspace/files/a.md")
    shell.run("edit /workspace/files/a.md --find x --replace y")
```

Both persistent modes commit commands individually. In background mode, leaving the block also requests one checkpoint with the same error rules as `run`. `shell.run(cmd, db=other_session)` runs one command on a different DB session. After the block the shell raises `RuntimeError`.

`workspace.run`, `workspace.write`, `workspace.edit` and other sessions may be used inside the block; each runs between two of its commands.

For a turn spanning multiple requests, call `bash(db, cmd)` per command. In background mode, check `flush()` at the end.

Calls on one workspace are applied one at a time. Callers that pass the same `agent` name (or none) also share a working directory; give concurrent agents different names.

### `write` versus `write_file`

`write_file(..., overwrite=False)` returns a conflict payload when the file exists. `write` replaces the whole file by default and returns:

```python
{"operation": "tool_write", "path": str, "version": int, "created": bool, "bytes_written": int}
```

With `overwrite=False`, `write` raises `FileExistsError` when the file exists and leaves it untouched.

### `edit`

```python
{"operation": "tool_edit", "path": str, "version": int, "replacements": int}
```

`old_text` must match exactly once unless `replace_all=True`. A missing file raises `FileNotFoundError`; no match or an ambiguous match raises `ValueError`.

### `append`

```python
{"operation": "host_append", "path": str, "version": int, "created": bool, "bytes_appended": int}
```

`append` adds text to the end of a file and creates the file, with its parent directories, when it does not exist. The read-modify-write runs under the workspace lock: it waits for a running command to finish, and concurrent appends from several threads all land. A path outside `/workspace` raises `PermissionError`; a directory raises `IsADirectoryError`.

Any path under `/workspace` can be appended to, including files the agent is editing. Nothing reserves a path for the host: the agent can still edit or remove a file the host appends to.

### `flush`

If a fresh handle is used only to save, call `workspace.flush(db)` first. An unbound `flush()` logs a warning and returns `False`, even if another handle in the process already uses that database. After `ensure(db)` or another call that binds the handle, `flush()` uses the same database. Passing a different database to the bound handle raises `ValueError`.

In either persistent mode, use `WorkspaceDurabilityError.committed` and a read of the affected paths to investigate a failed write. A background `flush()` asks the library to apply committed pending edits to the main tables.

### `close`

```python
{"operation": "close", "workspace_id": int, "released": bool, "purged": {"nodes": int, "sessions": int, "command_logs": int} | None}
```

`close` releases what the process and the state store hold for the workspace. `released` says whether a live mirror existed. `purged` is `None` with durable repositories and the per-kind counts with in-memory ones.

- With durable repositories, `close` flushes all batches and checks again under the lock. If the flush returns `False` or new changes are pending, `close` raises `RuntimeError` and keeps the live state. Retry on the same handle once writes stop and the save can succeed.
- In-memory repositories: the workspace's nodes, session, and command logs are dropped without a flush. A new handle for the same workspace id starts again from its seed.
- Afterwards every method on the handle except `flush` and `close` raises `RuntimeError`. Create a new handle to reopen a durable workspace.

`write` and `tool_write` payloads now report `bytes_written` as UTF-8 bytes; it was a character count before.

### Reads

`read_file`, `read_directory`, and `file_tree` may be called at any time.

Local mirrors maintain indexes and UTF-8 byte counts incrementally. Redis directory reads and outlines each use one snapshot. Small trees and custom models retain the earlier layout. The built-in `VFSFileNode` model creates objects on first access.

### Redis shards

At `VFS_REDIS_SHARD_MIN_NODES` nodes (default `4096`), Redis stores nodes, paths and directory indexes in versioned hash fields for the built-in model. New writes selectively compress node and path shards. A cold read fetches the complete snapshot and decodes shards on access. Subsequent reads verify versions and fetch missing or changed fields. Writers publish changed fields and their manifest together.

- `VFS_REDIS_SHARD_MIN_NODES=0` disables new sharded writes. Existing shards can still be read.
- `VFS_REDIS_SHARD_CACHE_BYTES` defaults to `33554432` per process. The budget counts uncompressed serialized UTF-8 bytes. Allow extra memory for decoded objects. Set it to `0` to disable caching.

## Limits And Result Size

Every command result carries a workspace outline and path hints. They help an agent find files, and they cost tokens on every call. Two controls:

- `guidance="compact"` on `workspace.run(...)`, `workspace.agent_session(...)`, `shell.run(...)`, or `workspace.bash(...)` leaves the outline and path hints out. The result keeps `stdout`, `stderr`, `exit_code`, `cwd`, the command's own `artifacts`, and the task-tracking fields (`task_guidance`, `verification_hint`, `modified_paths`). A typical pattern is one `"full"` call at the start of a turn and `"compact"` after that.
- In `"full"` mode the outline stops at `VFS_OUTLINE_MAX_ENTRIES` lines and says so.

Limits, all set through environment variables read at import; `0` disables a limit:

| Variable | Default | Effect |
|---|---|---|
| `VFS_MAX_FILE_BYTES` | 8 MiB | A write that would make a file larger fails. Host calls raise `WorkspaceLimitError` (a `ValueError`); shell commands exit 1 |
| `VFS_MAX_WORKSPACE_NODES` | 10000 | Creating a file or directory fails once the workspace holds this many. Same error handling as the file size limit |
| `VFS_MAX_WORKSPACE_BYTES` | 64 MiB | Total UTF-8 bytes of file content. A write that increases this total beyond the limit fails, even when the character count stays the same |
| `VFS_COMMAND_MAX_OUTPUT_CHARS` | 100000 | Returned `stdout` / `stderr` are cut there, with a notice and `artifacts["output_truncated"]`. Pipes inside the command see the full text |
| `VFS_OUTLINE_MAX_ENTRIES` | 80 | Lines in `workspace_outline` |
| `VFS_REGEX_MAX_PATTERN_CHARS` | 512 | Longest `rg` / `grep` pattern |
| `VFS_REGEX_REJECT_NESTED_REPEAT` | on | Rejects a repetition nested in a repeated group, such as `(a+)+` or `(.*a){20}` |
| `VFS_SEARCH_TIME_BUDGET_SECONDS` | 5 | A search checks this deadline between lines and stops with exit 1 |
| `VFS_FAILURE_LOG_MAX_CHARS` | 300 | Command and stderr length in the ERROR log line for a failed command |

For a new workspace, both `ensure(db)` and `bootstrap_snapshot(db)` check the file, node and total byte limits before creating the tree. Two seed paths that normalize to the same file raise `ValueError`. On rebuild, only newly imported files and directories add to the existing totals. Lowering a limit does not prevent reopening an unchanged workspace.

The pattern check is a heuristic. It refuses some harmless patterns, and it does not catch every slow one: overlapping alternatives such as `(a|aa)+$` pass, and the time budget cannot interrupt a match that is stuck inside a single line.

A failed background checkpoint now logs a WARNING on `iruka_vfs.mirror.checkpoint` for each retry and an ERROR when the workspace is dead-lettered.

### Redis key expiry

With a Redis state store, a workspace's mirror keys expire after `VFS_REDIS_MIRROR_TTL_SECONDS` (default 7 days) without a write. A workspace that was never closed therefore stops taking up Redis memory on its own.

- Only clean mirrors expire by TTL. Pending changes and unconfirmed checkpoints keep their keys without a TTL. Protect Redis from eviction, especially for configurations that lack SQL recovery.
- Every write to the mirror renews the timer.
- With the `persistent` profile an expired mirror is rebuilt from the database on the next call.
- With `ephemeral-redis` the repository lives in one process's memory. After expiry, only that process can still rebuild the workspace; for any other process it is gone.
- Set the variable to `0` to keep mirrors until `close`.

`workspace.close(db)` is still the right way to end a workspace. Expiry is the safety net for the ones that were abandoned.

### Request transactions and checkpoints (0.2)

- (Until the release after 0.3.0 the request session had to be committed after `ensure()` / `bootstrap_snapshot()`, because setup wrote through it. Setup now commits on its own connection, and the workspace row has to be committed before the call instead: see the section near the top.)
- (Access modes existed until the release after 0.3.0.) Switching the access mode no longer writes the workspace row through the request session. With a default `sessionmaker` (`autoflush=True`) that write became a row lock in the open request transaction, and the next checkpoint and the request then waited on each other. The mode is now persisted by the checkpoint like every other change. If you read `metadata_json["virtual_access_mode"]` straight from the database, it is current after `flush()`.
- A write schedules its checkpoint 0.2 s ahead (`VFS_CHECKPOINT_DEBOUNCE_SECONDS`) instead of at once. Code that relied on a background save within milliseconds should call `flush()`.

### Installing

`redis` is no longer installed with the package. An environment that uses the `persistent` or `ephemeral-redis` profile must now ask for it: `pip install "iruka-vfs[redis]"`. Without it those profiles raise a `RuntimeError` naming the extra; `ephemeral-local` needs nothing more. The `postgres` extra installs psycopg 3.

### File history and restore

The last few versions of each file are kept, so a bad edit by the host or the agent can be undone.

```python
workspace.history(db, "/workspace/notes/plan.md")
# [{"version": 3, "current": True, "chars": 120},
#  {"version": 2, "current": False, "chars": 96, "replaced_at": "2026-12-19T08:15:02+00:00"},
#  {"version": 1, "current": False, "chars": 40, "replaced_at": "..."}]

workspace.history(db, path, include_content=True)   # adds "content" to every entry
workspace.restore(db, "/workspace/notes/plan.md", 1)
# {"operation": "restore", "path": ..., "version": 4, "restored_from": 1, "changed": True}
```

- When `write`, `edit`, `append` or a shell command changes the content, the previous version is eligible for retention.
- `restore` writes the old content as a new version, so a restore can itself be undone. Restoring the current version changes nothing; an unknown version raises `LookupError`.
- Both built-in SQL + Redis modes preserve retained history across `close(db)`, mirror expiry and `refresh(db)`. Sync loads old versions on demand. Background saves them in its SQL recovery record until the final checkpoint batch updates `virtual_file_versions`. Deleting a file removes its history, even if you reuse the path.
- If you import file changes directly into SQL, advance each file's `version_no` past its retained versions. A `refresh(db)` that finds overlapping versions raises `WorkspaceDurabilityError`. Resolve the conflict before refreshing again.
- `VFS_FILE_HISTORY_MAX_VERSIONS` (default `5`) limits older versions per file. Set it to `0` to stop recording new versions. `VFS_FILE_HISTORY_MAX_CHARS` (default `2097152`) caps historical content across a workspace. The oldest entries go first. A single version larger than the cap is skipped.
- Ephemeral workspaces keep history only in the live mirror. Closing, expiring or replacing it discards those versions.

### Change notifications

```python
import iruka_vfs

def on_change(event):
    # {"workspace_id": 7, "tenant_id": "acme", "kind": "modified",
    #  "path": "/workspace/notes/plan.md", "node_type": "file", "version": 4}
    queue.put_nowait(event)

stop = workspace.on_change(on_change)             # this workspace
stop_all = iruka_vfs.add_change_listener(on_change)   # every workspace; workspace_id= / tenant_id= narrow it
...
stop()
```

- `workspace.on_change` listens for the same database, tenant and workspace ID. You can subscribe before binding the handle. Delivery starts when the handle binds and ends when you unsubscribe, close the handle or let it be garbage-collected. `add_change_listener` can span databases.
- `kind` is `created`, `modified`, `deleted` or `moved`; a move also carries `old_path`. Moving or deleting a directory reports the directory, not each file below it. `version` is `None` for a deletion.
- An event is delivered after the change has been stored, for host calls and agent commands alike. Bootstrap, reads, and writes that were refused report nothing.
- A listener runs in the thread that made the change, while the workspace is still locked. Keep it short, hand the work to a queue, and do not call back into the same workspace from it. An exception in a listener is logged on `iruka_vfs.change_events` and does not affect the write.
- Listeners receive changes from their own process. Redis can also publish JSON on `iruka_vfs.workspace_changes_channel()` (`{namespace}:vfs:changes`). Delivery is best effort. A disconnected subscriber or a crash between SQL commit and publication can leave gaps. Set `VFS_REDIS_PUBLISH_CHANGES=0` to disable publishing.

### Replaying changes from SQL

Both built-in SQL + Redis modes commit file events with the change. In background mode you can replay events before `flush(db)`. Checkpoints do not emit them again. The journal and live notifications share an `event_id` (a hexadecimal UUID) and a `sequence` starting at 1 per workspace. Agent-only changes emit no file event. Disabling Redis publication leaves the journal enabled.

Both methods below work while Redis is offline. Both take `limit` from 1 to 1000, default 100.

```python
# Read in order without moving a consumer's cursor.
page = workspace.read_changes(db, after=0, limit=100)
if page:
    next_page = workspace.read_changes(db, after=page[-1]["sequence"], limit=100)

def update_index(event):
    # Your indexer records this ID and applies the change atomically.
    index.apply_once(event["event_id"], event)

handled = workspace.deliver_changes(db, consumer="search", callback=update_index)
```

`read_changes` returns a list in ascending order, excluding `after`. `deliver_changes` returns the number of callbacks run. Call it again to process another batch. Give each consumer a stable, nonblank name of up to 128 characters. Names have independent cursors within a workspace.

A synchronous callback runs outside the VFS transaction and locks. Each normal return commits that event’s acknowledgement, even if the return value is `False`. Raise an exception on failure. Delivery stops, the exception propagates and the same consumer resumes at the unconfirmed event on its next call.

**Delivery is at least once within the retained window.** A crash before acknowledgement or concurrent calls with the same consumer name can repeat a callback. Deduplicate by `event_id`.

**Retention limits replay.** Each workspace keeps the most recent `VFS_CHANGE_JOURNAL_MAX_EVENTS` events (default `10000`, `0` for unlimited). The transaction adding events trims old metadata even when consumers are behind. Events contain no file bodies. Acknowledging events and closing the handle leave the journal intact. The limit applies only to change events.

### Recovering an expired cursor

Apply the same limit in every writer. Lowering it takes effect on the next transaction that adds events. A single operation can exceed the entire window. Raising the limit later leaves earlier gaps in place. The library reserves the empty consumer name in `virtual_change_cursors` for the last trimmed sequence.

If the next event has expired, `read_changes` and `deliver_changes` raise `iruka_vfs.ChangeHistoryExpired`, including on a first call after trimming. A callback may already have run when its acknowledgement encounters a trim. The library never silently skips the missing events.

- For a stateless read, use `after=exc.earliest_sequence - 1` to read the retained window. Use `after=exc.latest_sequence` to read only events after the observed tail.
- For a named consumer, pass the exception from `deliver_changes` to `recover_change_cursor`. Choose `"earliest"` to explicitly accept the gap and replay all retained events. If the consumer needs a complete index, rebuild it from current workspace state and use `"latest"` as below. Only the events through the sequence in the exception are skipped. Changes committed during rebuilding remain eligible for delivery.

```python
from iruka_vfs import ChangeHistoryExpired

try:
    workspace.deliver_changes(db, consumer="search", callback=update_index)
except ChangeHistoryExpired as exc:
    # Replace the index from a current snapshot before accepting the gap.
    index.rebuild(workspace.read_directory(db, "/workspace"))
    workspace.recover_change_cursor(db, expired=exc, resume_from="latest")
    workspace.deliver_changes(db, consumer="search", callback=update_index)
```

The example assumes a host-provided index that can safely reapply events already reflected in the snapshot. If it cannot, pause writers, call `deliver_changes` again for an up-to-date exception, then rebuild and recover the cursor before resuming writes. The cursor APIs can run without Redis. Rebuilding from the workspace API requires Redis.

Recovery returns the new exclusive sequence. If the chosen position or the observed tail has expired during recovery, handle the new `ChangeHistoryExpired` and reassess the gap. A competing consumer advancing its cursor or a replaced journal causes `RuntimeError`. Retry delivery to obtain the current position.

### Dead-lettered checkpoints

A workspace whose background checkpoint fails `VFS_CHECKPOINT_MAX_FAILURES` times (default 5, about 4 seconds with the default delays) is dead-lettered. Changes awaiting a save or commit confirmation stay in the live mirror, and its Redis keys have no TTL. The worker then tries it again every `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS` (default 60), and it leaves the list once a try succeeds, so an outage that ends needs no action. `0` switches the automatic retry off.

On PostgreSQL, a checkpoint that failed only because a row lock of another open transaction was in its way is not counted: it is retried every few seconds for `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS` (default 600), and only after that do its failures count towards the limit. `0` counts them from the first one.

```python
import iruka_vfs

for entry in iruka_vfs.list_dead_letter_workspaces():
    # workspace_id, tenant_id, scope_key, failure_count, reason, error_type, error_message, dead_lettered_at
    result = iruka_vfs.retry_dead_letter_workspace(entry["workspace_id"], tenant_id=entry["tenant_id"], scope_key=entry["scope_key"])
    # {"flushed": True, ...} or {"flushed": False, "error_type": ..., "error_message": ...}
```

`retry_dead_letter_workspace` persists in the calling thread. On success the workspace leaves the list and background checkpoints resume; on failure it stays listed with the new error. It raises `LookupError` for a workspace that is not dead-lettered. `workspace.flush()` on a handle has the same effect, and a successful `workspace.close(db)` removes the entry.

### Redis writes and the workspace lock

- A mirror is written to Redis in one `MULTI`/`EXEC`, so a crash or a dropped connection cannot leave it half-written.
- The workspace lock in Redis expires after `VFS_REDIS_LOCK_TIMEOUT_SECONDS` (default 30) so a crashed process cannot block a workspace for good. Callers wait up to `VFS_REDIS_LOCK_WAIT_SECONDS` (default 5) for it.
- Writers verify ownership through Redis `EXEC`. If a lease expires, a stale writer cannot publish over a newer owner. A lost lock can raise `iruka_vfs.mirror.mutation.WorkspaceLockLostError`. For `WorkspaceDurabilityError`, inspect `committed` in either persistent mode before retrying.

### More than one database

A process can use several databases with one Redis. Checkpoints and command logs follow the database bound to the handle. Databases are identified by URL, except that in-memory SQLite databases use the SQLAlchemy engine identity. With in-memory repositories, a bare `sqlite://` remains a shared placeholder so workers can use the same Redis mirror.

### Fixes that change what you may observe

- `workspace.flush()` uses the bound database even when another workspace has the same tenant and ID in the same Redis store.
- After a checkpoint inserted new files or directories, the workspace stayed marked dirty for good, so the background worker kept re-queuing it. The dirty marks are now cleared.
- `write` and `edit` run under the workspace lock from start to finish. A background checkpoint can no longer land between the steps of a `write` that creates parent directories (which could fail with `invalid virtual parent`).
- `configure_vfs_dependencies` now stops the background workers of the previous configuration.
- In a process using two databases, checkpoints and command logs of the second database's workspaces were written to the first. They now go to their own database.
- The legacy asynchronous command logger warns on `iruka_vfs.service_ops.state` when it drops a batch. The built-in persistent profile bypasses that queue.

These limits change behaviour for existing hosts: a write past 8 MiB that used to succeed now fails, output past 100000 characters is cut, the outline is cut at 80 lines, nested-repetition search patterns are refused, and a workspace past 10000 nodes or 64 MiB of content can no longer grow. Set the matching variable to `0` to get the old behaviour.

## Shell Additions

The optional `command` prefix applies only to the built-in `ls` and `grep` for one invocation. It never starts a host shell or runs an external program. Redirects still follow workspace rules.

- Plain `ls docs` still lists directories first, marks them with `/` and includes dotfiles. `command ls docs` sorts names together, hides dotfiles and omits the slash. Add `-A` to show hidden names, `-a` to include `.` and `..` too, or `-p` to mark directories.
- Plain `grep needle docs` still searches directories recursively and reports absolute paths with line numbers. `command grep needle docs` returns 2 for a directory. `command grep -r needle ./docs` prints matches such as `./docs/a:needle`. Add `-n` for line numbers. No match returns 1. Both prefixed commands retain trailing newlines on output.
- `sed -n 'START,ENDp' <file>` prints an inclusive line range. No other `sed` form is supported.
- `tail [-n <count>] [file...]` prints the last lines, with the same options as `head`.
- A command that exits non-zero is logged at `ERROR` on the `iruka_vfs.integrations.agent.shell` logger with the command, exit code, workspace, session, cwd, and stderr.

## Custom Repositories

Custom `SessionRepository` adapters can opt in to background checkpoint recovery by implementing both methods. Adapters without them can still save ordinary batches, but cannot reconcile a pending checkpoint. These methods alone do not provide synchronous durability.

- `lock_checkpoint_session(db, workspace_id, tenant_key)` serializes checkpoints for the active session until the transaction ends. Return `(session, latest_receipt_or_none)` under that lock.
- `save_checkpoint_receipt(db, session, receipt)` replaces the previous receipt in the same transaction as the node changes. Preserve other session fields and let the checkpoint commit.

`WorkspaceRepository` may offer `purge_workspace(db, *, workspace_id, tenant_key)`. Only the in-memory repository does; `close` treats a repository without it as durable and flushes instead of purging.

`NodeRepository` gained `bulk_create_nodes(db, *, tenant_key, workspace_id, payloads)`. The built-in SQLAlchemy, PostgreSQL, and in-memory repositories implement it. A host-supplied repository without it still works: `bootstrap_snapshot` falls back to `create_node` per node.

`NodeRepository` may offer `delete_nodes(db, *, tenant_key, workspace_id, node_ids)`: remove the rows with these ids, given so that a directory comes after everything inside it; ids without a row are ignored. The save calls it for files and directories removed since the last one. The built-in repositories implement it. Without it, each row is fetched with `get_node` and deleted through the session (`db.delete`), which needs a SQLAlchemy session.

`restore_nodes` on `NodeRepository` and `restore_session` on `SessionRepository` were optional from 0.2.2 to 0.3.0 and are no longer called: a workspace is published only after its rows are committed, so there is nothing to write again.
