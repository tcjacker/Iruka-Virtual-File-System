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
5. Call `workspace.flush()` at a clear durability boundary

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
6. Call `workspace.flush()` at an explicit durability boundary

`run` executes the command and saves the workspace. That is fine for an occasional command. For an agent turn with many commands, use a session, which saves once at the end:

```python
with workspace.agent_session(db) as shell:
    shell.run("cat /workspace/files/document_123.md")
    shell.run("edit /workspace/files/document_123.md --find foo --replace bar")
# saved here, also if the block raised
```

When one agent turn spans several requests or DB sessions and no single `with` block can stay open, call `workspace.bash(db, "...")` per command, which does not save, and `workspace.flush()` at the end. See [docs/api-upgrade-guide.md](docs/api-upgrade-guide.md).

Several agents can share one workspace. Give each a name and it gets its own working directory and task guidance, on the same files:

```python
workspace.run(db, "cd drafts && ls", agent="writer")
workspace.run(db, "grep -rn TODO .", agent="reviewer")      # still in /workspace
with workspace.agent_session(db, agent="writer") as shell:  # back in /workspace/drafts
    shell.run("cat outline.md")
```

Commands of all agents, and host writes, run one at a time under the workspace lock, in the order they arrive; threads and processes may call at the same time. There are no access modes any more: `enter_agent_mode` / `enter_host_mode` only warn and save.

For host-side durability, `workspace.ensure(db)` also initializes the checkpoint persistence precondition used by `workspace.flush()`. After a normal `ensure(db)`, the host path does not need to initialize checkpoint worker state manually.

The virtual shell also provides a built-in `help` command. If the agent needs to re-check the supported surface at runtime, call `workspace.run(db, "help")` and read `stdout` or `artifacts["supported_commands"]`. Each bash result also includes `workspace_outline`, `workspace_bootstrap`, `unique_filename_index`, `path_shortcuts`, and `discovery_hint` for path discovery, plus `task_guidance`, `verification_hint`, and `modified_paths` for long-horizon verification before the final answer. Parse failures also expose a structured `artifacts["parse_error"]` object, including explicit rewrite templates for unsupported multi-heredoc write chains.

Recommended minimal agent prompt:

```text
You are in a virtual workspace, not a full OS shell.

Use workspace.run(db, "...") with only these commands:
pwd, cd, ls, cat, nl, find, rg, grep, status, verify, wc, mkdir, touch, cp [-r], mv, rm [-r] [-f], rmdir, head, tail, sort, uniq, cut, tr, sed, awk (computes and prints; no files, commands or own functions inside the program), diff, tee, basename, dirname, edit, patch, tree, xargs, echo, printf, true, false, test, help
Use `ls -l` when you need type/size/version/mtime.
When you know a filename but not its exact path, start with `find /workspace -name <name>`.
When the path is unknown, prefer: `find /workspace -name <name>` -> `cat` -> `edit` / `patch`.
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
- do not generate real-shell extras such as: general `||`, <, <<<, 1>, general 2>, &>, $(...), `...`

Before finishing a multi-file task:
- optionally run `status`
- inspect `task_guidance["verification"]["pending_verification_paths"]`
- or run `verify`
- run the suggested `cat ...` readback
- reuse `modified_paths` or `task_guidance["verification"]["changed_paths"]` in the final answer

If you are unsure what is supported, run: help
```

The core call path is:

```text
create_workspace(...)
  -> sdk.workspace_factory.create_workspace(...)
  -> VirtualWorkspace

VirtualWorkspace.run(...)
  -> service.run_virtual_bash(...)
  -> integrations.agent.shell.run_virtual_bash(...)
  -> mirror.mutation.execute_workspace_mirror_transaction(...)
  -> runtime.executor.run_command_chain(...)
  -> VirtualWorkspace.flush(db)

VirtualWorkspace.flush(db=None)
  -> service.flush_workspace(...)
  -> service_ops.file_api.flush_workspace(...)
  -> mirror.serialization.peek_workspace(...)        # nothing unsaved: return here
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
workspace.flush()
```

This facade is intentionally lightweight. It can be reused across turns for the same agent/workspace identity, but it should not be used for concurrent command execution.

`create_workspace(...)` takes a generic `workspace_seed`. Build it with `build_workspace_seed(...)` and put all initial files into `workspace_files`.

In Redis-backed profiles, Redis is the runtime source of truth. In-process mirror objects are only short-lived working objects inside one transaction or command chain.
### Live Feeds And Teardown

The host can write while agents work: `write`, `edit` and `append` each run under the workspace lock, so none of them interleaves with a running command. `append` is the one made for feeding a file, because it reads, joins and writes back in one step.

```python
with workspace.agent_session(db) as shell:
    workspace.append(db, "/workspace/meeting/transcript.md", "[00:41] Dana: ship it Friday\n")
    shell.run("tail -n 20 /workspace/meeting/transcript.md")
```

The read-modify-write happens under the workspace lock, so an append cannot interleave with a running command, and concurrent appends lose nothing. `append` takes any path under `/workspace` and creates the file and its parent directories when they do not exist.

`workspace.close(db)` ends the workspace's life in this process: it removes the live mirror from the state store and clears the caches that reference it. With a durable repository it flushes first, and raises without releasing anything if that flush fails. With the in-memory repositories (`ephemeral-local`, `ephemeral-redis`) it drops the workspace's nodes, session, and command logs, because nothing else would ever free them. The handle is unusable afterwards.

The in-memory command log keeps the newest `VFS_IN_MEMORY_COMMAND_LOG_MAX` entries (default 2000).

On the host path, a successful `ensure(db)` also prepares the checkpoint persistence path used by later `workspace.flush()` calls.
The handle also binds to the first real persistence target it sees. After the first successful `ensure/read/write/run` with a real DB session, the same workspace handle must not be reused against a different database target.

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
- `restore` writes the old content as a new version, so a restore can itself be undone. It is a host write and follows the same mode rules as `edit`. Restoring the current version changes nothing; an unknown version raises `LookupError`.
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

### Request transactions and checkpoints

Checkpoints write to the database on a connection of their own, in the background and inside `flush()`. The request's session and the checkpoint therefore must not hold the same rows.

- **Commit the workspace row before `ensure()` / `bootstrap_snapshot()`.** The workspace is set up on a connection of the library's own: its directories, seed files and shell session are inserted and committed there, and only then does the workspace become usable. That connection cannot see a row your session has added but not committed, and `ensure()` then raises `iruka_vfs.WorkspaceNotCommittedError`. What `ensure()` wrote stays if your request is rolled back afterwards; a later `ensure()` finds it and adds nothing.
- The library writes nothing through your session, at setup or later: file changes, the working directory and the workspace metadata are all persisted by the checkpoint. A long request with many commands does not have to commit in between.
- On PostgreSQL the setup and every checkpoint wait at most `VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS` (default 3000, `0` = no limit) for a row another transaction holds. A checkpoint then logs `checkpoint postponed` on `iruka_vfs.mirror.checkpoint` and is retried, instead of blocking the workspace; `ensure()` raises the database's lock-timeout error. Either means a request has changed the workspace row, or selected it `FOR UPDATE`, and not committed.
- On SQLite with a database file, a request that has written anything and not committed keeps the setup connection out until SQLite's busy timeout: commit before `ensure()`.
- A write schedules its checkpoint `VFS_CHECKPOINT_DEBOUNCE_SECONDS` (default 0.2) ahead, and further writes in that window join it. A burst is saved once, and a steady stream is still saved every 0.2 s. `flush()` saves immediately.

### Cost per operation

Measured on one machine with a 201-file, 500 KB workspace (median, milliseconds); use it for proportions, not as a promise.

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

- With Redis the whole mirror is stored as one document, so each command reads and decodes the workspace once and writes it back if it changed. The cost grows with the size of the workspace, not of the file touched. Checking whether anything is unsaved reads only a small metadata key.
- `workspace.run` runs the command and saves; a save with nothing to save does no work. For more than one command, `agent_session` saves once at the end.
- `python scripts/bench_operations.py [--store redis --redis-url …] [--files N] [--guidance full]` reproduces the table on your machine. It needs no database.
- `python -m benchmarks.agent_tasks --provider … --model …` measures how well a model works in the shell (pass rate, clean rate, kinds of failed commands), on its own 26 tasks or, with `--suite mcpmark`, on MCPMark's 40 filesystem tasks. See [docs/model-benchmark.md](docs/model-benchmark.md).
- `python -m benchmarks.performance` times the shell against bash on your computer, shows how it scales with files and threads, and lists where the same command behaves differently. See [docs/performance-benchmark.md](docs/performance-benchmark.md).
- `VFS_REDIS_LOCK_RETRY_SECONDS` (default 0.01) is how long a caller sleeps between attempts while another caller, usually a checkpoint, holds the lock.

### Dead-lettered checkpoints

A workspace whose background checkpoint fails `VFS_CHECKPOINT_MAX_FAILURES` times (default 5, about 4 seconds with the default delays) is dead-lettered: its changes stay in the live mirror without reaching the repository, and its Redis keys do not expire while that is so. The worker then tries it again every `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS` (default 60), and it leaves the list once a try succeeds, so an outage that ends needs no action. `0` switches the automatic retry off.

On PostgreSQL, a checkpoint that failed only because a row lock of another open transaction was in its way is not counted: it is retried every few seconds for `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS` (default 600), and only after that do its failures count towards the limit. `0` counts them from the first one.

Other failures are retried with a growing delay (`VFS_CHECKPOINT_RETRY_BASE_SECONDS` to `VFS_CHECKPOINT_RETRY_MAX_SECONDS`) and counted.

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

### More than one process

Several processes may share one Redis and one database (the `persistent` profile). Each runs its own checkpoint worker; they take workspaces from one queue.

- A process that meets a workspace for the first time uses the mirror that is live in Redis as it is. It does not rebuild it from the database.
- Processes that set up one new workspace at the same moment do it once: the first builds the mirror under the workspace lock, the others wait (up to `VFS_BOOTSTRAP_LOCK_WAIT_SECONDS`, default 120) and use it.
- A workspace becomes visible to other processes only after its rows are committed. A process that dies while setting one up leaves either nothing or complete rows, and the next `ensure()` carries on from what is there.
- If the rows behind a live workspace disappear (the host deleted them, or the database was restored or failed over to a copy that did not have them yet), nothing is reported as saved: `flush()` returns `False`, the checkpoint logs an error naming the workspace, and it is dead-lettered. `refresh()` rebuilds the workspace from what the database holds; `close()` drops it.
- If a process dies, another one saves the changes it had not saved yet. A workspace whose checkpoint is more than `VFS_CHECKPOINT_ORPHAN_SECONDS` (default 15) overdue is put back into the queue by any worker; `0` turns that off.
- At a normal interpreter exit the worker gets up to `VFS_CHECKPOINT_EXIT_WAIT_SECONDS` (default 5) to finish the checkpoint it is writing, so it does not leave the workspace locked until the lock expires. A killed process cannot do that; its lock runs out after `VFS_REDIS_LOCK_TIMEOUT_SECONDS`.
- `flush()` writes through the calling process's own database connection. A process that has made no workspace call with a session on that database yet passes one: `workspace.flush(db)`. Nothing is written through `db`; it only tells which database. Without it `flush()` returns `False` there and logs why.
- Calls on one workspace may come from several threads or processes at once; they take the workspace lock in turn. What the library does not do for you is merge intent: two agents that both rewrite the same file with `>|` leave the later one's text (the earlier is in the file history), while `edit` and `patch` fail when the text they expect is no longer there.

### More than one database

A process may use several databases with one Redis. Checkpoints and command logs are written to the database the workspace was opened with. Databases are told apart by URL, so two engines with the same URL count as one database.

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
- `read_directory(...)` returns a `{virtual_path: content}` mapping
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
- call `workspace.flush()` explicitly at turn end or another clear durability boundary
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

The suite needs no database or Redis. Two files run against real services and are skipped unless their variable is set:

```bash
VFS_TEST_DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/db python -m pytest tests/test_pgsql_integration.py
VFS_TEST_REDIS_URL=redis://localhost:6379/0 python -m pytest tests/test_redis_integration.py
```

Both use a throwaway schema or key namespace and remove it afterwards. CI (`.github/workflows/ci.yml`) runs the suite on Python 3.11, 3.12 and 3.13, and these two files against PostgreSQL 16 and Redis 7.

Web demo:

```bash
python examples/vfs_web_demo.py --host 127.0.0.1 --port 8765
```

The web demo can switch between:

- `persistent`
- `ephemeral-local`
- `ephemeral-redis`
