# `iruka_vfs`

[中文说明](./README.zh-CN.md)

`iruka_vfs` is a standalone VFS runtime for agent-driven editing workflows.

It owns:

- workspace runtime state
- virtual files and directories
- shell sessions and command logs
- cache and checkpoint flow

It does not own host business concepts such as `Conversation`.

## Quick Start

Start with these two documents:

- architecture: [docs/architecture.md](docs/architecture.md)
- API integration and runtime profiles: [docs/api_integration.en.md](docs/api_integration.en.md)

If you only need integration guidance, read `docs/api_integration.en.md` first.

`redis` is an optional dependency. Install the extras your profile needs:

```bash
pip install iruka-vfs                      # ephemeral-local: no Redis, no database server
pip install "iruka-vfs[redis]"             # ephemeral-redis
pip install "iruka-vfs[redis,postgres]"    # persistent (the postgres extra installs psycopg 3; any SQLAlchemy driver works)
```

From a checkout the same extras work with `pip install -e ".[redis]"`. Using a Redis profile without the package raises a `RuntimeError` that names the extra. SQLAlchemy stays a required dependency: the ORM models and session types are used by every profile.

Development setup:

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -e .[dev]
python3 -m pytest
```

Quick sanity check:

```bash
python3 -m compileall iruka_vfs examples/standalone_sqlite_demo.py
```

## Runtime Profiles

| Profile | WorkspaceStateStore | VFSRepositories | External Dependencies | Recommended Use |
| --- | --- | --- | --- | --- |
| `persistent` | Redis | pgsql | Redis + PostgreSQL | production, durable state, recovery |
| `ephemeral-local` | local memory | memory | none | local dev, demos, lowest-friction setup |
| `ephemeral-redis` | Redis | memory | Redis | shared runtime state without database persistence |

Choose:

- `persistent` for durable production usage
- `ephemeral-local` for the lightest demo flow
- `ephemeral-redis` when you need shared runtime state but no PostgreSQL persistence

### When is a write durable?

With the built-in `persistent` profile, both modes commit changes to SQL before publishing the mirror to Redis. Choose when the main SQL tables must reflect those changes.

| `durability` | When the operation returns successfully | When the file, history and agent tables are current |
| --- | --- | --- |
| `"background"` (default) | One transaction has committed the pending edits to a recovery manifest and any associated node rows and written any events and command log to their own tables. | After the background checkpoint finishes or `workspace.flush(db)` returns `True`. |
| `"sync"` | SQL has committed the affected rows, events and command log together. | Immediately. |

```python
from iruka_vfs import build_profile_persistent_dependencies, configure_vfs_dependencies

configure_vfs_dependencies(
    build_profile_persistent_dependencies(settings=settings, durability="sync")
)
```

`VFSDependencies` and `build_profile_dependencies` accept the same argument. These guarantees require the built-in models and `pgsql` or `sqlalchemy` repository, Redis, and database transactions on independent connections. Use PostgreSQL or a file-backed SQLite database. Ephemeral profiles and custom adapters have their own persistence behaviour.

Both modes preserve file contents and versions, retained history, workspace metadata, working directories and named agents’ task guidance. Once Redis is available for locking and publication, the next workspace load repairs a missing or stale mirror from SQL. Live notifications can be lost. Use SQL replay to catch up.

**Every returned shell result has a positive `command_id`** pointing to its committed `virtual_shell_commands` row, including read-only commands and nonzero exits. A command chain and its changes commit together. An earlier step can succeed even when a later step fails. Each `shell.run(...)` inside `agent_session` commits separately. Budget for SQL checks on reads and a transaction for each host write and shell command.

If `iruka_vfs.WorkspaceDurabilityError` is raised, check `exc.committed` before retrying.

| Value | What to do |
| --- | --- |
| `False` | This operation did not commit. Resolve the cause and retry if appropriate. |
| `None` | The SQL outcome is unknown. Read the file and check its version before deciding whether to retry. |
| `True` | SQL committed. Read the workspace again to repair the mirror. Repeating an `append` can duplicate text. |

`flush()` cannot resolve an earlier ambiguous commit.

**Before upgrading either mode**, pause writes, confirm `workspace.flush(db)` on the old background version and stop all old processes. Install the six additional tables with `Base.metadata.create_all(engine)` from `iruka_vfs.sqlalchemy_models` or the [PostgreSQL migration](sql/virtual_fs_sync_postgresql.sql). To import old history and named agents, keep the complete Redis snapshot and follow the [upgrade guide](docs/api-upgrade-guide.md) before reopening workspaces.

## Repository Layout

```text
iruka_vfs_repo/
  iruka_vfs/
  examples/
  tests/
  docs/
  README.md
  HOST_ADAPTER.md
  pyproject.toml
```

See [`docs/architecture.md`](docs/architecture.md) for the current package layering and dependency direction.

The current refactor splits the package into:

- public entry points: `iruka_vfs/__init__.py`, `iruka_vfs/workspace.py`
- workspace facade and factory: `iruka_vfs/sdk/`
- orchestration layer: `iruka_vfs/service_ops/`
- execution internals: `iruka_vfs/runtime/`
- mirror, pathing, cache, and repository internals: `iruka_vfs/mirror/`, `iruka_vfs/pathing/`, `iruka_vfs/cache/`, `iruka_vfs/sqlalchemy_repo/`
- compatibility facades kept for older imports: `service.py`, `command_runtime.py`, `memory_cache.py`, `paths.py`, `sqlalchemy_repositories.py`, `workspace_mirror.py`

## Public API

Stable entry points:

- `iruka_vfs.build_profile_dependencies(...)`
- `iruka_vfs.build_profile_persistent_dependencies(...)`
- `iruka_vfs.build_workspace_seed(...)`
- `iruka_vfs.configure_vfs_dependencies(...)`
- `iruka_vfs.create_workspace(...)`
- `workspace.ensure(db)`
- `workspace.run(db, "...")`
- `workspace.agent_session(db)`
- `workspace.append(db, path, content)`
- `workspace.write(db, path, content, overwrite=True)`
- `workspace.edit(db, path, old_text, new_text, replace_all=False)`
- `workspace.read_file(db, path)` / `workspace.read_directory(db, path)`
- `workspace.file_tree(db, path="/workspace")`
- `workspace.flush()`
- `workspace.close(db)`
- `workspace.history(db, path)` / `workspace.restore(db, path, version)`
- `workspace.on_change(callback)` / `iruka_vfs.add_change_listener(callback)`
- `workspace.read_changes(db, *, after=0, limit=100)` and `workspace.deliver_changes(db, *, consumer, callback, limit=100)`
- `workspace.recover_change_cursor(db, *, expired, resume_from)` for an expired named consumer
- `iruka_vfs.list_dead_letter_workspaces()` / `iruka_vfs.retry_dead_letter_workspace(workspace_id)`
- `iruka_vfs.service.snapshot_virtual_fs_cache_metrics()`

Minimal setup:

```python
from iruka_vfs import build_profile_dependencies, configure_vfs_dependencies

configure_vfs_dependencies(
    build_profile_dependencies(
        settings=settings,
        runtime_profile="ephemeral-local",
    )
)
```

## Integration Model

The recommended integration pattern is:

1. Configure dependencies once at process startup
2. Build one workspace handle for one agent
3. Seed the workspace with `workspace_files`
4. Call `workspace.run(db, "...")` for command execution
5. In background mode, check `workspace.flush()` when other systems need the main SQL tables up to date

See:

- [`HOST_ADAPTER.md`](HOST_ADAPTER.md) for the host adapter contract
- [`docs/api_integration.en.md`](docs/api_integration.en.md) for API usage, Redis, memory, and pgsql integration details

## Agent Integration

The recommended way to integrate with an agent runtime is:

1. Configure dependencies once at process startup
2. Build one `VirtualWorkspace` handle for one agent execution context
3. Optionally call `workspace.ensure(db)` to materialize the workspace up front (`workspace.bootstrap_snapshot(db)` does the same with batched inserts for seeds with many files)
4. Run commands with `workspace.run(db, "...")`
5. Use `workspace.write(...)`, `workspace.edit(...)`, `workspace.read_file(...)`, `workspace.read_directory(...)`, and `workspace.file_tree(...)` for host-side file access
6. In background mode, check `workspace.flush()` to confirm the final checkpoint

In background mode, `run` requests a checkpoint after each command. An `agent_session` requests one at the end of the block. If `flush()` returns `False`, the worker retries the checkpoint. With the built-in persistent profile, each command has already committed its own SQL transaction.

```python
with workspace.agent_session(db) as shell:
    shell.run("cat /workspace/files/document_123.md")
    shell.run("edit /workspace/files/document_123.md --find foo --replace bar")
# Background mode requests a checkpoint here even if the block raised.
```

For a turn spanning several requests, call `workspace.bash(db, "...")` per command. In background mode, call `workspace.flush()` at the end and check its result. See the [upgrade guide](docs/api-upgrade-guide.md).

Several agents can share one workspace. Give each a name and it gets its own working directory and task guidance, on the same files:

```python
workspace.run(db, "cd drafts && ls", agent="writer")
workspace.run(db, "grep -rn TODO .", agent="reviewer")      # still in /workspace
with workspace.agent_session(db, agent="writer") as shell:  # back in /workspace/drafts
    shell.run("cat outline.md")
```

Both persistent modes save a named agent’s state when `cd` or a verification read changes it, even if no file changes. Reopening the workspace restores that state. If the directory was deleted, the agent returns to `/workspace`.

Agents and host writers share a workspace lock. Threads and processes can issue commands concurrently, and the workspace applies them one at a time. `enter_agent_mode` and `enter_host_mode` are deprecated.

In background mode, `workspace.ensure(db)` starts the checkpoint worker automatically.

The virtual shell also provides a built-in `help` command. If the agent needs to re-check the supported surface at runtime, call `workspace.run(db, "help")` and read `stdout` or `artifacts["supported_commands"]`. Each bash result also includes `workspace_outline`, `workspace_bootstrap`, `unique_filename_index`, `path_shortcuts`, and `discovery_hint` for path discovery, plus `task_guidance`, `verification_hint`, and `modified_paths` for long-horizon verification before the final answer. Parse failures also expose a structured `artifacts["parse_error"]` object, including explicit rewrite templates for unsupported multi-heredoc write chains.

Recommended minimal agent prompt:

```text
You are in a virtual workspace, not a full OS shell.

Use workspace.run(db, "...") with only these commands:
pwd, cd, ls, cat, nl, find, rg, grep, status, verify, wc, mkdir, touch, cp [-r], mv, rm [-r] [-f], rmdir, head, tail, sort, uniq, cut, tr, sed, awk (computes and prints; no files, commands or own functions inside the program), diff, tee, basename, dirname, edit, patch, tree, xargs, echo, printf, true, false, test, help
Use `ls -l` when you need type/size/version/mtime.
For plain names, `command ls docs` sorts by name, hides dotfiles and omits directory slashes.
For paths like `docs/a` and explicit line numbers, use `command grep -rn needle docs`. Directory search needs `-r`.
Only `command ls` and `command grep` accept this prefix. Both stay inside the virtual shell.
When you know a filename but not its exact path, start with `find /workspace -name <name>`.
When the path is unknown, prefer: `find /workspace -name <name>` -> `cat` -> `edit` / `patch`.
With `find`, `!` binds before AND, then OR. Group alternatives before a single final action, e.g. `find . -type f \( -name '*.tmp' -o -name '*.bak' \) -print`.
When you need per-file match counts, prefer `grep -c <pattern> <path>` or `rg -c <pattern> <path>`.
When you need line-numbered matches, prefer `grep -n <pattern> <path>`.
To read part of a long file, use `sed -n 'START,ENDp' <file>` (inclusive line range; no other sed forms), or `tail -n <count> <file>` for the newest lines.
For file-management steps, `mv` replaces an existing file as a shell does (`mv -n` keeps it; the replaced text stays in the file history), while `cp` and `>` refuse to replace one (`>|` overwrites).

Write rules:
- stay under /workspace
- > does not overwrite existing files
- >| overwrites explicitly
- >> appends
- for multi-line file creation, you may use: cat <<'EOF' > /workspace/file ... EOF
- `edit` / `patch` also accept a single heredoc input
- one raw command must not chain multiple heredoc write blocks; split them with `;` or `&&`
- `cmd || other`, `2>/dev/null`, and groups `( a; b )` / `{ a; b; }` (optionally followed by `| cmd` or `> file`) are supported
- avoid unsupported syntax such as `&>`, `$(...)` and backtick command substitution

Before finishing a multi-file task:
- optionally run `status`
- inspect `task_guidance["verification"]["pending_verification_paths"]`
- or run `verify`
- run the suggested `cat ...` readback
- reuse `modified_paths` or `task_guidance["verification"]["changed_paths"]` in the final answer

If you are unsure what is supported, run: help
```

The following call path shows the built-in persistent profile in background mode.

```text
create_workspace(...)
  -> sdk.workspace_factory.create_workspace(...)
  -> VirtualWorkspace

VirtualWorkspace.run(...)
  -> integrations.agent.shell.run_virtual_bash(...)
  -> mirror.mutation.execute_workspace_mirror_transaction(...)
  -> runtime.executor.run_command_chain(...)
  -> mirror.durability._save_changes(...)          # commit pending edits, events and command log
  -> store.set_workspace_mirror(...)               # publish changed state
  -> VirtualWorkspace.flush(db)

VirtualWorkspace.flush(db=None)
  -> service_ops.file_api.flush_workspace(...)
  -> mirror.serialization.peek_workspace(...)
  -> mirror.background.validate_background(...)     # check SQL even if Redis looks clean
  -> mirror.checkpoint.run_checkpoint_cycle(...)
  -> mirror.checkpoint.flush_workspace_mirror(...)
```

## Ideal SDK Shape

```python
from iruka_vfs import build_workspace_seed, create_workspace

workspace = create_workspace(
    workspace=workspace_model,
    tenant_id="tenant-a",
    workspace_seed=build_workspace_seed(
        runtime_key="conv:1001",
        tenant_id="tenant-a",
        workspace_files={
            "/workspace/files/document_123.md": load_document_text(),
            "/workspace/docs/brief.md": "# Brief\n\nSeeded from Python.\n",
            "todo.txt": "- inspect outline\n",
        },
    ),
)

workspace.ensure(db)
workspace.write(db, "/workspace/docs/generated.md", "hello from host")
workspace.edit(db, "/workspace/docs/generated.md", "hello", "hello again")
content = workspace.read_file(db, "/workspace/docs/brief.md")
files = workspace.read_directory(db, "/workspace/docs")
tree = workspace.file_tree(db, "/workspace/docs")
result = workspace.run(db, "cat /workspace/files/document_123.md")
if not workspace.flush():
    raise RuntimeError("Workspace save is unconfirmed")
```

Reuse the handle across turns for the same workspace. Give each concurrent caller its own database session.

`create_workspace(...)` takes a generic `workspace_seed`. Build it with `build_workspace_seed(...)` and put all initial files into `workspace_files`.

Durable workspaces remember which seed paths have already been imported. After a saved move or deletion, reopening the workspace or rebuilding an expired Redis mirror leaves the old path absent. To put a file back, write it explicitly.

In background mode, use the workspace API to read changes before the next checkpoint. A direct query of `virtual_file_nodes` can still show earlier content.

### Live Feeds And Teardown

The host can write while agents work: `write`, `edit` and `append` each run under the workspace lock, so none of them interleaves with a running command. `append` is the one made for feeding a file, because it reads, joins and writes back in one step.

```python
with workspace.agent_session(db) as shell:
    workspace.append(db, "/workspace/meeting/transcript.md", "[00:41] Dana: ship it Friday\n")
    shell.run("tail -n 20 /workspace/meeting/transcript.md")
```

The read-modify-write happens under the workspace lock, so an append cannot interleave with a running command, and concurrent appends lose nothing. `append` takes any path under `/workspace` and creates the file and its parent directories when they do not exist.

`workspace.close(db)` releases the live mirror and its caches. With a durable repository it saves every batch first. If saving fails or new changes are pending at release, it raises and keeps the live state. Stop writers, address any save error and retry on the same handle. With in-memory repositories (`ephemeral-local`, `ephemeral-redis`), closing discards the nodes, session and command logs. Reopen with a new handle after a successful close.

Built-in SQL logs keep the newest `VFS_COMMAND_LOG_MAX_ENTRIES` commands per tenant and workspace across all sessions (default `10000`, `0` for unlimited). The next command prunes older rows in its own transaction. Archive existing logs before upgrading if you need a longer audit trail. The in-memory command log keeps the newest `VFS_IN_MEMORY_COMMAND_LOG_MAX` entries (default 2000).

In background mode, a successful `ensure(db)` prepares the database connection factory used by later `workspace.flush()` calls.

If a fresh handle is used only to save, call `workspace.flush(db)` first. An unbound `flush()` logs a warning and returns `False`, even if another handle in the process already uses that database. After `ensure(db)` or another call that binds the handle, `flush()` uses the same database. Passing a different database to the bound handle raises `ValueError`.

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

### Large Redis mirrors

At `VFS_REDIS_SHARD_MIN_NODES` nodes (default `4096`), the built-in `VFSFileNode` model stores nodes, paths and directory indexes in versioned Redis hash fields. New writes selectively compress node and path shards. A cold read fetches the complete snapshot and decodes shards on access. Later reads verify versions and fetch only missing or changed shards. Small trees and custom node models keep the previous format.

| Setting | Effect |
| --- | --- |
| `VFS_REDIS_SHARD_MIN_NODES=0` | Disable new sharded writes. Existing sharded mirrors remain readable by this version. |
| `VFS_REDIS_SHARD_CACHE_BYTES=33554432` | Default per-process cache budget, measured in uncompressed serialized UTF-8 bytes. Decoded objects can use more memory. Set to `0` to disable reuse. |

Deploy the same version to every process. Older clients may be unable to read the new shards. Follow the [upgrade guide](docs/api-upgrade-guide.md) before downgrading.

### Redis key expiry

With a Redis state store, a workspace's mirror keys expire after `VFS_REDIS_MIRROR_TTL_SECONDS` (default 7 days) without a write. A workspace that was never closed therefore stops taking up Redis memory on its own.

- Only clean mirrors expire by TTL. Pending changes and unconfirmed checkpoints keep their keys without a TTL. Protect Redis from eviction, especially for configurations that lack SQL recovery.
- Every write to the mirror renews the timer.
- With the `persistent` profile an expired mirror is rebuilt from the database on the next call.
- With `ephemeral-redis` the repository lives in one process's memory. After expiry, only that process can still rebuild the workspace; for any other process it is gone.
- Set the variable to `0` to keep mirrors until `close`.

`workspace.close(db)` is still the right way to end a workspace. Expiry is the safety net for the ones that were abandoned.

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
- `restore` writes the old content as a new version, so a restore can itself be undone. It is a host write and follows the same mode rules as `edit`. Restoring the current version changes nothing; an unknown version raises `LookupError`.
- Both built-in SQL + Redis modes preserve retained history across `close(db)`, mirror expiry and `refresh(db)`. Sync loads old versions on demand. Background saves them in its SQL recovery record until the final checkpoint batch updates `virtual_file_versions`. Deleting a file removes its history, even if you reuse the path.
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

Call `deliver_changes` again to process another batch. It runs a synchronous callback for each event and commits the consumer’s cursor after each normal return. Raise an exception on failure. Delivery stops, the exception propagates and the same consumer resumes at the unconfirmed event on its next call. Each name has an independent cursor in this workspace.

**Delivery is at least once within the retained window.** A crash before acknowledgement or concurrent calls with the same consumer name can repeat a callback. Deduplicate by `event_id`.

**Retention limits replay.** Each workspace keeps the most recent `VFS_CHANGE_JOURNAL_MAX_EVENTS` events (default `10000`, `0` for unlimited). The transaction adding events trims old metadata even when consumers are behind. Events contain no file bodies. Acknowledging events and closing the handle leave the journal intact. The limit applies only to change events.

A new or slow consumer that missed an event gets `iruka_vfs.ChangeHistoryExpired`. For `read_changes`, use `after=exc.earliest_sequence - 1` to read the retained window. For `deliver_changes`, explicitly call `workspace.recover_change_cursor(db, expired=exc, resume_from="earliest")` to replay it, or rebuild your consumer and use `"latest"` to skip through the last event the exception identified. See the [recovery example](docs/api-upgrade-guide.md#replaying-changes-from-sql).

### Request transactions and checkpoints

Setup, checkpoints and both persistent write modes use their own database connections. Avoid holding locks in your request transaction on rows these operations need.

- **Commit the workspace row before `ensure()` / `bootstrap_snapshot()`.** The workspace is set up on a connection of the library's own: its directories, seed files and shell session are inserted and committed there, and only then does the workspace become usable. That connection cannot see a row your session has added but not committed, and `ensure()` then raises `iruka_vfs.WorkspaceNotCommittedError`. What `ensure()` wrote stays if your request is rolled back afterwards; a later `ensure()` finds it and adds nothing.
- Before creating or rebuilding a mirror, commit or roll back any edits to the workspace row’s `metadata_json`. If SQLAlchemy still tracks pending metadata changes, `ensure(db)`, `bootstrap_snapshot(db)` and `refresh(db)` raise `WorkspaceNotCommittedError` to protect those edits.
- `refresh(db)` rebuilds the mirror from committed SQL data, including pending edits in the built-in background recovery record. For old versions or adapters with unsaved Redis-only edits, confirm `flush(db)` before refreshing.
- Both built-in persistent modes require independent connections. For other profiles that share a SQLite connection, finish host writes before setup, refresh or flush. Checkpoints and a `flush()` without an argument cannot inspect the request session.
- The library saves file changes, the default working directory and workspace metadata independently of your request. Rolling back the request leaves committed VFS changes in place.
- On PostgreSQL the setup and every checkpoint wait at most `VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS` (default 3000, `0` = no limit) for a row another transaction holds. A checkpoint then logs `checkpoint postponed` on `iruka_vfs.mirror.checkpoint` and is retried, instead of blocking the workspace; `ensure()` raises the database's lock-timeout error. Either means a request has changed the workspace row, or selected it `FOR UPDATE`, and not committed.
- On SQLite with a database file, a request that has written anything and not committed keeps the setup connection out until SQLite's busy timeout: commit before `ensure()`.
- In background mode, writes within `VFS_CHECKPOINT_DEBOUNCE_SECONDS` of the first change share a scheduled checkpoint. `flush()` requests an immediate save.

### Cost per operation

This example uses an in-memory repository and a 201-file, 500 KB workspace on one machine. The medians in milliseconds exclude SQL commit latency.

| operation | local memory | Redis (same host) |
|---|---|---|
| `cat` of a small file, inside `agent_session` | 0.10 | 4.4 |
| `echo … >>` a small file | 0.16 | 6.7 |
| `edit` in a 100 KB file | 0.15 | 8.9 |
| `grep -l` over 200 files | 2.4 | 8.1 |
| `workspace.append` (host) | 0.06 | 6.7 |
| `workspace.write` of a new file | 0.11 | 20 |
| `workspace.run` (one command, then a save with nothing to save) | 0.12 | 4.5 |

These are with `guidance="compact"`; the default `"full"` adds about 2 ms per command on Redis for the outline. With 1,001 files (2 MB) the Redis column is roughly 15 ms per command, `workspace.run` included.

- The local mirror updates path and directory indexes only for the affected entries and tracks total UTF-8 bytes incrementally.
- Redis directory reads and outlines each use one snapshot. The built-in node model creates objects on first access. Custom node constructors run for every row.
- These timings use in-memory repositories. Both persistent modes commit each command to SQL, including reads. In background mode, `agent_session` groups the final checkpoint across commands.
- `python scripts/bench_operations.py [--store redis --redis-url …] [--files N] [--guidance full]` reproduces the table on your machine. It needs no database.
- `python -m benchmarks.agent_tasks --provider … --model …` measures how well a model works in the shell (pass rate, clean rate, kinds of failed commands), on its own 26 tasks or, with `--suite mcpmark`, on MCPMark's 40 filesystem tasks. See [docs/model-benchmark.md](docs/model-benchmark.md).
- `python -m benchmarks.performance` times the shell against bash on your computer, shows how it scales with files and threads, and lists where the same command behaves differently. See [docs/performance-benchmark.md](docs/performance-benchmark.md).
- `VFS_REDIS_LOCK_RETRY_SECONDS` (default 0.01) is how long a caller sleeps between attempts while another caller, usually a checkpoint, holds the lock.

### Dead-lettered checkpoints

A workspace whose background checkpoint fails `VFS_CHECKPOINT_MAX_FAILURES` times (default 5, about 4 seconds with the default delays) is dead-lettered. Changes awaiting a save or commit confirmation stay in the live mirror, and its Redis keys have no TTL. The worker then tries it again every `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS` (default 60), and it leaves the list once a try succeeds, so an outage that ends needs no action. `0` switches the automatic retry off.

On PostgreSQL, a checkpoint that failed only because a row lock of another open transaction was in its way is not counted: it is retried every few seconds for `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS` (default 600), and only after that do its failures count towards the limit. `0` counts them from the first one.

Other failures are retried with a growing delay (`VFS_CHECKPOINT_RETRY_BASE_SECONDS` to `VFS_CHECKPOINT_RETRY_MAX_SECONDS`) and counted.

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

### Recovering an interrupted background checkpoint

In the built-in persistent profile each background write replaces the pending edits in `virtual_background_writes` for that workspace. Each checkpoint batch commits its file changes and updates the remaining edits together. The final batch removes the recovery row. If a worker dies after SQL commits, the next checkpoint can use the SQL receipt to reuse the assigned node IDs.

After losing Redis or restoring an old snapshot, reconnect to the same database and call `workspace.ensure(db)` or read the workspace. The library rebuilds from the checkpointed tree and the pending SQL record. To bring the file, history and agent tables up to date, check that `workspace.flush(db)` returns `True`. Retry a failed checkpoint after resolving its cause. Repeating the original command can duplicate its effects.

The receipt alone cannot restore file contents. Older versions and adapters without a SQL recovery record still need the original mirror to recover pending edits.

In `iruka_vfs.service.snapshot_virtual_fs_cache_metrics()`, `checkpoint_recovered` counts previously committed batches confirmed on retry. `checkpoint_orphan_requeue` counts missing queue entries restored by the worker. These counters are local to the process and reset when dependencies are reconfigured.

**Upgrade all writers together.** The new version reads older Redis mirrors. An old process can overwrite a pending batch ID. Follow the [upgrade guide](docs/api-upgrade-guide.md) before rolling out a new mode or Redis format.

### More than one process

Several processes may share Redis and a database under `persistent`. In background mode their workers share one queue. In sync mode each process checks SQL directly and skips the checkpoint worker.

- In background mode, a new process checks the Redis mirror against SQL and recovers pending edits when needed.
- Processes that set up one new workspace at the same moment do it once: the first builds the mirror under the workspace lock, the others wait (up to `VFS_BOOTSTRAP_LOCK_WAIT_SECONDS`, default 120) and use it.
- A workspace becomes visible to other processes only after its rows are committed. A process that dies while setting one up leaves either nothing or complete rows, and the next `ensure()` carries on from what is there.
- If a checkpoint needs a missing row, `flush()` returns `False` and logs `WorkspaceRowsMissing`. Pause writers and compare the database, recovery record and live mirror before attempting repairs.
- After a crash, another worker can resume from Redis. Workers requeue checkpoints more than `VFS_CHECKPOINT_ORPHAN_SECONDS` (default 15) overdue. Set it to `0` to disable this check.
- At a normal interpreter exit the worker gets up to `VFS_CHECKPOINT_EXIT_WAIT_SECONDS` (default 5) to finish the checkpoint it is writing, so it does not leave the workspace locked until the lock expires. A killed process cannot do that; its lock runs out after `VFS_REDIS_LOCK_TIMEOUT_SECONDS`.
- A worker that only saves changes from other processes should call `workspace.flush(db)` on a new handle. The library uses `db` to identify the database and writes through its own connection.
- Calls on one workspace may come from several threads or processes at once; they take the workspace lock in turn. What the library does not do for you is merge intent: two agents that both rewrite the same file with `>|` leave the later one's text (the earlier is in the file history), while `edit` and `patch` fail when the text they expect is no longer there.

### More than one database

A process can use several databases with one Redis. Checkpoints and command logs follow the database bound to the handle. Databases are identified by URL, except that in-memory SQLite databases use the SQLAlchemy engine identity. With in-memory repositories, a bare `sqlite://` remains a shared placeholder so workers can use the same Redis mirror.

## Host File API

Besides `workspace.run(...)`, the host can manage virtual workspace files directly through Python APIs.

- `build_workspace_seed(..., workspace_files={path: content, ...})`
- `workspace.write(db, path, content, overwrite=True)`
- `workspace.append(db, path, content)`
- `workspace.edit(db, path, old_text, new_text, replace_all=False)`
- `workspace.read_file(db, path)`
- `workspace.read_directory(db, path, recursive=True)`
- `workspace.file_tree(db, path="/workspace")`

Rules:

- Relative paths are resolved under `/workspace`
- Parent directories are created automatically on write
- Paths must stay under `/workspace`
- `write(...)` creates the file or replaces its whole content, and returns `{operation, path, version, created, bytes_written}`
- `edit(...)` requires `old_text` to match exactly once unless `replace_all=True`, and returns `{operation, path, version, replacements}`
- `read_directory(...)` returns a `{virtual_path: content}` mapping from one snapshot, sorted by path
- `file_tree(...)` returns nested `{path, name, type, children}` nodes, directories first
- every one of these may be called at any time, also while agents run commands

Overwrite confirmation rules:

- `workspace.write(...)` replaces an existing file by default; pass `overwrite=False` to get `FileExistsError` instead and leave the file untouched
- shell redirect `>` also fails with a structured conflict payload when the target file already exists
- shell redirect `>|` is the explicit overwrite form

## Workspace Lifecycle

One virtual workspace is one tree of files. One agent can own it, or several can share it, each under its own `agent=` name; their commands are applied one at a time.

Recommended rules:

- several agents on one workspace: give each its own `agent` name, and its own database session per thread
- callers that share a name (or pass none) share one working directory: do not run those concurrently if they use `cd` and relative paths
- keep database sessions request-scoped rather than storing a long-lived `Session` inside a reusable workspace object
- treat the persistence target as stable for one workspace handle; after first use, do not switch that handle to a different database
- in background mode, check `workspace.flush()` at turn end or another required save point
- call `workspace.close(db)` when the workspace's life ends, so its live state is released

In practice, the safest facade is a lightweight workspace object that stores identifiers and seed config, while each command call receives the current request's DB session.

What changed between versions, and what to check when upgrading, is in [CHANGELOG.md](CHANGELOG.md).

## Local Install

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Demos

Run the minimal demo from the repository root:

```bash
python examples/standalone_sqlite_demo.py
```

The demo uses:

- local SQLite
- demo SQLAlchemy models
- an in-memory fake Redis

It creates one workspace, seeds files into the VFS, runs `cat` and `edit`, and then flushes the workspace.

## Tests

```bash
pip install -e ".[dev]"
python -m pytest -q
```

The unit suite runs without external services. Set both URLs to include PostgreSQL, Redis and the crash recovery scenarios.

```bash
export VFS_TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/db
export VFS_TEST_REDIS_URL=redis://localhost:6379/0
python -m pytest -q
```

The integration tests use isolated schemas or key namespaces and clean them up afterwards. With just `VFS_TEST_REDIS_URL`, the crash tests run against SQLite.

Web demo:

```bash
python examples/vfs_web_demo.py --host 127.0.0.1 --port 8765
```

The web demo can switch between:

- `persistent`
- `ephemeral-local`
- `ephemeral-redis`
