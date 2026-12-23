from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from iruka_vfs.command_parser import split_chain
from iruka_vfs.constants import (
    ASYNC_COMMAND_LOGGING,
    VFS_COMMAND_LOG_MAX_ARTIFACT_CHARS,
    VFS_COMMAND_LOG_MAX_STDERR_CHARS,
    VFS_COMMAND_LOG_MAX_STDOUT_CHARS,
    VFS_ROOT,
)
from iruka_vfs.memory_cache import ensure_mem_cache_worker
from iruka_vfs.runtime import must_get_node, truncate_for_log
from iruka_vfs.runtime.executor import run_command_chain
from iruka_vfs.runtime.logging_support import prepare_artifacts_for_log as prepare_log_artifacts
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
    try:
        tenant_key = assert_workspace_tenant(workspace, tenant_id)
        set_active_workspace_tenant(tenant_key)
        set_active_workspace_scope(scope_key)
        set_active_agent(agent)
        bind = db.get_bind()
        repositories = _repositories()
        ensure_async_log_worker(bind, repositories, scope_key)
        ensure_workspace_checkpoint_worker(bind, scope_key)
        ensure_mem_cache_worker(bind)
        ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
        transaction = _execute_virtual_bash_transaction(db, workspace, tenant_key, scope_key, raw_cmd, agent)
        if transaction is None:
            raise ValueError(f"workspace mirror missing for workspace {workspace.id}")
        mirror = transaction["mirror"]
        session = transaction["session"]
        result = transaction["result"]
        cwd_path = transaction["cwd_path"]
        started_at = transaction["started_at"]
        ended_at = transaction["ended_at"]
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
        log_stdout, stdout_meta = truncate_for_log(result.stdout, VFS_COMMAND_LOG_MAX_STDOUT_CHARS)
        log_stderr, stderr_meta = truncate_for_log(result.stderr, VFS_COMMAND_LOG_MAX_STDERR_CHARS)
        result_artifacts = shell_guidance.artifacts
        log_artifacts = prepare_log_artifacts(
            result_artifacts,
            max_chars=VFS_COMMAND_LOG_MAX_ARTIFACT_CHARS,
        )
        log_artifacts["logging"] = {
            "stdout": stdout_meta,
            "stderr": stderr_meta,
        }
        log_payload = {
            "tenant_id": tenant_key,
            "session_id": session.id,
            "raw_cmd": raw_cmd,
            "parsed_json": {"segments": split_chain(raw_cmd), **({"agent": agent} if agent else {})},
            "exit_code": result.exit_code,
            "stdout_text": log_stdout,
            "stderr_text": log_stderr,
            "artifacts_json": log_artifacts,
            "started_at": started_at,
            "ended_at": ended_at,
        }
        if ASYNC_COMMAND_LOGGING:
            enqueue_virtual_command_log(log_payload, scope_key)
            command_id = next_ephemeral_command_id()
        else:
            command_id = repositories.command_log.create_command_log(db, log_payload)
    except Exception:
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
        "artifacts": result_artifacts,
        "cwd": cwd_path,
        **shell_guidance.response_fields,
    }


def _execute_virtual_bash_transaction(
    db: Session, workspace: Any, tenant_key: str, scope_key: str | None, raw_cmd: str, agent: str | None = None
):
    from iruka_vfs.service_ops.state import workspace_state_uses_redis

    redis_runtime = workspace_state_uses_redis()

    def execute(mirror, _workspace_ref):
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
            # The copy the commands left behind: each change they made is already stored.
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
            if changed_here:
                # Guidance state and working directory live in the metadata; no node changed.
                set_workspace_metadata(target)
        elif int(mirror.revision) != original_revision or mirror_has_dirty_state(mirror):
            set_workspace_mirror(mirror)
        cwd_node_id = mirror_cwd_node_id(target, agent)
        cwd_node = target.nodes.get(cwd_node_id) or must_get_node(db, cwd_node_id)
        return {
            "mirror": mirror,
            "session": session,
            "result": result,
            "cwd_path": node_path(db, cwd_node),
            "started_at": started_at,
            "ended_at": utc_now(),
            "task_guidance": task_guidance,
        }

    from iruka_vfs.mirror.mutation import execute_workspace_mirror_transaction

    return execute_workspace_mirror_transaction(
        int(workspace.id),
        tenant_key=tenant_key,
        scope_key=scope_key,
        execute=execute,
    )
__all__ = ["run_virtual_bash"]
