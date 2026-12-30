from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from iruka_vfs.constants import ASYNC_COMMAND_LOGGING, VFS_ROOT
from iruka_vfs.errors import WorkspaceDurabilityError
from iruka_vfs.memory_cache import ensure_mem_cache_worker
from iruka_vfs.mirror import durability
from iruka_vfs.runtime import must_get_node
from iruka_vfs.runtime.executor import run_command_chain
from iruka_vfs.runtime.logging_support import build_command_log
from iruka_vfs.runtime_seed import WorkspaceSeed
from iruka_vfs.integrations.agent.guidance import (
    GUIDANCE_STATE_KEY,
    assemble_compact_shell_guidance_payload,
    assemble_shell_guidance_payload,
    build_task_guidance,
)
from iruka_vfs.integrations.agent.path_guidance import build_workspace_path_guidance
from iruka_vfs.service_ops.bootstrap import ensure_virtual_workspace
from iruka_vfs.service_ops.state import (
    enqueue_virtual_command_log,
    ensure_async_log_worker,
    next_ephemeral_command_id,
)
from iruka_vfs.pathing import node_path
from iruka_vfs.workspace_mirror import (
    assert_workspace_tenant,
    mirror_has_dirty_state,
    set_active_workspace_mirror,
    set_active_workspace_scope,
    set_active_workspace_tenant,
    workspace_scope_for_db,
    ensure_workspace_checkpoint_worker,
)
from iruka_vfs.mirror.context import (
    agent_state,
    mirror_cwd_node_id,
    normalize_agent_name,
    set_active_agent,
    set_mirror_cwd_node_id,
)
from iruka_vfs import constants
from iruka_vfs.limits import cap_output, shorten_for_log
from iruka_vfs.timeutil import utc_now


logger = logging.getLogger(__name__)

GUIDANCE_FULL = "full"
GUIDANCE_COMPACT = "compact"
GUIDANCE_MODES = frozenset({GUIDANCE_FULL, GUIDANCE_COMPACT})


def _repositories():
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories

    return resolve_vfs_repositories()


def _session_model():
    from iruka_vfs.dependencies import get_vfs_dependencies

    return get_vfs_dependencies().VirtualShellSession


def run_virtual_bash(
    db: Session,
    workspace: Any,
    raw_cmd: str,
    *,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
    guidance: str = GUIDANCE_FULL,
    agent: str | None = None,
) -> dict[str, Any]:
    """Run one command line.

    ``agent`` names the caller when several agents share the workspace: each name has its
    own working directory and its own task guidance. Commands of all agents run one at a
    time, in the order they arrive.

    ``guidance="full"`` (default) attaches the workspace outline and path hints to the
    result; ``guidance="compact"`` leaves them out, which keeps the result small and
    skips rendering the tree.
    """
    from iruka_vfs.tree_view import render_virtual_tree

    if guidance not in GUIDANCE_MODES:
        raise ValueError(f"unsupported guidance mode: {guidance!r}; use one of {sorted(GUIDANCE_MODES)}")
    agent = normalize_agent_name(agent)
    scope_key = workspace_scope_for_db(db)
    durable = durability.synchronous_writes() or durability.durable_background()
    committed = False
    try:
        tenant_key = assert_workspace_tenant(workspace, tenant_id)
        set_active_workspace_tenant(tenant_key)
        set_active_workspace_scope(scope_key)
        set_active_agent(agent)
        # Workers must never keep or write through a caller-owned Connection.
        bind = db.get_bind()
        engine = getattr(bind, "engine", bind)
        if not durable:
            ensure_async_log_worker(engine, _repositories(), scope_key)
        ensure_workspace_checkpoint_worker(engine, scope_key)
        ensure_mem_cache_worker(engine)
        ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
        transaction = _execute_virtual_bash_transaction(
            db, workspace, tenant_key, scope_key, raw_cmd, agent, durable=durable
        )
        if transaction is None:
            raise ValueError(f"workspace mirror missing for workspace {workspace.id}")
        # Even a read-only command now has a committed log. An exception
        # while preparing guidance must not invite replay of a saved command.
        committed = durable
        mirror = transaction["mirror"]
        session = transaction["session"]
        result = transaction["result"]
        cwd_path = transaction["cwd_path"]
        task_guidance = transaction["task_guidance"]
        if result.exit_code != 0:
            logger.error(
                "virtual bash command failed: cmd=%r exit_code=%s tenant_id=%s workspace_id=%s session_id=%s cwd=%s stderr=%r",
                shorten_for_log(raw_cmd),
                result.exit_code,
                tenant_key,
                workspace.id,
                session.id,
                cwd_path,
                shorten_for_log(result.stderr),
            )
        base_artifacts = dict(result.artifacts or {})
        returned_stdout, stdout_cut = cap_output(result.stdout)
        returned_stderr, stderr_cut = cap_output(result.stderr)
        if stdout_cut or stderr_cut:
            base_artifacts["output_truncated"] = {
                key: value for key, value in (("stdout", stdout_cut), ("stderr", stderr_cut)) if value
            }
        if guidance == GUIDANCE_COMPACT:
            shell_guidance = assemble_compact_shell_guidance_payload(base_artifacts, task_guidance=task_guidance)
        else:
            from iruka_vfs.mirror.serialization import workspace_read_snapshot

            # The outline and the path hints walk the tree node by node: read it once.
            with workspace_read_snapshot(int(workspace.id), tenant_key=tenant_key, scope_key=scope_key):
                workspace_outline = render_virtual_tree(
                    db,
                    workspace.id,
                    max_depth=3,
                    max_entries=constants.VFS_OUTLINE_MAX_ENTRIES,
                )
                path_guidance = build_workspace_path_guidance(
                    db,
                    workspace,
                    workspace_outline=workspace_outline,
                )
            shell_guidance = assemble_shell_guidance_payload(
                base_artifacts,
                workspace_outline=workspace_outline,
                path_guidance=path_guidance,
                task_guidance=task_guidance,
            )
        log_payload = transaction["command_log"]
        if durable:
            command_id = log_payload["command_id"]
        elif ASYNC_COMMAND_LOGGING:
            enqueue_virtual_command_log(log_payload, scope_key)
            command_id = next_ephemeral_command_id()
        else:
            command_id = _repositories().command_log.create_command_log(db, log_payload)
    except Exception as exc:
        if committed:
            raise WorkspaceDurabilityError(
                "SQL committed but preparing the command result failed, check the workspace before retrying",
                committed=True,
            ) from exc
        if not durable:
            db.rollback()
        raise
    finally:
        set_active_workspace_mirror(None)
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)
        set_active_agent(None)

    return {
        **({"agent": agent} if agent else {}),
        "session_id": int(mirror.session_id),
        "command_id": command_id,
        "stdout": returned_stdout,
        "stderr": returned_stderr,
        "exit_code": result.exit_code,
        "artifacts": shell_guidance.artifacts,
        "cwd": cwd_path,
        **shell_guidance.response_fields,
    }


def _execute_virtual_bash_transaction(
    db: Session, workspace: Any, tenant_key: str, scope_key: str | None, raw_cmd: str, agent: str | None = None,
    *, durable: bool,
):
    from iruka_vfs.service_ops.state import workspace_state_uses_redis

    redis_runtime = workspace_state_uses_redis()

    def execute(mirror, workspace_ref):
        from iruka_vfs.mirror.serialization import get_workspace_mirror, set_workspace_metadata, set_workspace_mirror

        session = _session_model()(
            id=int(mirror.session_id),
            tenant_id=tenant_key,
            workspace_id=workspace.id,
            cwd_node_id=mirror_cwd_node_id(mirror, agent),
            env_json={"PWD": VFS_ROOT},
            status="active",
        )
        started_at = utc_now()
        set_active_workspace_tenant(tenant_key)
        set_active_workspace_scope(mirror.scope_key)
        set_active_agent(agent)
        if not redis_runtime:
            set_active_workspace_mirror(mirror)
        original_revision = int(mirror.revision)
        result = run_command_chain(db, session, raw_cmd)
        if redis_runtime:
            # Durable commands share the private copy pinned by the outer transaction.
            target = get_workspace_mirror(workspace.id, tenant_key=tenant_key, scope_key=scope_key)
            if not target:
                raise ValueError(f"workspace mirror missing for workspace {workspace.id}")
        else:
            target = mirror
        # Task guidance follows what one caller did, so each named agent has its own state.
        if agent is None:
            previous_guidance_state = dict((target.workspace_metadata or {}).get(GUIDANCE_STATE_KEY) or {})
        else:
            previous_guidance_state = dict((target.agents.get(agent) or {}).get("guidance") or {})
        task_guidance = build_task_guidance(previous_guidance_state, dict(result.artifacts or {}))
        changed_here = False
        if task_guidance.state != previous_guidance_state:
            if agent is None:
                metadata = dict(target.workspace_metadata or {})
                metadata[GUIDANCE_STATE_KEY] = task_guidance.state
                target.workspace_metadata = metadata
                target.dirty_workspace_metadata = True
            else:
                agent_state(target, agent)["guidance"] = task_guidance.state
            target.revision += 1
            changed_here = True
        if session.cwd_node_id and set_mirror_cwd_node_id(target, agent, int(session.cwd_node_id)):
            changed_here = True
        if redis_runtime:
            # Only what this function changed needs storing. Writing whenever the mirror is
            # dirty would re-serialize the whole workspace after every read-only command.
            if changed_here and not durability.staging(target):
                # Guidance state and working directory live in the metadata; no node changed.
                renew_held_lock_before_write(workspace_ref)
                set_workspace_metadata(target)
        elif int(mirror.revision) != original_revision or mirror_has_dirty_state(mirror):
            set_workspace_mirror(mirror)
        cwd_node_id = mirror_cwd_node_id(target, agent)
        cwd_node = target.nodes.get(cwd_node_id) or must_get_node(db, cwd_node_id)
        cwd_path = node_path(db, cwd_node)
        command_log = build_command_log(
            tenant_key=tenant_key, session_id=int(session.id), raw_cmd=raw_cmd, agent=agent,
            cwd=cwd_path, result=result, started_at=started_at, ended_at=utc_now(),
        )
        if durable:
            target.pending_commands.append(command_log)
        return {
            "mirror": mirror,
            "session": session,
            "result": result,
            "cwd_path": cwd_path,
            "command_log": command_log,
            "task_guidance": task_guidance,
        }

    from iruka_vfs.mirror.mutation import execute_workspace_mirror_transaction, renew_held_lock_before_write

    return execute_workspace_mirror_transaction(
        int(workspace.id),
        tenant_key=tenant_key,
        scope_key=scope_key,
        execute=execute,
        db=db,
    )
__all__ = ["run_virtual_bash"]
