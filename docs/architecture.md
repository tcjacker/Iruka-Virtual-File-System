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
    logging_support.py
  mirror/
    context.py
    keys.py
    indexing.py
    serialization.py
    mutation.py              # workspace lock, mirror transactions, lock renewal
    checkpoint.py            # background worker, flush, retries, dead letters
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
    node.py
    command_log.py
  shell_lexer.py
  command_parser.py
  parse_errors.py
  errors.py                  # WorkspaceNotCommittedError, WorkspaceRowsMissing
  limits.py                  # size, count, output and search limits
  file_history.py            # previous versions kept in the mirror
  change_events.py           # listeners and Redis pub/sub channel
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
  -> VirtualWorkspace._saved_scope: run the body, then flush (also when the body raised)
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
  -> iruka_vfs.service_ops.state.enqueue_virtual_command_log(...)
```

### `workspace.flush()`

```text
VirtualWorkspace.flush()
  -> iruka_vfs.service.flush_workspace(...)
  -> iruka_vfs.service_ops.file_api.flush_workspace(...)
  -> iruka_vfs.mirror.serialization.peek_workspace(...)        # nothing unsaved: return here
  -> iruka_vfs.mirror.checkpoint.run_checkpoint_cycle(...)
  -> iruka_vfs.mirror.checkpoint.flush_workspace_mirror(...)
  -> iruka_vfs.mirror.serialization / indexing / context helpers
  -> iruka_vfs.sqlalchemy_repo.* or another selected repository backend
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
