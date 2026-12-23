"""Access modes are gone: this module keeps the old entry points working.

A workspace used to be in ``host`` or ``agent`` mode, and switching was how the host kept
its writes apart from a running agent. Every write and every command already runs under
the workspace lock, which is what makes them safe next to each other, so the mode only
got in the way once several agents share a workspace. The functions below accept the old
calls, warn, and do the one thing callers relied on: saving at the switch.
"""
from __future__ import annotations

import warnings
from typing import Any

from sqlalchemy.orm import Session

from iruka_vfs.constants import VFS_ACCESS_MODE_AGENT, VFS_ACCESS_MODE_HOST
from iruka_vfs.runtime_seed import WorkspaceSeed
from iruka_vfs.service_ops.bootstrap import ensure_virtual_workspace
from iruka_vfs.workspace_mirror import assert_workspace_tenant, workspace_scope_for_db

_REMOVED = (
    "workspace access modes no longer exist: commands and host writes may be called at any time. "
    "Call workspace.flush() where a switch to host mode was used to save."
)


def _warn(name: str, stacklevel: int = 3) -> None:
    warnings.warn(f"{name} is deprecated; {_REMOVED}", DeprecationWarning, stacklevel=stacklevel)


def workspace_access_mode_for_runtime(
    workspace: Any | None,
    workspace_id: int,
    tenant_key: str,
    scope_key: str | None = None,
) -> str:
    return VFS_ACCESS_MODE_HOST


def assert_workspace_access_mode(
    workspace: Any,
    *,
    tenant_key: str,
    required_mode: str,
    scope_key: str | None = None,
) -> str:
    return required_mode


def assert_workspace_readable(workspace: Any, *, tenant_key: str, scope_key: str | None = None) -> str:
    return VFS_ACCESS_MODE_HOST


def get_workspace_access_mode(
    db: Session,
    workspace: Any,
    *,
    workspace_seed: WorkspaceSeed,
    tenant_id: str | None = None,
) -> str:
    """Deprecated. Always ``"host"``: there is no mode to read."""
    _warn("get_workspace_access_mode")
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
    return VFS_ACCESS_MODE_HOST


def set_workspace_access_mode(
    db: Session,
    workspace: Any,
    *,
    workspace_seed: WorkspaceSeed,
    mode: str,
    tenant_id: str | None = None,
    flush: bool = True,
    _stacklevel: int = 3,
) -> str:
    """Deprecated. Switches nothing; with ``flush`` it saves, as a switch used to."""
    _warn("set_workspace_access_mode", _stacklevel)
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode not in {VFS_ACCESS_MODE_HOST, VFS_ACCESS_MODE_AGENT}:
        raise ValueError(f"unsupported workspace access mode: {mode}")
    ensure_virtual_workspace(db, workspace, workspace_seed, include_tree=False, tenant_id=tenant_key)
    if flush:
        from iruka_vfs.service_ops.file_api import flush_workspace

        flush_workspace(int(workspace.id), tenant_id=tenant_key, scope_key=workspace_scope_for_db(db))
    return normalized_mode


__all__ = [
    "assert_workspace_access_mode",
    "assert_workspace_readable",
    "get_workspace_access_mode",
    "set_workspace_access_mode",
    "workspace_access_mode_for_runtime",
]
