from __future__ import annotations

from bisect import bisect_left, insort_right

from sqlalchemy.orm import Session

from iruka_vfs.dependency_resolution import resolve_vfs_repositories
from iruka_vfs.limits import _utf8_size
from iruka_vfs.models import WorkspaceMirror


class WorkspaceTreeCorruptError(ValueError):
    """A node is its own ancestor. Without this check a path lookup would never return."""

    def __init__(self, workspace_id: int, node_id: int) -> None:
        super().__init__(
            f"workspace {workspace_id} tree is corrupt: node {node_id} is its own ancestor. "
            "Repair the parent_id of that row, then refresh the workspace."
        )
        self.workspace_id = workspace_id
        self.node_id = node_id


def ensure_children_sorted_locked(mirror: WorkspaceMirror, parent_id: int | None) -> None:
    child_ids = mirror.children_by_parent.get(parent_id, [])
    child_ids.sort(key=lambda node_id: (mirror.nodes[node_id].node_type, mirror.nodes[node_id].name))


def insert_child_locked(mirror: WorkspaceMirror, node) -> None:
    """Keep the directory ordered by type and name without re-sorting siblings."""
    children = mirror.children_by_parent.setdefault(node.parent_id, [])
    insort_right(children, int(node.id), key=lambda key: (mirror.nodes[key].node_type, mirror.nodes[key].name))


def remove_child_locked(mirror: WorkspaceMirror, node) -> None:
    """Unlink before changing the child's sort key or removing it from nodes."""
    children = mirror.children_by_parent[node.parent_id]
    index = bisect_left(
        children, (node.node_type, node.name), key=lambda key: (mirror.nodes[key].node_type, mirror.nodes[key].name)
    )
    if index >= len(children) or children[index] != node.id:
        raise ValueError(f"directory index missing node {node.id} in workspace {mirror.workspace_id}")
    children.pop(index)
    if not children:
        del mirror.children_by_parent[node.parent_id]


def move_indexed_node_locked(mirror: WorkspaceMirror, node, parent_id: int, name: str) -> tuple[str, str]:
    """Move just one subtree. Only its top node changes sibling lists."""
    parent = mirror.nodes.get(parent_id)
    if parent is None or parent.node_type != "dir":
        raise ValueError(f"invalid virtual parent: {parent_id}")
    old_path = mirror_node_path_locked(mirror, node)
    parent_path = mirror_node_path_locked(mirror, parent)
    if parent_path == old_path or parent_path.startswith(old_path.rstrip("/") + "/"):
        raise ValueError(f"cannot move {old_path} into itself")
    new_path = f"{parent_path.rstrip('/')}/{name}"
    if new_path == old_path:
        return old_path, new_path
    if new_path in mirror.path_to_id:
        raise ValueError(f"virtual path already exists: {new_path}")
    # Validate before unlinking. A stale children index must not trap this
    # traversal in a cycle or leave a half-renamed local mirror.
    changes = [(int(node.id), old_path, new_path)]
    for node_id, old, new in changes:
        if mirror.path_to_id.get(old) != node_id:
            raise ValueError(f"directory index missing node {node_id} in workspace {mirror.workspace_id}")
        for child_id in mirror.children_by_parent.get(node_id, ()):
            child = mirror.nodes[child_id]
            if child.parent_id != node_id:
                raise ValueError(f"invalid parent of node {child_id} in workspace {mirror.workspace_id}")
            changes.append((child_id, f"{old}/{child.name}", f"{new}/{child.name}"))
    remove_child_locked(mirror, node)
    node.parent_id = parent_id
    node.name = name
    insert_child_locked(mirror, node)
    for node_id, old, new in changes:
        mirror.path_to_id.pop(old)
        mirror.path_to_id[new] = node_id
    return old_path, new_path


def mirror_node_path_locked(mirror: WorkspaceMirror, node) -> str:
    if node.parent_id is None:
        return "/"
    names = [node.name]
    parent_id = node.parent_id
    seen = {int(node.id)}
    while parent_id is not None:
        if int(parent_id) in seen:
            raise WorkspaceTreeCorruptError(int(mirror.workspace_id), int(parent_id))
        seen.add(int(parent_id))
        parent = mirror.nodes.get(parent_id)
        if not parent or parent.parent_id is None:
            break
        names.append(parent.name)
        parent_id = parent.parent_id
    return "/" + "/".join(reversed(names))


def rebuild_workspace_mirror_indexes_locked(mirror: WorkspaceMirror) -> None:
    mirror.path_to_id = {}
    mirror.children_by_parent = {}
    content_bytes = 0
    for node in mirror.nodes.values():
        mirror.children_by_parent.setdefault(node.parent_id, []).append(int(node.id))
        content_bytes += _utf8_size(node.content_text or "")
    mirror.content_bytes = content_bytes
    for parent_id in list(mirror.children_by_parent.keys()):
        ensure_children_sorted_locked(mirror, parent_id)
    for node in mirror.nodes.values():
        mirror.path_to_id[mirror_node_path_locked(mirror, node)] = int(node.id)


def build_workspace_mirror(
    db: Session,
    workspace,
    *,
    session,
) -> WorkspaceMirror:
    from iruka_vfs import workspace_mirror as mirror_api

    tenant_key = mirror_api.workspace_tenant_key(workspace)
    repositories = resolve_vfs_repositories()
    latest_workspace = repositories.workspace.get_workspace(db, int(workspace.id), tenant_key)
    workspace_row = latest_workspace or workspace
    nodes = repositories.node.list_workspace_nodes(db, workspace.id, tenant_key)
    cloned: dict[int, object] = {}
    for source in nodes:
        cloned_node = mirror_api.clone_node(source)
        cloned[int(cloned_node.id)] = cloned_node
    root = next((node for node in cloned.values() if node.parent_id is None), None)
    if root is None:
        raise ValueError(f"virtual root not found for workspace {workspace.id}")
    checkpoint_id = getattr(repositories.session, "checkpoint_id", None)
    mirror = WorkspaceMirror(
        tenant_key=mirror_api.workspace_tenant_key(workspace_row),
        scope_key=mirror_api.workspace_scope_for_db(db),
        workspace_id=int(workspace.id),
        root_id=int(root.id),
        session_id=int(session.id or 0),
        cwd_node_id=int(session.cwd_node_id or root.id),
        nodes=cloned,
        path_to_id={},
        children_by_parent={},
        workspace_metadata=dict(getattr(workspace_row, "metadata_json", {}) or {}),
        revision=1,
        checkpoint_revision=1,
        committed_checkpoint_id=checkpoint_id(session) if checkpoint_id else None,
        checkpoint_baseline_known=checkpoint_id is not None,
    )
    from iruka_vfs.mirror.durability import durable_background, synchronous_writes

    background = durable_background()
    if background:
        from iruka_vfs.mirror.background import generation, restore_delta

        if generation(session):
            # The recovery row already has the live agent state. Overlay
            # nodes first so a cold restore only builds the indexes once.
            restore_delta(db, session, mirror)
            return mirror
    rebuild_workspace_mirror_indexes_locked(mirror)
    if synchronous_writes() or background:
        from iruka_vfs.sqlalchemy_repo.workspace_state import load_agents, load_history

        load_agents(db, mirror)
        if background:
            load_history(db, mirror)
    return mirror
