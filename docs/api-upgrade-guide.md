# API Upgrade Guide

[中文说明](./api-upgrade-guide.zh-CN.md)

This guide covers moving host integrations onto the converged `VirtualWorkspace` API. `write_file`, `tree`, `access_mode`, `create_workspace_handle`, and `VirtualWorkspaceHandle` warned with `DeprecationWarning` from 0.2.1 and were removed in `0.3.0`; calling one now raises `AttributeError` (`ImportError` for an import). The table below lists what replaces each. `enter_agent_mode`, `bash`, and `enter_host_mode` are not deprecated; they remain as the explicit tier for agent turns that span several requests.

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

- `run` and `agent_session` save once, when they end. They used to save before the agent started as well, so a host write was in the database by the time the first command ran; now it is there when the call or the block ends, or after `flush()`.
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

- A workspace row that is not committed gives `iruka_vfs.WorkspaceNotCommittedError` from `ensure()`. A host whose workspace rows exist before the request starts needs no change.
- Creating the workspace row and setting the workspace up are no longer one transaction. If the request fails after `ensure()`, the directories and seed files stay in the database, attached to the committed workspace row.
- A session bound to a single connection (a test fixture that wraps everything in one outer transaction) no longer shares that connection with the library: the row has to be committed for real.
- `VFS_SETUP_COMMIT_GRACE_SECONDS`, `VFS_PROCESS_HEARTBEAT_SECONDS` and `VFS_COMMAND_LOG_RETRY_SECONDS` are gone, with the waiting they configured. `restore_nodes` / `restore_session` on a custom repository are no longer called.
- If the rows behind a live workspace are gone, `flush()` returns `False`, the checkpoint logs an error (`WorkspaceRowsMissing` in the error payload) and the workspace is dead-lettered. It used to report a save in that case once the first checkpoint had run.
- A custom `WorkspaceRepository` must return the row from `get_workspace` on a fresh session; `ensure()` uses it to check that the row is committed.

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

`bash` runs the command and does not save. `run` runs the command and then saves (`flush`), also when the command raised.

If that save raises:

- the command also failed: the command's exception is raised, with the save failure attached through `add_note`
- the command succeeded: the save exception is raised

A save that could not be completed yet (`flush()` returned `False`) raises nothing; the background checkpoint retries it.

Both cases log `saving the workspace after <action> failed` with `workspace_id`, `tenant_id`, `action_name`, and the exception types.

### `agent_session`

```python
with workspace.agent_session(db) as shell:
    shell.run("cat /workspace/files/a.md")
    shell.run("edit /workspace/files/a.md --find x --replace y")
```

The workspace is saved once when the block ends, with the same error rules as `run`. Commands inside the block run without a save between them. `shell.run(cmd, db=other_session)` runs one command on a different DB session. After the block the shell raises `RuntimeError`.

`workspace.run`, `workspace.write`, `workspace.edit` and other sessions may be used inside the block; each runs between two of its commands.

A `with` block cannot stay open across requests. For an agent turn that spans several requests, call `bash(db, cmd)` per command and `flush()` at the end.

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

### `close`

```python
{"operation": "close", "workspace_id": int, "released": bool, "purged": {"nodes": int, "sessions": int, "command_logs": int} | None}
```

`close` releases what the process and the state store hold for the workspace. `released` says whether a live mirror existed. `purged` is `None` with durable repositories and the per-kind counts with in-memory ones.

- Durable repositories: pending changes are flushed first. If the flush fails, `close` raises `RuntimeError` and keeps the live state.
- In-memory repositories: the workspace's nodes, session, and command logs are dropped without a flush. A new handle for the same workspace id starts again from its seed.
- Afterwards every method on the handle except `flush` and `close` raises `RuntimeError`. Create a new handle to reopen a durable workspace.

`write` and `tool_write` payloads now report `bytes_written` as UTF-8 bytes; it was a character count before.

### Reads

`read_file`, `read_directory`, and `file_tree` may be called at any time.

## Limits And Result Size

Every command result carries a workspace outline and path hints. They help an agent find files, and they cost tokens on every call. Two controls:

- `guidance="compact"` on `workspace.run(...)`, `workspace.agent_session(...)`, `shell.run(...)`, or `workspace.bash(...)` leaves the outline and path hints out. The result keeps `stdout`, `stderr`, `exit_code`, `cwd`, the command's own `artifacts`, and the task-tracking fields (`task_guidance`, `verification_hint`, `modified_paths`). A typical pattern is one `"full"` call at the start of a turn and `"compact"` after that.
- In `"full"` mode the outline stops at `VFS_OUTLINE_MAX_ENTRIES` lines and says so.

Limits, all set through environment variables read at import; `0` disables a limit:

| Variable | Default | Effect |
|---|---|---|
| `VFS_MAX_FILE_BYTES` | 8 MiB | A write that would make a file larger fails. Host calls raise `WorkspaceLimitError` (a `ValueError`); shell commands exit 1 |
| `VFS_MAX_WORKSPACE_NODES` | 10000 | Creating a file or directory fails once the workspace holds this many. Same error handling as the file size limit |
| `VFS_MAX_WORKSPACE_BYTES` | 64 MiB | A write that makes the workspace's total file content larger than this fails. Writes that shrink or keep the size always pass. Near the limit the size of the new content is estimated from its character count |
| `VFS_COMMAND_MAX_OUTPUT_CHARS` | 100000 | Returned `stdout` / `stderr` are cut there, with a notice and `artifacts["output_truncated"]`. Pipes inside the command see the full text |
| `VFS_OUTLINE_MAX_ENTRIES` | 80 | Lines in `workspace_outline` |
| `VFS_REGEX_MAX_PATTERN_CHARS` | 512 | Longest `rg` / `grep` pattern |
| `VFS_REGEX_REJECT_NESTED_REPEAT` | on | Rejects a repetition nested in a repeated group, such as `(a+)+` or `(.*a){20}` |
| `VFS_SEARCH_TIME_BUDGET_SECONDS` | 5 | A search checks this deadline between lines and stops with exit 1 |
| `VFS_FAILURE_LOG_MAX_CHARS` | 300 | Command and stderr length in the ERROR log line for a failed command |

The pattern check is a heuristic. It refuses some harmless patterns, and it does not catch every slow one: overlapping alternatives such as `(a|aa)+$` pass, and the time budget cannot interrupt a match that is stuck inside a single line.

A failed background checkpoint now logs a WARNING on `iruka_vfs.mirror.checkpoint` for each retry and an ERROR when the workspace is dead-lettered.

### Redis key expiry

With a Redis state store, a workspace's mirror keys expire after `VFS_REDIS_MIRROR_TTL_SECONDS` (default 7 days) without a write. A workspace that was never closed therefore stops taking up Redis memory on its own.

- Only a clean mirror expires. While a workspace holds changes that have not been checkpointed, its keys have no TTL, so unsaved work is never dropped.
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

- Every write that changes a file's content is remembered, whichever way it was made (`write`, `edit`, `append`, or a shell command).
- `restore` writes the old content as a new version, so a restore can itself be undone. Restoring the current version changes nothing; an unknown version raises `LookupError`.
- History is working memory, not an archive. It lives with the live workspace in the state store and is not written to the repository. It is gone after `close`, after the mirror expires or is rebuilt (`refresh`), and for a file that was deleted.
- `VFS_FILE_HISTORY_MAX_VERSIONS` (default 5) is the number of earlier versions kept per file. `VFS_FILE_HISTORY_MAX_CHARS` (default 2097152) caps the history of a whole workspace; the oldest entries go first, and a single version larger than the cap is not kept. Set the first to `0` to switch history off.
- With a Redis store the history is one more key per workspace, rewritten on each content change. The cap is what bounds that cost.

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

- `kind` is `created`, `modified`, `deleted` or `moved`; a move also carries `old_path`. Moving or deleting a directory reports the directory, not each file below it. `version` is `None` for a deletion.
- An event is delivered after the change has been stored, for host calls and agent commands alike. Bootstrap, reads, and writes that were refused report nothing.
- A listener runs in the thread that made the change, while the workspace is still locked. Keep it short, hand the work to a queue, and do not call back into the same workspace from it. An exception in a listener is logged on `iruka_vfs.change_events` and does not affect the write.
- Listeners see changes made in their own process. With a Redis store every change is also published as JSON on the pub/sub channel `iruka_vfs.workspace_changes_channel()` (`{namespace}:vfs:changes`), so another process can subscribe with its own Redis client. Pub/sub is fire-and-forget: a subscriber that is not connected misses the event. Set `VFS_REDIS_PUBLISH_CHANGES=0` to switch publishing off.

### Dead-lettered checkpoints

A workspace whose background checkpoint fails `VFS_CHECKPOINT_MAX_FAILURES` times (default 5, about 4 seconds with the default delays) is dead-lettered: its changes stay in the live mirror without reaching the repository, and its Redis keys do not expire while that is so. The worker then tries it again every `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS` (default 60), and it leaves the list once a try succeeds, so an outage that ends needs no action. `0` switches the automatic retry off.

On PostgreSQL, a checkpoint that failed only because a row lock of another open transaction was in its way is not counted: it is retried every few seconds for `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS` (default 600), and only after that do its failures count towards the limit. `0` counts them from the first one.

```python
import iruka_vfs

for entry in iruka_vfs.list_dead_letter_workspaces():
    # workspace_id, tenant_id, scope_key, failure_count, reason, error_type, error_message, dead_lettered_at
    result = iruka_vfs.retry_dead_letter_workspace(entry["workspace_id"], tenant_id=entry["tenant_id"], scope_key=entry["scope_key"])
    # {"flushed": True, ...} or {"flushed": False, "error_type": ..., "error_message": ...}
```

`retry_dead_letter_workspace` persists in the calling thread. On success the workspace leaves the list and background checkpoints resume; on failure it stays listed with the new error. It raises `LookupError` for a workspace that is not dead-lettered. `workspace.flush()` on a handle has the same effect, and `workspace.close(db)` removes the entry.

### Redis writes and the workspace lock

- A mirror is written to Redis in one `MULTI`/`EXEC`, so a crash or a dropped connection cannot leave it half-written.
- The workspace lock in Redis expires after `VFS_REDIS_LOCK_TIMEOUT_SECONDS` (default 30) so a crashed process cannot block a workspace for good. Callers wait up to `VFS_REDIS_LOCK_WAIT_SECONDS` (default 5) for it.
- Every write renews the lock. If the lock has already expired when a write is about to be stored, the write is refused with `WorkspaceLockLostError` (a `RuntimeError`, in `iruka_vfs.mirror.mutation`) instead of overwriting what another caller may have written. Raise the timeout if one step of your workload can take longer than it.

### More than one database

A process may use several databases with one Redis. Checkpoints and command logs are written to the database the workspace was opened with. Databases are told apart by URL, so two engines with the same URL count as one database.

### Fixes that change what you may observe

- `workspace.flush()` with a Redis store could look up the mirror under the wrong scope, find nothing, and return `True` without writing. It now loads the mirror from the key the index points at.
- After a checkpoint inserted new files or directories, the workspace stayed marked dirty for good, so the background worker kept re-queuing it. The dirty marks are now cleared.
- `write` and `edit` run under the workspace lock from start to finish. A background checkpoint can no longer land between the steps of a `write` that creates parent directories (which could fail with `invalid virtual parent`).
- `configure_vfs_dependencies` now stops the background workers of the previous configuration.
- In a process using two databases, checkpoints and command logs of the second database's workspaces were written to the first. They now go to their own database.
- A command log that cannot be written is still dropped, but now logs a WARNING on `iruka_vfs.service_ops.state`.

These limits change behaviour for existing hosts: a write past 8 MiB that used to succeed now fails, output past 100000 characters is cut, the outline is cut at 80 lines, nested-repetition search patterns are refused, and a workspace past 10000 nodes or 64 MiB of content can no longer grow. Set the matching variable to `0` to get the old behaviour.

## Shell Additions

- `sed -n 'START,ENDp' <file>` prints an inclusive line range. No other `sed` form is supported.
- `tail [-n <count>] [file...]` prints the last lines, with the same options as `head`.
- A command that exits non-zero is logged at `ERROR` on the `iruka_vfs.integrations.agent.shell` logger with the command, exit code, workspace, session, cwd, and stderr.

## Custom Repositories

`WorkspaceRepository` may offer `purge_workspace(db, *, workspace_id, tenant_key)`. Only the in-memory repository does; `close` treats a repository without it as durable and flushes instead of purging.

`NodeRepository` gained `bulk_create_nodes(db, *, tenant_key, workspace_id, payloads)`. The built-in SQLAlchemy, PostgreSQL, and in-memory repositories implement it. A host-supplied repository without it still works: `bootstrap_snapshot` falls back to `create_node` per node.

`NodeRepository` may offer `delete_nodes(db, *, tenant_key, workspace_id, node_ids)`: remove the rows with these ids, given so that a directory comes after everything inside it; ids without a row are ignored. The save calls it for files and directories removed since the last one. The built-in repositories implement it. Without it, each row is fetched with `get_node` and deleted through the session (`db.delete`), which needs a SQLAlchemy session.

`restore_nodes` on `NodeRepository` and `restore_session` on `SessionRepository` were optional from 0.2.2 to 0.3.0 and are no longer called: a workspace is published only after its rows are committed, so there is nothing to write again.
