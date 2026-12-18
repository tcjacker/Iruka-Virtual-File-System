# API Upgrade Guide

[中文说明](./api-upgrade-guide.zh-CN.md)

This guide covers moving host integrations onto the converged `VirtualWorkspace` API. Nothing was removed. `write_file`, `tree`, `access_mode`, `create_workspace_handle`, and `VirtualWorkspaceHandle` keep their behaviour, emit `DeprecationWarning`, and are scheduled for removal in `0.3`. `enter_agent_mode`, `bash`, and `enter_host_mode` are not deprecated; they remain as the explicit tier for agent turns that span several requests.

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
- `workspace.edit(db, path, old_text, new_text, *, replace_all=False)`
- `workspace.read_file(db, path)`
- `workspace.read_directory(db, path, *, recursive=True)`
- `workspace.file_tree(db, path="/workspace")`
- `workspace.refresh(db)`
- `workspace.flush()`

## Old-To-New Mapping

| Old API | New API | Notes |
|---|---|---|
| `iruka_vfs.create_workspace_handle(...)` | `iruka_vfs.create_workspace(...)` | Same arguments |
| `iruka_vfs.VirtualWorkspaceHandle` | `iruka_vfs.VirtualWorkspace` | Same class |
| `workspace.enter_agent_mode(db); workspace.bash(db, cmd); workspace.enter_host_mode(db)` | `workspace.run(db, cmd)` for one command, `with workspace.agent_session(db) as shell:` for several | Same result payload; mode switching is internal. The explicit sequence stays supported for turns spanning several requests |
| `workspace.write_file(db, path, content, overwrite=True)` | `workspace.write(db, path, content)` | Different payload, see below |
| `workspace.write_file(db, path, content)` then checking `conflict` | `workspace.write(db, path, content, overwrite=False)` | Raises `FileExistsError` instead of returning a conflict payload |
| `workspace.access_mode(db)` | remove | Hosts should not depend on the mode state machine |
| `workspace.tree(db)` | `workspace.file_tree(db)` or `workspace.ensure(db, include_tree=True)["tree"]` | `file_tree` is structured, `ensure` returns the rendered text |

## Behaviour Differences To Check

### `run` versus `bash`

`bash` requires the workspace to already be in `agent` mode and leaves the mode alone. `run` switches to `agent` mode if needed, runs the command, and always puts the workspace back in `host` mode, even if it was in `agent` mode before the call. Each actual mode switch flushes the workspace, so a `run` from `host` mode flushes twice.

If the switch back to `host` fails:

- the command also failed: the command's exception is raised, with the recovery failure attached through `add_note`
- the command succeeded: the recovery exception is raised, because "the workspace is back in `host` mode" is part of the contract

Both cases log `workspace mode recovery failed` with `workspace_id`, `tenant_id`, `original_mode`, `target_mode`, `action_name`, and the exception types.

### `agent_session`

```python
with workspace.agent_session(db) as shell:
    shell.run("cat /workspace/files/a.md")
    shell.run("edit /workspace/files/a.md --find x --replace y")
```

The workspace is switched to `agent` mode once on entry and back to `host` once on exit, with the same recovery rules as `run`. Commands inside the block run without a mode switch or flush between them. `shell.run(cmd, db=other_session)` runs one command on a different DB session. After the block the shell raises `RuntimeError`.

Do not call `workspace.run`, `workspace.write`, or `workspace.edit` inside the block: they put the workspace back in `host` mode, and the next `shell.run` fails with `PermissionError`. Reads are fine.

A `with` block cannot stay open across requests. For an agent turn that spans several requests, call `enter_agent_mode(db)` at the start, `bash(db, cmd)` per command, and `enter_host_mode(db)` at the end; restoring `host` mode is then the host's job.

The mode is workspace-wide state. `run`, `agent_session`, `write`, and `edit` give no isolation between concurrent callers on the same workspace; keep calls serialized.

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

### Reads

`read_file`, `read_directory`, and `file_tree` work in both access modes and do not switch modes.

## Shell Additions

- `sed -n 'START,ENDp' <file>` prints an inclusive line range. No other `sed` form is supported.
- A command that exits non-zero is logged at `ERROR` on the `iruka_vfs.integrations.agent.shell` logger with the command, exit code, workspace, session, cwd, and stderr.

## Custom Repositories

`NodeRepository` gained `bulk_create_nodes(db, *, tenant_key, workspace_id, payloads)`. The built-in SQLAlchemy, PostgreSQL, and in-memory repositories implement it. A host-supplied repository without it still works: `bootstrap_snapshot` falls back to `create_node` per node.
