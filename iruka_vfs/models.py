from __future__ import annotations

from dataclasses import dataclass, field
from threading import RLock
from typing import Any


@dataclass
class VirtualCommandResult:
    stdout: str
    stderr: str
    exit_code: int
    artifacts: dict[str, Any]


@dataclass
class FileCacheEntry:
    file_id: int
    content: str
    version_no: int
    flushed_version_no: int
    pending_versions: list[dict[str, Any]]
    dirty: bool
    size_bytes: int
    last_access_ts: float


@dataclass
class WorkspaceMirror:
    tenant_key: str
    scope_key: str
    workspace_id: int
    root_id: int
    session_id: int
    cwd_node_id: int
    nodes: dict[int, object]
    path_to_id: dict[str, int]
    children_by_parent: dict[int | None, list[int]]
    workspace_metadata: dict[str, Any]
    revision: int = 1
    checkpoint_revision: int = 0
    dirty_content_node_ids: set[int] = field(default_factory=set)
    dirty_structure_node_ids: set[int] = field(default_factory=set)
    dirty_session: bool = False
    dirty_workspace_metadata: bool = False
    next_temp_id: int = -1
    # Ids of nodes that were deleted here and still have a row in the repository, in the
    # order they were deleted (children before their directory). A checkpoint deletes the
    # rows and takes the ids off this list.
    deleted_node_ids: list[int] = field(default_factory=list)
    # Named agents sharing this workspace: name -> {"cwd": node id, "guidance": state}. Each has
    # its own working directory; the unnamed caller uses cwd_node_id. Kept in the store with
    # the mirror and never written to the repository, so a rebuilt mirror starts them at /workspace.
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Earlier versions of files: node id -> [{version, content, replaced_at}], oldest first.
    file_history: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    # True until the history has been written to the store once, so a newly built
    # mirror replaces whatever history an earlier mirror of the workspace left there.
    history_dirty: bool = True
    # Set when nodes changed in a way the dirty sets no longer describe (a checkpoint cleared
    # dirty marks or gave new nodes their real ids): the next store must write every node,
    # not only the dirty ones. Not persisted.
    nodes_snapshot_stale: bool = False
    # Change events waiting for the store write that makes them true.
    pending_events: list[dict[str, Any]] = field(default_factory=list)
    lock: RLock = field(default_factory=RLock)
