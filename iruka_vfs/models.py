from __future__ import annotations

from collections.abc import MutableMapping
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
    nodes: MutableMapping[int, object]
    path_to_id: MutableMapping[str, int]
    children_by_parent: MutableMapping[int | None, list[int]]
    workspace_metadata: dict[str, Any]
    revision: int = 1
    checkpoint_revision: int = 0
    dirty_content_node_ids: set[int] = field(default_factory=set)
    dirty_structure_node_ids: set[int] = field(default_factory=set)
    # Transaction-local edits since the last foreground SQL generation.
    changed_node_ids: set[int] = field(default_factory=set, repr=False, compare=False)
    dirty_session: bool = False
    dirty_workspace_metadata: bool = False
    next_temp_id: int = -1
    # Ids of nodes that were deleted here and still have a row in the repository, in the
    # order they were deleted (children before their directory). A checkpoint deletes the
    # rows and takes the ids off this list.
    deleted_node_ids: list[int] = field(default_factory=list)
    # Named agents sharing this workspace: name -> {"cwd": node id, "guidance": state}. Each has
    # its own working directory. In sync mode SQL stores these separately from the default cwd.
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Private to a sync transaction. Never serialize staged file bodies or agent dirty flags.
    pending_versions: list[dict[str, Any]] | None = field(default=None, repr=False)
    changed_agents: set[str] = field(default_factory=set, repr=False)
    # Earlier versions of files: node id -> [{version, content, replaced_at}], oldest first.
    file_history: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    # True until the history has been written to the store once, so a newly built
    # mirror replaces whatever history an earlier mirror of the workspace left there.
    history_dirty: bool = True
    # A sync publication deliberately omits the SQL-owned file history.
    history_in_sql: bool | None = False
    # Set when nodes changed in a way the dirty sets no longer describe (a checkpoint cleared
    # dirty marks or gave new nodes their real ids): the next store must write every node,
    # not only the dirty ones. Not persisted.
    nodes_snapshot_stale: bool = False
    # Change events waiting for the store write that makes them true.
    pending_events: list[dict[str, Any]] = field(default_factory=list)
    # Populated only while a SQL-backed command holds the lock, never serialized.
    pending_commands: list[dict[str, Any]] = field(default_factory=list, repr=False)
    # Identity of the SQL recovery record behind a background mirror.
    background_id: str | None = None
    lock: RLock = field(default_factory=RLock)
    # Computed on first growth for snapshots written before byte accounting.
    content_bytes: int | None = field(default=None, repr=False, compare=False)
    # Nonempty between publishing a checkpoint intent and confirming its SQL
    # transaction. The SQL session row holds the matching commit receipt.
    pending_checkpoint_id: str | None = None
    # A base snapshot alone is stale when a Redis content delta is pending.
    requires_node_delta: bool = False
    # Reuse the checksums of unmodified Redis keys when publishing a delta.
    # A sharded tree already has versioned fields, so only history needs one.
    redis_checksums: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    # Which committed SQL state this mirror was built from. Unlike a local
    # revision counter this also distinguishes two independent rebuilds.
    committed_checkpoint_id: str | None = None
    # Distinguish a known empty SQL history from legacy snapshots that
    # predate receipt tracking and therefore have no baseline to compare.
    checkpoint_baseline_known: bool = False

    def mark_node_dirty(self, node_id: int, *, structure: bool) -> None:
        """Track both work since checkpoint and edits in this SQL transaction."""
        dirty = self.dirty_structure_node_ids if structure else self.dirty_content_node_ids
        dirty.add(node_id)
        if self.background_id:
            self.changed_node_ids.add(node_id)
