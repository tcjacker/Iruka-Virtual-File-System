from __future__ import annotations

import warnings

from iruka_vfs.sdk.workspace_factory import create_workspace, create_workspace_handle
from iruka_vfs.sdk.workspace_handle import VirtualWorkspace

__all__ = [
    "VirtualWorkspace",
    "create_workspace",
]


def __getattr__(name: str):
    if name == "VirtualWorkspaceHandle":
        warnings.warn(
            "iruka_vfs.workspace.VirtualWorkspaceHandle is deprecated and will be removed in 0.3; "
            "use iruka_vfs.workspace.VirtualWorkspace instead",
            DeprecationWarning,
            stacklevel=2,
        )
        return VirtualWorkspace
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
