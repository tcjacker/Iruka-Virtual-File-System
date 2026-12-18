from __future__ import annotations

import warnings
from typing import Any

from iruka_vfs.runtime_seed import WorkspaceSeed, build_workspace_seed
from iruka_vfs.sdk.workspace_handle import VirtualWorkspace


def create_workspace(
    *,
    workspace: Any,
    tenant_id: str | None = None,
    runtime_key: str | None = None,
    workspace_seed: WorkspaceSeed | None = None,
) -> VirtualWorkspace:
    resolved_tenant_id = str(tenant_id or getattr(workspace, "tenant_id", "") or "").strip()
    if not resolved_tenant_id:
        raise ValueError("tenant_id is required either explicitly or on workspace.tenant_id")

    seed = workspace_seed
    if seed is None:
        resolved_runtime_key = str(runtime_key or getattr(workspace, "runtime_key", "") or "").strip()
        if not resolved_runtime_key:
            raise ValueError("runtime_key is required either explicitly or on workspace.runtime_key")
        seed = build_workspace_seed(
            runtime_key=resolved_runtime_key,
            tenant_id=resolved_tenant_id,
        )
    return VirtualWorkspace(
        workspace=workspace,
        workspace_seed=seed,
        tenant_id=resolved_tenant_id,
    )


def create_workspace_handle(
    *,
    workspace: Any,
    tenant_id: str | None = None,
    runtime_key: str | None = None,
    workspace_seed: WorkspaceSeed | None = None,
) -> VirtualWorkspace:
    """Deprecated alias of :func:`create_workspace`."""
    warnings.warn(
        "create_workspace_handle() is deprecated and will be removed in 0.3; use create_workspace() instead",
        DeprecationWarning,
        stacklevel=2,
    )
    return create_workspace(
        workspace=workspace,
        tenant_id=tenant_id,
        runtime_key=runtime_key,
        workspace_seed=workspace_seed,
    )
