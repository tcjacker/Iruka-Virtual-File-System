from __future__ import annotations

import warnings

from .change_events import add_change_listener, workspace_changes_channel
from .dependencies import VFSDependencies, configure_vfs_dependencies
from .profile_setup import build_profile_dependencies, build_profile_persistent_dependencies
from .runtime_seed import WorkspaceSeed, RuntimeSeed, build_workspace_seed
from .service_ops.dead_letters import list_dead_letter_workspaces, retry_dead_letter_workspace
from .workspace import VirtualWorkspace, create_workspace, create_workspace_handle

__all__ = [
    "VFSDependencies",
    "VirtualWorkspace",
    "WorkspaceSeed",
    "add_change_listener",
    "workspace_changes_channel",
    "build_profile_dependencies",
    "build_profile_persistent_dependencies",
    "build_workspace_seed",
    "configure_vfs_dependencies",
    "create_workspace",
    "list_dead_letter_workspaces",
    "retry_dead_letter_workspace",
    "RuntimeSeed",
]


def __getattr__(name: str):
    if name == "VirtualWorkspaceHandle":
        warnings.warn(
            "iruka_vfs.VirtualWorkspaceHandle is deprecated and will be removed in 0.3; "
            "use iruka_vfs.VirtualWorkspace instead",
            DeprecationWarning,
            stacklevel=2,
        )
        return VirtualWorkspace
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
