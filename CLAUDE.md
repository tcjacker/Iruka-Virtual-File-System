# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

`iruka_vfs` is a Python 3.11+ library: a virtual filesystem runtime for agent-driven editing. A host application embeds it, gives an agent a `/workspace` tree, and lets it run a small set of shell-like commands against that tree. Live state is a per-workspace mirror held in a state store (Redis or in-process) and checkpointed to a repository (PostgreSQL/SQLAlchemy or in-memory).

## Commands

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"            # dev includes redis; add ",postgres" for the PostgreSQL integration test

python -m pytest -q                                              # whole suite, ~2s, no Redis or DB needed
python -m pytest tests/test_workspace_converged_api.py -q        # one file
python -m pytest tests/test_workspace_converged_api.py::SedRangeTest::test_sed_prints_inclusive_range

VFS_TEST_DATABASE_URL=<postgres-url> python -m pytest tests/test_pgsql_integration.py   # skipped unless set
VFS_TEST_REDIS_URL=<redis-url> python -m pytest tests/test_redis_integration.py         # skipped unless set

python examples/standalone_sqlite_demo.py                        # end-to-end: SQLite + in-memory fake Redis
python -m compileall iruka_vfs examples/standalone_sqlite_demo.py
```

There is no linter or formatter configured. For behavioural changes, run the suite and the standalone demo.

CI (`.github/workflows/ci.yml`) runs compileall, the suite and the standalone demo on Python 3.11–3.13, plus the two integration files against PostgreSQL 16 and Redis 7 service containers.

A test that asserts on dirty state or key TTLs must keep the checkpoint worker from starting, or the worker may flush between two assertions: use `without_background_checkpoints` from `tests/support.py`.

`benchmarks/agent_tasks` is the model benchmark (`python -m benchmarks.agent_tasks`, `docs/model-benchmark.md`): tasks with a check and a reference solution in `tasks.py`, model adapters in `providers.py`. `tests/test_model_benchmark.py` runs every reference solution, so a change to the command set that breaks one must fix the task in the same change. A real run calls a paid external API: ask first.

`--suite mcpmark` runs the 40 filesystem tasks of MCPMark (`mcpmark.py`; reference solutions in `mcpmark_reference.py`). Their texts, `verify.py` scripts and files are downloaded to the git-ignored `benchmark_data/` and pinned by SHA-256 in `mcpmark_manifest.json`, because the scripts run on this computer: read the changed scripts before moving the pin. Without the data `tests/test_mcpmark_benchmark.py` skips the reference run, so run it locally after a change to the command set.

`benchmarks/performance` (`python -m benchmarks.performance`, `docs/performance-benchmark.md`) times the shell against bash on this computer and compares behaviour; no model, no Redis, about half a minute. Commands for the computer come only from its `cases.py` and run in a temporary directory: never feed it commands from model reports. A difference that is intended gets a `by_design` reason there.

`scripts/` holds PostgreSQL benchmarks and profilers that need a real database and Redis, plus `bench_operations.py`, which needs neither (`--store redis --redis-url …` for the Redis numbers); run it before and after a change to the mirror or store hot path. `sql/virtual_fs_pg_search_indexes.sql` is the optional Postgres search index DDL.

## Architecture

### Dependencies and runtime profiles

The host calls `configure_vfs_dependencies(...)` once, usually with `build_profile_dependencies(settings=..., runtime_profile=...)`. `settings` needs `default_tenant_id`, `redis_key_namespace`, `redis_url`, `database_url`. ORM classes default to the ones in `sqlalchemy_models.py`; a host can pass its own.

`dependency_resolution.py` turns the profile into two backends, each overridable explicitly (`repository_backend`, `workspace_state_backend`, or by passing `repositories` / `workspace_state_store` objects):

| profile | repositories | workspace state store |
|---|---|---|
| `persistent` (default) | pgsql (`pgsql_repositories.py`, subclasses of `sqlalchemy_repo/`) | Redis |
| `ephemeral-redis` | in-memory | Redis |
| `ephemeral-local` | in-memory | local memory |

Dependencies are resolved lazily (`resolve_vfs_repositories()`, `get_vfs_dependencies()`; `service.py` still offers them through a module `__getattr__`), and the resolved repositories and store are cached in `runtime_state.py`. `configure_vfs_dependencies` clears that cache. Tests that switch profile also `importlib.reload` a fixed list of modules in `setUp` — copy that list (see `tests/test_ephemeral_local_flow.py`) or reuse the harness the way `tests/test_workspace_converged_api.py` does, rather than inventing a new setup.

### `service.py` is a compatibility facade

`service.py` re-exports the public functions and, under underscore aliases, most internal helpers (`service._resolve_path`, `service._write_file`, …). Nothing inside the package calls through it any more: each function imports what it needs from the module that defines it (`from iruka_vfs.pathing.resolution import resolve_path`). So a `patch.object(service, "_x")` changes nothing for internal callers; patch the defining module instead (`iruka_vfs.integrations.agent.shell.run_virtual_bash`, `iruka_vfs.integrations.agent.access_mode.set_workspace_access_mode`, …). The aliases stay for hosts, `examples/` and `scripts/` that still read them. The one thing still read from the module is `service._redis_client`, an override `get_redis_client` looks up.

Most of those imports sit inside the function, not at the top of the file, for two reasons: import cycles between the layers (`tests/test_import_cycles.py`), and the tests that `importlib.reload` a fixed list of modules, where a name bound at import time would keep pointing at the old module. Keep a new cross-layer import inside the function unless the target is a leaf (`constants`, `models`, `timeutil`, `errors`, `parse_errors`, `shell_lexer`).

The flat modules `paths.py`, `memory_cache.py`, `sqlalchemy_repositories.py`, `command_runtime.py`, `workspace_mirror.py`, and `service_ops/access_mode.py` are thin re-exports of the subpackages.

### Layers

```text
sdk/                  VirtualWorkspace handle + create_workspace factory (public surface)
integrations/agent/   agent-facing shell entry, named agents, per-result guidance payloads
service_ops/          bootstrap, host file API, process-level state (workers, store, redis client)
runtime/              command execution: executor, fs commands, edit/patch, search, log shaping
mirror/               WorkspaceMirror: context, keys, indexes, mutation transactions, checkpoint/flush
workspace_state_store.py   RedisWorkspaceStateStore and LocalMemoryStateStore behind one Protocol
pathing/, cache/      path resolution over the mirror; in-memory content cache
sqlalchemy_repo/, pgsql_repositories.py, in_memory_repositories.py   implementations of repositories.py Protocols
```

`docs/architecture.md` has the full module tree and call paths.

### Request flow

1. `create_workspace(workspace=row, workspace_seed=build_workspace_seed(...))` returns a `VirtualWorkspace` holding the workspace row and a frozen `WorkspaceSeed` (`workspace_files` + metadata). It holds no DB session — every method takes the request's `db` — but it binds to the first persistence target it sees and rejects a different one later.
2. `ensure` (`service_ops/bootstrap.py`) creates the root, `/workspace`, and seed files node by node, then `_finalize_workspace_bootstrap` writes metadata, opens the shell session, builds a `WorkspaceMirror` (`models.py`), commits, and publishes the mirror to the state store. All of it goes through `_setup_session`: a session of the library's own on the engine behind the caller's `db`, never `db` itself (see "Setup commits first" below). `bootstrap_snapshot` does the same for a brand-new workspace with `NodeRepository.bulk_create_nodes`, one batch per tree level, and defers to `ensure` if nodes already exist. Seed files never overwrite existing content.
3. Commands and file calls change the mirror only, through `mirror/mutation.py` (`mutate_workspace_mirror`, `execute_workspace_mirror_transaction`), which takes the store's workspace lock, reloads the mirror, applies the change, and writes it back. With a Redis store, Redis is the source of truth and in-process mirror objects live for one transaction. New nodes get negative temp ids until a checkpoint inserts them and remaps the ids.
4. `mirror/checkpoint.py` persists dirty nodes, session, and metadata to the repository, from the debounced background worker or from `workspace.flush()`. Failures retry with backoff and end in a dead-letter set.

### Agents, saving, and the two API tiers

There are no access modes (removed after 0.3.0). Commands and host writes may be called at any time, from several threads or processes; each takes the workspace lock for its own duration. `integrations/agent/access_mode.py` only holds deprecated shims (`set_workspace_access_mode` warns and flushes, `get_workspace_access_mode` warns and answers `"host"`), and `enter_agent_mode` / `enter_host_mode` on the handle call them. `tests/test_service_ops_access_mode.py` pins that. Do not bring a mode check back: the lock is what keeps a host write out of a running command.

- **Named agents.** `run`, `bash`, `agent_session` and `run_virtual_bash` take `agent="name"` (`mirror/context.normalize_agent_name`). `run_virtual_bash` puts the name in the thread's context (`set_active_agent`, cleared in `finally`); `get_or_create_session` and `_mutate_cd` read it through `active_agent()`. A named agent's working directory and task-guidance state live in `mirror.agents[name] = {"cwd": node_id, "guidance": {...}}`; the caller without a name keeps `mirror.cwd_node_id` and `workspace_metadata[GUIDANCE_STATE_KEY]`. `mirror.agents` is serialized with the mirror and never written to the repository, so a rebuilt mirror starts every agent in `/workspace`; `mirror_cwd_node_id` also falls back there when the directory is gone. A checkpoint remaps temp ids in it. Anything new that is per agent goes into that dict, read through `agent_state`.
- **Converged API** (recommended): `run`, `agent_session`, `write`, `edit`, `append`, `read_file`, `read_directory`, `file_tree`, `ensure` / `bootstrap_snapshot`, `refresh`, `flush`, `close`. `run` and `agent_session` go through `VirtualWorkspace._saved_scope`: the body, then one `flush`, also when the body raised. If that flush raises, a failed body's exception wins (save error attached via `add_note`); a successful body raises the save error. `write`, `edit`, `restore` and `append` do not flush.
- `append` runs its read-modify-write inside `execute_workspace_mirror_transaction`, so it is atomic against a running command; `write` and `edit` run under the same lock but the caller's read of the old text is its own business. `close` (`service_ops/lifecycle.py`) deletes the mirror from the state store and clears the per-workspace caches; with repositories that offer `purge_workspace` (only the in-memory ones) it drops the data instead of flushing. A closed handle rejects everything but `flush` and `close`.
- **Explicit tier** (supported): `bash` per command, which never flushes, and `flush()` at the end. Needed when an agent turn spans several requests or DB sessions, so no `with agent_session` block can stay open — `examples/vfs_web_demo.py` and the benchmarks in `scripts/` work this way.
- **Removed in 0.3.0** (deprecated since 0.2.1): `access_mode`, `write_file`, `tree`, `create_workspace_handle`, `VirtualWorkspaceHandle`. `tests/test_workspace_converged_api.py::RemovedApiTest` pins that they stay gone; `docs/api-upgrade-guide.md` has the replacements.

### Command execution

`integrations/agent/shell.run_virtual_bash` (optionally as a named `agent`) runs `runtime/executor.run_command_chain` inside a mirror transaction, then attaches guidance fields (`workspace_outline`, `task_guidance`, `modified_paths`, …) built in `integrations/agent/guidance.py` from each command's artifacts, and logs the command (asynchronously by default; non-zero exits also go to the module logger at ERROR).

`shell_lexer.lex` scans a command once into tokens (word, operator, newline, heredoc with its body), each word carrying whether it was quoted, has an unquoted glob, or holds `$NAME` / `$(...)` a shell would expand. It is the only place that looks at quotes: `command_parser.py` works on tokens, so add syntax there by handling a token, never by scanning or regex-matching the command text again (that is how a quoted `|` or `>` used to be taken for an operator). `split_chain` cuts at top-level `&&`/`||`/`;`/newline into `{op, cmd}` pieces (`cmd` is source text, re-lexed by the next step; a heredoc body on later lines is appended to its piece); `|| true`, `|| :`, `|| help`, `|| echo text` after a command that starts a list stay inside that command, for the `ignored_error` artifacts. A group `( a; b )` / `{ a; b; }` stays one piece (`group_end`) and is run by `_run_group` in the executor (a `( )` group restores the working directory; a `| cmd` or `> file` after the group gets its output). `parse_pipeline_and_redirect_detailed` turns one piece into pipes, `>`/`>|`/`>>` redirects, `< file` (`parsed["stdin_path"]`), and the tails `2>/dev/null` and `2>&1`. A word with an unquoted `*`/`?` comes back as a `GlobToken`, which `tree_commands.expand_globs` replaces by the matching paths in `_run_single_command`. `$NAME` outside single quotes is refused (`unsupported_variable`), and `run_command_chain` refuses a chain containing `for`/`while`/`if`… before running any of it. Anything else yields a structured `parse_error` artifact (`parse_errors.py`) with a rewrite suggestion. To check a parser change against real input, compare old and new output over the commands in saved benchmark reports.

`exec_argv` is a hand-written dispatcher, not a real shell. Adding a command touches four places in `runtime/executor.py` and friends: the dispatcher branch, `HELP_TEXT`, the `supported_commands` list in the `help` branch (pinned by a test in `tests/test_ephemeral_local_flow.py`), and — if it reads or writes files — `_summarize_command` in `integrations/agent/guidance.py`, which decides from `artifacts["files"]` / `["path"]` whether the command counts as a read-back or a modification. A command that changes several paths reports them in `artifacts["written_paths"]` / `["removed_paths"]`, which `_summarize_command` reads first. The commands live in `runtime/fs_commands.py` (single-file `cp_single` / `mv_single`, head/tail, mkdir, touch), `runtime/tree_commands.py` (rm, rmdir, recursive cp, mv with several sources, ls, globs), `runtime/text_commands.py` over the pure functions in `runtime/text_tools.py` (cat, nl, wc, sort, uniq, cut, tr, sed, awk, diff, tee), `runtime/grep_command.py` (grep and rg) and `runtime/search.py` (find). `awk` is print-only on purpose, plus three whole-program forms matched by regex in `text_tools._awk_idiom` (gsub/sub then print, counting by key, a total); do not grow it into an interpreter. `sed` has no hold space, branches or `y`: both name what they support when asked for more. Writes are rejected outside `/workspace`.

### Keys, tenancy, background threads

- Store keys are `{namespace}:vfs:scope:{scope}:tenant:{tenant}:workspace:{id}:…` (`mirror/keys.py`). `scope` hashes the DB URL (or the engine identity for in-memory SQLite), so two databases sharing one Redis do not collide.
- Three daemon workers start lazily: async command-log writer (`service_ops/state.py`), checkpoint worker (`mirror/checkpoint.py`, started from `ensure`), memory-cache flusher (`cache/worker.py`). Each uses a sessionmaker bound to the engine of the first `db` it saw. `configure_vfs_dependencies` bumps `runtime_state.worker_generation`; the checkpoint worker and cache flusher exit when they see it change (within one poll interval), and the next `ensure` starts new ones.
- Checkpoint and command-log session makers are kept per scope (`runtime_state.workspace_checkpoint_session_makers`, `service_ops/state._log_session_makers`), registered by `ensure_workspace_checkpoint_worker(engine, scope_key)` / `ensure_async_log_worker(engine, repositories, scope_key)`. A scope nobody registered falls back to the first engine only while no scope is registered at all; otherwise the checkpoint is requeued for another process. Scope comes from the DB URL, so two `sqlite://` engines share one (use `sqlite:///:memory:` in tests that need two).
- `mutate_workspace_mirror` renews the Redis lock before each store write and raises `WorkspaceLockLostError` if it had expired; `flush_workspace_mirror` re-acquires instead. `set_workspace_mirror` writes through one `pipeline(transaction=True)`.
- `file_history.py`: `_mutate_write_file` records the replaced content on `mirror.file_history` (node id → versions), capped by `VFS_FILE_HISTORY_MAX_VERSIONS` / `_MAX_CHARS`; a checkpoint remaps its temp ids. It is never written to the repository. The Redis store keeps it under `…:mirror-history`, written only when `mirror.history_dirty`. `workspace.history` / `restore` read it.
- `change_events.py`: the `_mutate_*` functions in `runtime/filesystem.py` queue events on `mirror.pending_events`; `mutate_workspace_mirror` delivers them to listeners after the store write (and drops them if the mutation raised). The Redis store also publishes them inside the same pipeline. Both modules are flat on purpose: `iruka_vfs/__init__` imports them, and importing anything under `mirror/` would pull in the checkpoint machinery.
- `redis` is an optional dependency (`[redis]` extra, also in `[dev]`): import it only inside functions. `tests/test_optional_dependencies.py` runs the local profile in a subprocess with `redis` blocked.
- **Setup commits first.** The invariant everything else leans on: a mirror in the state store has committed rows behind it. `_setup_session` yields the library's own session (lock timeout applied; the caller's `db` only when there is no engine, i.e. nothing to connect to), `_require_committed_workspace` raises `WorkspaceNotCommittedError` (`errors.py`, a leaf, exported from `iruka_vfs`) when that session cannot see the workspace row, and `_finalize_workspace_bootstrap` runs `_commit_setup` before `set_workspace_mirror`. A crash in between leaves rows without a mirror, which the next `ensure` builds on; never reorder it. `refresh` creates a missing session row the same way. In-memory repositories set `creates_missing_workspace` and skip the row check. With SQLite `StaticPool` both sessions share one connection, so "not visible" needs a file database (`tests/test_hardening.py::UncommittedWorkspaceRowTest`) or PostgreSQL.
- Never write through the request `db`, at setup or after. A pending write there becomes a row lock in the host's open transaction (flushed by `autoflush`), and a checkpoint that needs the same row waits on it while holding the workspace lock, which the request is waiting for; the database cannot see that cycle. Workspace metadata is therefore only marked dirty on the mirror and persisted by the checkpoint, and setup hands the host's row object its new metadata through `_set_loaded_value` (`set_committed_value`), so the host's session has nothing to flush. As a backstop the checkpoint and setup transactions set a PostgreSQL `lock_timeout` (`VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS`).
- Reads under the workspace lock: `RedisWorkspaceStateStore.pin_mirror` (called from `mark_workspace_lock_held`, `mutate_workspace_mirror` and `flush_workspace_mirror`) makes every `get_workspace_mirror` / `load_workspace_mirror` in that context return the copy already loaded; `set_workspace_mirror` replaces it, a mutation that raised or a lock that expired invalidates it. Without it a command decodes the whole workspace once per path lookup. `tests/test_hardening.py::RedisReadReuseTest` pins the number of reads per command.
- `set_workspace_mirror` (both stores) schedules the checkpoint with `_debounced_due_at`: one debounce interval ahead, not moved by later writes in that window.
- The command-log worker is tied to `worker_generation` and its own queue, like the other two workers; a reconfigure starts a new one with the new repositories.
- `mirror_node_path_locked` raises `WorkspaceTreeCorruptError` on a parent loop instead of spinning under the lock.
- `peek_workspace` (both stores, `mirror/serialization.peek_workspace` with a fallback for host stores) returns `WorkspacePeek(ref, workspace_metadata, dirty)` from the small meta key. Use it, not `get_workspace_mirror`, for existence and "anything unsaved?"; `flush_workspace` and `run_checkpoint_cycle` return early on a clean peek. `mutate_workspace_mirror` / `execute_workspace_mirror_transaction` resolve the ref by peek and load the mirror only after the lock.
- `workspace_read_snapshot` (`mirror/serialization.py`) pins a lazily loaded copy for read-only work outside the lock (the outline and path hints in `run_virtual_bash`). Taking the workspace lock invalidates any pin, so a mutation inside the block starts from the stored mirror.
- A mirror stored by an older version may still carry `virtual_access_mode` in its metadata; nothing reads it, and `ensure` drops it when it builds a mirror.
- A checkpoint failure that `_blocked_by_open_transaction` recognises (PostgreSQL 55P03, a row-lock timeout; the checkpoint still updates the host-owned workspace row for metadata) stamps `blocked_since` on the error payload; `_after_failed_cycle` retries it without `increment_retry_count` until `VFS_CHECKPOINT_BLOCKED_GRACE_SECONDS` has passed.
- `service_ops/dead_letters.py` backs `iruka_vfs.list_dead_letter_workspaces` / `retry_dead_letter_workspace`.
- `RedisWorkspaceStateStore.set_workspace_mirror` gives the mirror keys a sliding TTL (`VFS_REDIS_MIRROR_TTL_SECONDS`, 7 days, `0` = never) only while the mirror is clean, and removes it while anything is dirty. Fake Redis clients without `expire`/`persist` are tolerated.
- `ensure` on a workspace whose mirror is live in the store but unknown to this process (`get_cached_workspace_state` empty: another process made it, or this one restarted) adopts it; it must not rebuild from the repository, which would overwrite unsaved changes.
- Redis node storage is "all nodes as of the last full write" (`:mirror-nodes`) plus "the dirty nodes" (`:mirror-dirty-nodes`). `_confirm_flushed_snapshot_locked` sets `mirror.nodes_snapshot_stale`, which forces the next store to write every node: a checkpoint saves at most `MEMORY_CACHE_FLUSH_BATCH` (64) nodes per pass, and writing only the still-dirty ones afterwards loses the content and the new ids of the ones just saved.
- `set_workspace_metadata` (store method, `mirror/serialization.py` helper, `mutate_workspace_mirror(..., metadata_only=True)`) writes the meta key only. Use it only when no node and no dirty node id changed (`cd`, guidance state).
- Worker outcome handling is `_after_cycle`: failed first, then still-dirty. `run_checkpoint_cycle(ref, only_if_due=True)` (worker only) raises `CheckpointNotDue` when the schedule or the error payload's `retry_not_before` says later once the lock is held; the worker requeues the entry. `requeue_overdue_checkpoints` restores queue entries lost with a dead process; the exit hook (`_finish_checkpoint_work_at_exit`, state in `runtime_state` because the module is reloaded in tests) lets the current entry finish.
- `ensure` / `bootstrap_snapshot` build the mirror under the workspace lock (`_workspace_bootstrap_lock` in `service_ops/bootstrap.py`, re-entrant through `mark_workspace_lock_held`) and check for a live mirror again once they hold it; `_keep_bootstrap_lock` renews the lock between steps and refuses to publish after it expired.
- `_require_setup_rows` in `mirror/checkpoint.py` runs at the start of every checkpoint transaction and raises `WorkspaceRowsMissing` when neither the shell session nor the root is in the database (deleted by the host, or lost in a restore or failover): the repositories' updates load the row and return quietly when it is not there, which would pass for a save. It is an ordinary failure: logged at ERROR, retried, dead-lettered. There is no repair path and no heartbeat any more; do not add one, fix the ordering instead if a mirror ever gets ahead of its rows.
- `_snapshot_dirty_batch_locked` orders a batch by `_unsaved_ancestors`, so a new directory is written before the new nodes inside it.
- Deletes are saved like every other change. `_mutate_delete_node` appends the id of a node that has a row (id > 0) to `mirror.deleted_node_ids` (ordered, children before their directory; serialized with the mirror; counts as dirty in `mirror_has_dirty_state` and in the Redis peek). The checkpoint deletes those rows through `runtime/filesystem.delete_repository_nodes` (`NodeRepository.delete_nodes`, or load-and-`db.delete` for a host repository without it), only in a pass whose batch holds every dirty node, after flushing the updates: a file moved out of a removed directory still points at it in the database until its own row is written. Before deleting, the session row's cwd is set to a directory that has a row (a temp id remapped in this pass, else `/workspace`). `delete_node` / `move_node` touch the repository directly only when the workspace has no mirror. `tests/test_hardening.py::DeletesReachTheDatabaseTest` runs commands on the database repositories; it keeps the command-log thread off the `StaticPool` connection, which segfaults when two threads use it.
- `flush_workspace` repeats `run_checkpoint_cycle` until nothing is dirty (one cycle writes `MEMORY_CACHE_FLUSH_BATCH` nodes), so `flush()` returning True means saved.
- The checkpoint worker crashing is invisible to the tests that flush explicitly; a jump in pytest's warning count (`PytestUnhandledThreadExceptionWarning`) is the sign.
- Commands that print lines (`ls`, `grep`, `find`, `sort`, `echo`, …) return stdout without the final newline. `_text_for_redirect` in `runtime/executor.py` adds it when the output goes to a file or to the next command of a pipe, except when the result carries `artifacts["no_trailing_newline"]`: `cat` (and heredocs, which run as `cat`), `head`, `tail`, `tr`, `sed`, `tee`, `printf` and `echo -n` pass their text on as it is. `cat a b` is the files end to end, nothing added between them. For those pass-through commands `_join_chain_stdout` also keeps the end of the text in the result when the command is the last of its line, so `cat f` returns `"a\n"` for a file that ends with a newline and `"a"` for one that does not; a model that cannot see the difference appends with `printf '\nline' >>` and leaves a blank line.
- In a pipe, a command that exits non-zero without writing to stderr (`diff` found differences, `grep` matched nothing) is a status: the rest of the pipe runs and the last command decides the exit code. One that fails with a message stops the pipe, so the agent sees the message (`_run_single_command`).
- `grep` / `rg` print `path:line:text`, except for a single file or piped input: no path (`-H` brings it back) and a line number only with `-n`. `grep -c` lists files with 0 matches, `rg -c` does not. `find` exits 0 without a match.
- Python's `re` compiles `[[:space:]]` without an error and matches the wrong thing. Every pattern an agent writes goes through `runtime/char_classes.expand_char_classes` before `re.compile` / `re.search`; a new command that takes a pattern must do the same.
- The in-memory repositories' dicts are shared by all workspaces, so the workspace lock does not cover them: add and remove rows under `state.lock`, and loop over `state.all_nodes()` / `all_sessions()`, never over the dict.
- `mv` onto an existing file replaces it (`mv_single`: the target node takes the content, so its history keeps the old text, then the source node is deleted; `-n` keeps the file). `cp` and `>` still refuse; `>|` overwrites.
- A heredoc body is content: the lexer keeps it on the heredoc token, apart from the words that `_unsupported_syntax` checks. Several heredocs in one command, and commands after a terminator, run in turn like any other lines.
- `_run_find_exec` treats exit 1 from `grep`/`rg` as "no match" only when stderr is empty. `find` prints each path the way the start was written (`shown` in `exec_find`: `find src` → `src/a`, `find .` → `./a`); `-delete` works on the absolute paths, because the root checks compare against them.
- The command-log worker drops a batch it cannot insert, with a warning. The shell session a log points at is committed before any command can run, so nothing waits for it.
- The SQLite test engines check foreign keys (`enforce_foreign_keys` in `tests/support.py`); call it for a new engine before the first connection.
- `_retry_dead_letters` (worker upkeep, with `requeue_overdue_checkpoints`) retries dead-lettered workspaces every `VFS_CHECKPOINT_DEAD_LETTER_RETRY_SECONDS`; a successful flush clears the dead-letter state.
- Tunables are `VFS_*` environment variables read once at import in `constants.py`. The limits in `limits.py` (file size, workspace node count and total bytes, output cap, outline cap, search-pattern checks, search time budget) read them as `constants.X` at call time, so tests change them with `patch.object(constants, ...)`. A `WorkspaceLimitError` raised inside a shell command is turned into exit code 1 by `run_single_command`; from the host file API it propagates.
- `run_virtual_bash(..., guidance="compact")` skips the outline and path guidance; `"full"` (default) still puts those fields both at the top level of the result and inside `artifacts`.

### Concurrency contract

One workspace is one tree; any number of callers may use it at once. Every command chain and every host write is one transaction under the workspace lock, applied in arrival order; there is no merging and no conflict detection beyond what the commands do themselves (`edit` / `patch` fail when the expected text is gone, `>` refuses an existing file, `>|` and `mv` replace). Callers that share an agent name, or pass none, share a working directory. Per-thread state (`runtime_state.active_workspace_context`: mirror, tenant, scope, agent) is why each thread needs its own call and its own DB session. `tests/test_multi_agent.py` runs agents and host writes in threads on both stores. `workspace.flush()` is the explicit durability boundary at turn end.

## Conventions

- Host-specific concepts (conversations, documents, seed builders) stay out of this package; see `HOST_ADAPTER.md`.
- Prefer absolute imports. Package `__init__.py` files re-export through explicit `__all__`.
- Tests are `unittest.TestCase` classes run under pytest. End-to-end behaviour is tested through the `ephemeral-local` profile with an in-memory SQLite engine; flush handles you create in `tearDown` so nothing is left queued for the shared checkpoint worker.
- User-facing docs come in English and Chinese pairs (`README`, `HOST_ADAPTER`, `docs/api-upgrade-guide`, `docs/api_integration`, `docs/model-benchmark`, `docs/performance-benchmark`); update both.
- `docs/api_integration*.md` cover only the explicit tier and profile configuration (a note at the top says so); the converged API is documented in the README and the upgrade guide.
- Timestamps are naive UTC: use `iruka_vfs.timeutil.utc_now()`, not `datetime.utcnow()` (deprecated; the suite should stay free of that warning).
- A version bump goes in `pyproject.toml` and both `CHANGELOG` files.
