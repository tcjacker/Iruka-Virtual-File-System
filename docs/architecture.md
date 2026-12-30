## `iruka_vfs` Architecture

This document describes the current module layout. For behaviour (limits, history, notifications,
checkpoints, request transactions) see the README; this file is about where things live.

## Repository Tree

```text
iruka_vfs/
  __init__.py
  workspace.py
  service.py
  sdk/
    workspace_factory.py
    workspace_handle.py      # VirtualWorkspace: converged API, explicit tier, deprecated aliases
  integrations/agent/
    shell.py                 # run_virtual_bash
    access_mode.py           # deprecated shims; access modes are gone
    guidance.py              # outline and next-step fields attached to results
  service_ops/
    access_mode.py
    bootstrap.py
    file_api.py              # host read / write / edit / append / history / restore / flush
    lifecycle.py             # close
    dead_letters.py
    state.py                 # store, command-log worker, per-process state
  runtime/
    executor.py
    fs_commands.py
    editing.py
    filesystem.py
    search.py
    find_expression.py
    logging_support.py
  mirror/
    context.py
    keys.py
    indexing.py
    serialization.py
    mutation.py              # workspace lock, mirror transactions, lock renewal
    checkpoint.py            # background worker, flush, retries, dead letters
    durability.py            # private transactions, SQL publication and receipts
    background.py            # pending SQL delta and recovery after Redis loss
    shards.py                # versioned Redis fields and process-local decoded data
    receipt.py               # reconcile committed batches and remap temporary node ids
  pathing/
    resolution.py
    utils.py
  cache/
    ops.py
    worker.py
  sqlalchemy_repo/
    build.py
    session.py
    workspace.py
    workspace_state.py       # earlier file versions and named agents
    node.py
    command_log.py
  shell_lexer.py
  command_parser.py
  parse_errors.py
  errors.py                  # WorkspaceNotCommittedError, WorkspaceRowsMissing
  limits.py                  # size, count, output and search limits
  file_history.py            # version capture and history API formatting
  change_events.py           # listeners and Redis pub/sub channel
  change_journal.py          # ordered SQL replay and named consumer progress
  constants.py               # VFS_* environment tunables
  runtime_state.py
  timeutil.py
  models.py
  repositories.py
  dependencies.py
  dependency_resolution.py
  runtime_seed.py
  file_sources.py
  sqlalchemy_models.py
  configuration.py
  profile_setup.py
  in_memory_repositories.py
  pgsql_repositories.py
  workspace_state_store.py
  workspace_state_serialization.py
  command_runtime.py
  memory_cache.py
  paths.py
  sqlalchemy_repositories.py
  workspace_mirror.py
```

## Layer Overview

```text
Public SDK
  iruka_vfs/__init__.py
  iruka_vfs/workspace.py
  iruka_vfs/service.py

Facade Compatibility
  iruka_vfs/paths.py
  iruka_vfs/memory_cache.py
  iruka_vfs/sqlalchemy_repositories.py
  iruka_vfs/command_runtime.py
  iruka_vfs/workspace_mirror.py
  iruka_vfs/runtime/command_handlers.py

Implementation Layers
  iruka_vfs/sdk/
  iruka_vfs/service_ops/
  iruka_vfs/runtime/
  iruka_vfs/mirror/
  iruka_vfs/pathing/
  iruka_vfs/cache/
  iruka_vfs/sqlalchemy_repo/
```

## Responsibility Split

- `sdk/`
  Owns the public workspace handle and factory used by host applications.

- `service_ops/`
  Owns high-level orchestration:
  workspace bootstrap, flush flow, bash entry, and host-side file APIs.

- `runtime/`
  Owns command execution details:
  pipeline execution, filesystem commands, editing commands, search helpers, filesystem mutation helpers, and log shaping.

- `mirror/`
  Owns runtime mirror state:
  active context, key generation, serialization, index rebuild, checkpoint queue, and flush behavior.

- `pathing/`
  Owns path resolution and tree navigation helpers.

- `cache/`
  Owns in-memory content cache and cache flush worker behavior.

- `sqlalchemy_repo/`
  Owns SQLAlchemy-backed repository implementations.

- top-level infrastructure modules
  Own shared configuration and contracts such as dependency injection, repository selection,
  runtime profiles, file source bindings, and workspace-state backend selection.

## Dependency Direction

Preferred dependency direction is:

```text
sdk -> service / service_ops
service_ops -> runtime, mirror, pathing, cache, sqlalchemy_repo
runtime -> pathing, cache
mirror -> sqlalchemy_repo
cache -> models
sqlalchemy_repo -> dependencies, repositories, sqlalchemy models
```

Rules:

- `service.py` is a compatibility bridge, not a place for new implementation.
- New runtime logic should go into the smallest focused submodule first.
- Old flat modules should remain thin facades only, to preserve import compatibility.
- Package `__init__.py` files should re-export stable symbols explicitly through `__all__`.

## Public Entry Points

Stable host-facing entry points are:

- `iruka_vfs.configure_vfs_dependencies(...)`
- `iruka_vfs.create_workspace(...)`
- `workspace.ensure(db)` / `workspace.bootstrap_snapshot(db)`
- `workspace.run(db, "...")` / `workspace.agent_session(db)`
- `workspace.write(db, path, content)` / `workspace.edit(...)` / `workspace.append(...)`
- `workspace.read_file(db, path)` / `workspace.read_directory(db, path, recursive=True)` / `workspace.file_tree(db)`
- `workspace.history(db, path)` / `workspace.restore(db, path, version)` / `workspace.on_change(callback)`
- `workspace.read_changes(db, after=sequence)` / `workspace.deliver_changes(db, consumer=name, callback=handler)` for built-in SQL + Redis workspaces
- `workspace.recover_change_cursor(db, expired=exc, resume_from="earliest")` after an explicit decision about a gap
- `workspace.refresh(db)` / `workspace.flush()` / `workspace.close(db)`
- `iruka_vfs.add_change_listener(...)`, `iruka_vfs.list_dead_letter_workspaces()`, `iruka_vfs.retry_dead_letter_workspace(...)`
- explicit tier, for an agent turn that spans requests: `workspace.bash(db, "...")` per command, `workspace.flush()` at the end
- `agent="name"` on `run`, `bash` and `agent_session` when several agents share the workspace

Setup (`ensure`, `bootstrap_snapshot`, and the first call that needs the workspace) writes and
commits the workspace's rows on a session of the library's own, then publishes the mirror. A mirror
in the state store therefore always has committed rows behind it; the caller's `db` is never written
to, and the workspace row has to be committed before the call.

`workspace.write_file`, `workspace.tree`, `workspace.access_mode`, `create_workspace_handle` and
`VirtualWorkspaceHandle` were removed in 0.3.0; `docs/api-upgrade-guide.md` lists what replaces each.

## Call Flow

The preferred host integration starts at the package root and then moves through the
workspace handle.

### `create_workspace(...)`

```text
iruka_vfs.create_workspace(...)
  -> iruka_vfs.workspace.create_workspace
  -> iruka_vfs.sdk.workspace_factory.create_workspace(...)
  -> returns iruka_vfs.sdk.workspace_handle.VirtualWorkspace
```

### `workspace.run(db, "...")`

```text
VirtualWorkspace.run(...)
  -> VirtualWorkspace._saved_scope: run the body, then flush in background mode (even on error)
  -> VirtualWorkspace.bash(...)                                     # see below
```

`agent_session` is the same scope held open for several commands. There are no access modes: commands of every agent and host writes each take the workspace lock in turn.

### `workspace.bash(db, "...")`

```text
VirtualWorkspace.bash(...)
  -> iruka_vfs.service.run_virtual_bash(...)
  -> iruka_vfs.integrations.agent.shell.run_virtual_bash(...)
  -> iruka_vfs.mirror.mutation.execute_workspace_mirror_transaction(...)
  -> iruka_vfs.mirror.context.set_active_agent(...)                 # whose working directory the command uses
  -> iruka_vfs.service_ops.bootstrap.ensure_virtual_workspace(...)   # when needed
  -> iruka_vfs.runtime.executor.run_command_chain(...)
  -> iruka_vfs.runtime.executor.run_single_command(...)
  -> iruka_vfs.runtime.fs_commands / editing / search / filesystem
  -> runtime.logging_support.build_command_log(...)
  -> sqlalchemy_repo.command_log.stage_command_log(...)  # built-in SQL + Redis, both modes
```

The SQL profiles record a command chain once, including read-only operations and nonzero exits. The id returned by the SDK comes from the committed row. Command logs and events share the transaction with any edits. An insertion failure aborts the entire transaction. Redis publication and response rendering follow the commit. The other profiles continue to use their configured log adapter or async queue.

### Background writes

With the built-in SQL models and Redis, the default foreground transaction locks the active shell session. It checks both the last checkpoint id and the pending generation, then saves the following together.

- One manifest per tenant and workspace in `virtual_background_writes` tracks the remaining dirty nodes and deletions, working directory, pending metadata, named agents and retained versions. Already checkpointed historical bodies are referenced by node id and version. The seed manifest stays in the workspace table. Above 16 pending nodes, a generation prefixed with `n` stores bodies in `virtual_background_nodes`. Track every edit and deletion in `changed_node_ids`. A partial checkpoint also remaps pending children of newly saved parents. Recovery checks the node IDs against the manifest.
- The active session stores the matching `_iruka_background_v1` generation in its environment. The existing `_iruka_checkpoint_v1` identifies the base.
- Any change events and command log rows are visible before the operation returns.

A Redis restore, a lost publication or an empty cache can leave the SQL generation ahead. Recovery rechecks under both locks, overlays the pending data on the committed tree, rebuilds the indexes, and reschedules the checkpoint. Explicit flush verifies SQL even if Redis is empty and checks it again after draining the queue. A missing or mismatched SQL recovery record blocks recovery. A different writer profile must finish pending work under the original configuration before switching.

### Synchronous writes

With `durability="sync"`, SQL is authoritative. The caller supplies the database binding. The runtime owns the transaction and keeps the workspace lock through publication.

```text
execute_workspace_mirror_transaction(...)
  -> mirror.durability.execute_synchronously(...)
     -> run a host operation or a shell command chain on a private snapshot
     -> lock the SQL session and compare its receipt with the snapshot
     -> write changed nodes, session and metadata, resolving temporary node ids
     -> save prior versions, changed named agents, ordered events and any command log
     -> save the next receipt, including the retained character count
     -> COMMIT
     -> apply the node id mapping, publish the clean mirror, then notify listeners
```

A warm handle also checks the receipt. An interrupted publication, a missing shard or a restored older Redis snapshot triggers a rebuild under the workspace lock. A cold build takes the SQL session lock before reading the tree so it waits for an earlier writer even if that writer lost its Redis lease. The same receipt mechanism covers explicit imports through `refresh()`.

SQL stores previous bodies by file id and version. A history lookup fetches only the requested file and rechecks the receipt after the query. If the workspace changed mid-read, the SDK retries with a fresh snapshot. Metadata-only requests skip earlier bodies. A write stages replaced text in command order, drops entries for files deleted later in the command, and enforces both the per-file count and the workspace character budget. Removing a file removes its history. A restore creates another version.

Named agents keep their working directory by node id, so a directory rename follows the same identity. Removing that directory clears the reference. Changes to guidance alone, including verification reads, have their own commit when needed. Rebuilding from SQL loads agent state without fetching historical bodies.

### Event retention and delivery

Both built-in SQL + Redis modes serialize event sequence allocation under the session lock. Each change gets a stable event id before commit. The Redis publication and process-local callbacks can be missed after a crash. `read_changes` reads a bounded SQL page. `deliver_changes` runs each callback outside its own SQL transaction and advances that consumer's cursor in a separate transaction after success. A crash between the effect and its acknowledgment can repeat the same id. The event transaction prunes the prefix beyond `VFS_CHANGE_JOURNAL_MAX_EVENTS` (10,000 per workspace by default, zero for unlimited). A reserved empty consumer in `virtual_change_cursors` records the last trimmed sequence. Lagging consumers receive `ChangeHistoryExpired` and must choose an explicit recovery position. Command logs retain the newest `VFS_COMMAND_LOG_MAX_ENTRIES` rows per tenant and workspace across sessions (default 10,000, zero for unlimited). Pruning shares the insertion transaction. See the [upgrade guide](api-upgrade-guide.md) for the six additional tables and migration order.

### Redis snapshots

Small background mirrors bind the base, changed node payload and history to their metadata with checksums. Missing or mixed generations raise `IncompleteWorkspaceSnapshot`. For workspaces protected by the SQL recovery record, `refresh(db)` reconstructs the mirror.

With sharding enabled, a background backlog can trigger the sharded format early at 128 structural edits or at 256 KiB of workspace content with at least 16 dirty entries. The format stays active while the backlog drains. At the configured node threshold the built-in model groups nodes, path lookups and child lists into versioned hash fields. The seed file list has its own field. A cold reader fetches the whole snapshot, verifies the manifest and checksums, then decodes node, path and directory buckets on first access. It never needs another Redis request for data from that snapshot. Older fields without row counts are decoded eagerly. A warm reader verifies the manifest and fetches missing fields. If a concurrent publication invalidates the manifest, the reader retries in a single Redis transaction.

Repetitive node and path buckets of 8–256 KiB may use zlib and Base64. The reader bounds decompression and checks the declared size. The local cache charges the original UTF-8 size whether a bucket is still compressed or already decoded. Each caller receives its own mutable nodes and child lists.

### Background `workspace.flush()`

```text
VirtualWorkspace.flush()
  -> iruka_vfs.service.flush_workspace(...)
  -> iruka_vfs.service_ops.file_api.flush_workspace(...)
  -> iruka_vfs.mirror.serialization.peek_workspace(...)
  -> iruka_vfs.mirror.background.validate_background(...)     # check SQL even when Redis appears clean
  -> iruka_vfs.mirror.checkpoint.run_checkpoint_cycle(...)
  -> iruka_vfs.mirror.checkpoint.flush_workspace_mirror(...)
  -> iruka_vfs.mirror.checkpoint._commit_or_recover(...)
     -> iruka_vfs.sqlalchemy_repo.session locks the active session and reads its receipt
     -> on a new batch, update the recovery row for the remaining work
     -> on the last batch, save versions and agents and remove the recovery row
     -> publish the pending id and commit the rows and receipt together
  -> iruka_vfs.mirror.receipt.CheckpointReceipt.confirm_locked(...)
  -> iruka_vfs.mirror.serialization.set_workspace_mirror(...)
```

## Compatibility Policy

The following modules still exist mainly for backward compatibility:

- `iruka_vfs/service.py`
- `iruka_vfs/paths.py`
- `iruka_vfs/memory_cache.py`
- `iruka_vfs/sqlalchemy_repositories.py`
- `iruka_vfs/command_runtime.py`
- `iruka_vfs/workspace_mirror.py`
- `iruka_vfs/runtime/command_handlers.py`

These files are compatibility facades, not new implementation homes. They keep older
imports working after the refactor by re-exporting symbols from the new subpackages.

New code should prefer the subpackage implementations directly unless the public facade is the intentional integration surface.
