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
    # Earlier versions of files: node id -> [{version, content, replaced_at}], oldest first.
    file_history: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    # True until the history has been written to the store once, so a newly built
    # mirror replaces whatever history an earlier mirror of the workspace left there.
    history_dirty: bool = True
    # Change events waiting for the store write that makes them true.
    pending_events: list[dict[str, Any]] = field(default_factory=list)
    lock: RLock = field(default_factory=RLock)
