"""The part of a committed checkpoint needed to finish publishing it.

A worker can stop after SQL commits but before the mirror learns which IDs
were assigned. Only the session's latest receipt is needed: another batch
may not commit until the previous one has been reconciled under both locks.
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from iruka_vfs.file_history import remap_file_history
from iruka_vfs.models import WorkspaceMirror


@dataclass(frozen=True, slots=True)
class CheckpointReceipt:
    id: str
    revision: int
    written: list[int]
    deleted: list[int]
    remap: dict[int, int]
    session_saved: bool
    metadata_saved: bool

    @classmethod
    def for_rebuild(cls, revision: int) -> CheckpointReceipt:
        return cls(
            id=uuid4().hex, revision=revision, written=[], deleted=[], remap={},
            session_saved=True, metadata_saved=True,
        )

    @classmethod
    def for_batch(cls, snapshot, remap: dict[int, int]) -> CheckpointReceipt:
        return cls(
            id=uuid4().hex,
            revision=snapshot["snapshot_revision"],
            written=snapshot["dirty_ids"],
            deleted=snapshot["deleted_ids"],
            remap=remap,
            session_saved=snapshot["session_dirty"],
            metadata_saved=snapshot["metadata_dirty"],
        )

    def payload(self) -> dict:
        """Keep file contents, paths, agent state and host metadata out of the receipt."""
        return {
            "id": self.id,
            "revision": self.revision,
            "written": self.written,
            "deleted": self.deleted,
            "remap": [[temp, real] for temp, real in self.remap.items()],
            "session_saved": self.session_saved,
            "metadata_saved": self.metadata_saved,
        }

    @classmethod
    def matching(cls, pending_id: str | None, payload: dict | None) -> CheckpointReceipt | None:
        if not pending_id or payload is None or payload["id"] != pending_id:
            return None
        remap = dict(payload["remap"])
        if (
            set(remap) != {key for key in payload["written"] if key < 0}
            or any(key <= 0 for key in remap.values())
            or len(set(remap.values())) != len(remap)
        ):
            raise ValueError("invalid temporary node mapping in checkpoint receipt")
        return cls(
            id=pending_id,
            revision=payload["revision"],
            written=payload["written"],
            deleted=payload["deleted"],
            remap=remap,
            session_saved=payload["session_saved"],
            metadata_saved=payload["metadata_saved"],
        )

    def confirm_locked(self, mirror: WorkspaceMirror) -> None:
        """Acknowledge one batch, preserving edits made after an interrupted save."""
        if mirror.pending_checkpoint_id and mirror.pending_checkpoint_id != self.id:
            raise ValueError("checkpoint receipt does not match the pending batch")
        if mirror.revision < self.revision or any(key in mirror.nodes for key in self.remap.values()):
            raise ValueError("checkpoint receipt does not match the current tree")
        if mirror.revision == self.revision:
            # Use the actual batch, even if the new worker has a different batch size.
            mirror.dirty_structure_node_ids.difference_update(self.written)
            mirror.dirty_content_node_ids.difference_update(self.written)
            if self.session_saved:
                mirror.dirty_session = False
            if self.metadata_saved:
                mirror.dirty_workspace_metadata = False
        # A later revision may have edited, moved or removed any of the saved
        # files. Keep those dirty: an UPDATE by real id can safely run again.
        if self.deleted:
            removed = set(self.deleted)
            mirror.deleted_node_ids = [key for key in mirror.deleted_node_ids if key not in removed]
        if self.remap:
            _assign_persistent_ids(mirror, self.remap)
        mirror.checkpoint_revision = max(mirror.checkpoint_revision, self.revision)
        if mirror.pending_checkpoint_id:
            mirror.committed_checkpoint_id = self.id
            mirror.checkpoint_baseline_known = True
        mirror.pending_checkpoint_id = None
        if mirror.background_id and not (
            mirror.dirty_content_node_ids or mirror.dirty_structure_node_ids
            or mirror.deleted_node_ids or mirror.dirty_session or mirror.dirty_workspace_metadata
        ):
            mirror.background_id = None
            # The final batch also committed the retained version bodies.
            # Later background records can reference them by id and version.
            for entries in mirror.file_history.values():
                for entry in entries:
                    if not entry.get("stored"):
                        entry["stored"] = True
                        mirror.history_dirty = True
        # The base snapshot must now include nodes that lost their dirty mark.
        mirror.nodes_snapshot_stale = True


def _assign_persistent_ids(mirror: WorkspaceMirror, remap: dict[int, int]) -> None:
    """Replace temporary ids without rebuilding unaffected directory trees."""
    from iruka_vfs.mirror.indexing import mirror_node_path_locked

    # Read paths before moving any id: a parent and child may both change.
    paths = {
        key: mirror_node_path_locked(mirror, mirror.nodes[key])
        for key in remap if key in mirror.nodes
    }
    parents = {mirror.nodes[key].parent_id for key in paths}
    for temp, real in remap.items():
        node = mirror.nodes.pop(temp, None)
        if node is None:
            # The temp file was removed *after* SQL inserted it. Its deletion
            # had no positive id to record at the time. Now it does.
            mirror.deleted_node_ids.append(real)
            continue
        node.id = real
        mirror.nodes[real] = node
        mirror.path_to_id[paths[temp]] = real
    for temp in paths:
        real = remap[temp]
        children = mirror.children_by_parent.pop(temp, None)
        if children is not None:
            mirror.children_by_parent[real] = children
            for child in children:
                mirror.nodes[remap.get(child, child)].parent_id = real
    for parent in parents:
        parent = remap.get(parent, parent)
        children = mirror.children_by_parent.get(parent)
        if children:
            mirror.children_by_parent[parent] = [remap.get(child, child) for child in children]
    mirror.cwd_node_id = remap.get(mirror.cwd_node_id, mirror.cwd_node_id)
    for state in mirror.agents.values():
        if state.get("cwd") in remap:
            state["cwd"] = remap[state["cwd"]]
    remap_file_history(mirror, remap)
    for dirty in (mirror.dirty_content_node_ids, mirror.dirty_structure_node_ids):
        for temp in dirty.intersection(remap):
            dirty.remove(temp)
            if remap[temp] in mirror.nodes:
                dirty.add(remap[temp])
