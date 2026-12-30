from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from iruka_vfs.memory_cache import cache_metric_inc as _cache_metric_inc
from iruka_vfs.memory_cache import update_cache_after_write as _update_cache_after_write
from iruka_vfs.change_events import record_change
from iruka_vfs.file_history import drop_file_history, record_file_version
from iruka_vfs.limits import check_file_size, check_workspace_totals
from iruka_vfs.timeutil import utc_now


def get_or_create_session(db: Session, workspace_id: int):
    from iruka_vfs import constants
    from iruka_vfs.dependencies import get_vfs_dependencies
    from iruka_vfs.mirror.context import active_agent, effective_tenant_key, mirror_cwd_node_id
    from iruka_vfs.mirror.serialization import get_workspace_mirror

    tenant_key = effective_tenant_key()
    mirror = get_workspace_mirror(workspace_id, tenant_key=tenant_key)
    if mirror:
        with mirror.lock:
            return get_vfs_dependencies().VirtualShellSession(
                id=int(mirror.session_id),
                tenant_id=tenant_key,
                workspace_id=int(mirror.workspace_id),
                cwd_node_id=mirror_cwd_node_id(mirror, active_agent()),
                env_json={"PWD": constants.VFS_ROOT},
                status="active",
            )
    return get_or_create_repository_session(db, workspace_id, tenant_key)


def get_or_create_repository_session(db: Session, workspace_id: int, tenant_key: str):
    """Build from persisted rows even when an older mirror is still live."""
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories

    repository = resolve_vfs_repositories().session
    session = repository.get_active_session(db, workspace_id, tenant_key)
    if session:
        return session

    root = get_or_create_root(db, workspace_id)
    workspace_dir = _get_or_create_repository_dir(db, workspace_id, root.id, "workspace", tenant_key)
    return repository.create_session(
        db,
        tenant_key=tenant_key,
        workspace_id=workspace_id,
        cwd_node_id=workspace_dir.id,
        env_json={"PWD": "/workspace"},
        status="active",
    )


def get_or_create_root(db: Session, workspace_id: int):
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories
    from iruka_vfs.mirror.context import effective_tenant_key

    tenant_key = effective_tenant_key()
    root = resolve_vfs_repositories().node.get_root(db, workspace_id, tenant_key)
    if root:
        return root
    return resolve_vfs_repositories().node.create_node(
        db,
        tenant_key=tenant_key,
        workspace_id=workspace_id,
        parent_id=None,
        name="",
        node_type="dir",
        content_text="",
        version_no=1,
    )


def get_or_create_child_dir(db: Session, workspace_id: int, parent_id: int, name: str):
    from iruka_vfs.mirror.context import effective_tenant_key
    from iruka_vfs.mirror.mutation import mutate_workspace_mirror

    tenant_key = effective_tenant_key()
    mirror_node = mutate_workspace_mirror(
        workspace_id,
        tenant_key=tenant_key,
        mutate=lambda mirror: _mutate_get_or_create_child_dir(mirror, tenant_key, workspace_id, parent_id, name),
    )
    if mirror_node is not None:
        return mirror_node
    return _get_or_create_repository_dir(db, workspace_id, parent_id, name, tenant_key)


def _get_or_create_repository_dir(db: Session, workspace_id: int, parent_id: int, name: str, tenant_key: str):
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories

    node = resolve_vfs_repositories().node.get_child(
        db,
        tenant_key=tenant_key,
        workspace_id=workspace_id,
        parent_id=parent_id,
        name=name,
        node_type="dir",
    )
    if node:
        return node
    return resolve_vfs_repositories().node.create_node(
        db,
        tenant_key=tenant_key,
        workspace_id=workspace_id,
        parent_id=parent_id,
        name=name,
        node_type="dir",
        content_text="",
        version_no=1,
    )


def _mutate_get_or_create_child_dir(mirror, tenant_key: str, workspace_id: int, parent_id: int, name: str):
    from iruka_vfs.dependencies import get_vfs_dependencies
    from iruka_vfs.mirror.indexing import insert_child_locked, mirror_node_path_locked
    parent = mirror.nodes.get(parent_id)
    if not parent or parent.node_type != "dir":
        raise ValueError(f"invalid virtual parent: {parent_id}")
    parent_path = mirror_node_path_locked(mirror, parent)
    target_path = f"{parent_path.rstrip('/')}/{name}" if parent_path != "/" else f"/{name}"
    existing_id = mirror.path_to_id.get(target_path)
    if existing_id is not None:
        return mirror.nodes[existing_id], False
    check_workspace_totals(mirror, added_nodes=1)
    node = get_vfs_dependencies().VirtualFileNode(
        id=mirror.next_temp_id,
        tenant_id=tenant_key,
        workspace_id=workspace_id,
        parent_id=parent_id,
        name=name,
        node_type="dir",
        content_text="",
        version_no=1,
        created_at=utc_now(),
        updated_at=utc_now(),
    )
    mirror.next_temp_id -= 1
    mirror.nodes[int(node.id)] = node
    insert_child_locked(mirror, node)
    mirror.path_to_id[target_path] = int(node.id)
    mirror.mark_node_dirty(int(node.id), structure=True)
    mirror.revision += 1
    record_change(mirror, "created", target_path, node_type="dir", version=1)
    _cache_metric_inc("write_ops")
    return node, True


def mkdir_parents(db: Session, session, raw_path: str) -> str:
    from pathlib import PurePosixPath

    from iruka_vfs.pathing.resolution import node_path, resolve_path
    from iruka_vfs.service_ops.file_api import allow_write_path

    parts = [item for item in raw_path.split("/") if item]
    base = "/" if raw_path.startswith("/") else "."
    current = resolve_path(db, session.workspace_id, session.cwd_node_id, base)
    if not parts or not current:
        raise ValueError("mkdir: invalid path")
    # Check every possible creation before the first one. A later ".." can
    # hide an excursion outside /workspace from the normalized destination.
    candidate = PurePosixPath(node_path(db, current))
    for part in parts:
        if part == "..":
            candidate = candidate.parent
        elif part != ".":
            candidate /= part
            allowed, reason = allow_write_path(db, session, str(candidate))
            if not allowed:
                raise ValueError(f"mkdir: {reason}")

    for part in parts:
        child = resolve_path(db, session.workspace_id, int(current.id), part)
        if child:
            if child.node_type != "dir":
                raise ValueError(f"mkdir: cannot create directory '{raw_path}': File exists")
            current = child
            continue
        current = get_or_create_child_dir(db, session.workspace_id, int(current.id), part)
    return node_path(db, current)


def get_or_create_child_file(db: Session, workspace_id: int, parent_id: int, name: str, content: str):
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories
    from iruka_vfs.mirror.context import effective_tenant_key
    from iruka_vfs.mirror.mutation import mutate_workspace_mirror

    check_file_size(str(name), content)
    tenant_key = effective_tenant_key()
    mirror_node = mutate_workspace_mirror(
        workspace_id,
        tenant_key=tenant_key,
        mutate=lambda mirror: _mutate_get_or_create_child_file(
            mirror,
            tenant_key,
            workspace_id,
            parent_id,
            name,
            content,
        ),
    )
    if mirror_node is not None:
        return mirror_node
    node = resolve_vfs_repositories().node.get_child(
        db,
        tenant_key=tenant_key,
        workspace_id=workspace_id,
        parent_id=parent_id,
        name=name,
        node_type="file",
    )
    if node:
        return node
    return resolve_vfs_repositories().node.create_node(
        db,
        tenant_key=tenant_key,
        workspace_id=workspace_id,
        parent_id=parent_id,
        name=name,
        node_type="file",
        content_text=content,
        version_no=1,
    )


def _mutate_get_or_create_child_file(
    mirror,
    tenant_key: str,
    workspace_id: int,
    parent_id: int,
    name: str,
    content: str,
):
    from iruka_vfs.dependencies import get_vfs_dependencies
    from iruka_vfs.mirror.indexing import insert_child_locked, mirror_node_path_locked
    parent = mirror.nodes.get(parent_id)
    if not parent or parent.node_type != "dir":
        raise ValueError(f"invalid virtual parent: {parent_id}")
    parent_path = mirror_node_path_locked(mirror, parent)
    target_path = f"{parent_path.rstrip('/')}/{name}" if parent_path != "/" else f"/{name}"
    existing_id = mirror.path_to_id.get(target_path)
    if existing_id is not None:
        return mirror.nodes[existing_id], False
    total = check_workspace_totals(mirror, added_nodes=1, content=content)
    node = get_vfs_dependencies().VirtualFileNode(
        id=mirror.next_temp_id,
        tenant_id=tenant_key,
        workspace_id=workspace_id,
        parent_id=parent_id,
        name=name,
        node_type="file",
        content_text=content,
        version_no=1,
        created_at=utc_now(),
        updated_at=utc_now(),
    )
    mirror.next_temp_id -= 1
    mirror.nodes[int(node.id)] = node
    mirror.content_bytes = total
    insert_child_locked(mirror, node)
    mirror.path_to_id[target_path] = int(node.id)
    mirror.mark_node_dirty(int(node.id), structure=True)
    mirror.revision += 1
    record_change(mirror, "created", target_path, node_type="file", version=1)
    _cache_metric_inc("write_ops")
    return node, True


def write_file(db: Session, node, content: str, *, op: str) -> int:
    from iruka_vfs import constants
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories
    from iruka_vfs.mirror.mutation import mutate_workspace_mirror

    check_file_size(str(getattr(node, "name", "") or "file"), content)
    next_version = mutate_workspace_mirror(
        int(node.workspace_id),
        tenant_key=getattr(node, "tenant_id", None),
        mutate=lambda mirror: _mutate_write_file(mirror, node, content),
    )
    if next_version is not None:
        return int(next_version)
    if not constants.MEMORY_CACHE_ENABLED:
        base_version = node.version_no
        next_version = base_version + 1
        node.content_text = content
        node.version_no = next_version
        node.updated_at = utc_now()
        resolve_vfs_repositories().node.touch_node(db, node=node)
        return int(next_version)

    next_version = _update_cache_after_write(node, content, op=op)
    return int(next_version)


def _mutate_write_file(mirror, node, content: str):
    from iruka_vfs.mirror.indexing import mirror_node_path_locked, rebuild_workspace_mirror_indexes_locked
    mirror_node = mirror.nodes.get(int(node.id))
    if mirror_node is None:
        mirror.nodes[int(node.id)] = node
        mirror_node = node
        rebuild_workspace_mirror_indexes_locked(mirror)
    total = check_workspace_totals(mirror, content=content, previous=mirror_node.content_text or "")
    base_version = int(mirror_node.version_no or 1)
    next_version = base_version + 1
    previous_content = str(mirror_node.content_text or "")
    if previous_content != content:
        record_file_version(mirror, int(mirror_node.id), version_no=base_version, content=previous_content)
    mirror_node.content_text = content
    mirror.content_bytes = total
    mirror_node.version_no = next_version
    mirror_node.updated_at = utc_now()
    mirror.mark_node_dirty(int(mirror_node.id), structure=False)
    mirror.revision += 1
    record_change(
        mirror,
        "modified",
        mirror_node_path_locked(mirror, mirror_node),
        node_type="file",
        version=next_version,
    )
    _cache_metric_inc("write_ops")
    return next_version, True


def move_node(db: Session, node, *, parent_id: int, name: str) -> int:
    from iruka_vfs.mirror.mutation import mutate_workspace_mirror

    next_version = mutate_workspace_mirror(
        int(node.workspace_id),
        tenant_key=getattr(node, "tenant_id", None),
        mutate=lambda mirror: _mutate_move_node(mirror, node, parent_id=parent_id, name=name),
    )
    if next_version is not None:
        # The node is marked dirty in the mirror and the checkpoint writes the move.
        # Nothing goes through the request session.
        return int(next_version)
    next_version = int(getattr(node, "version_no", 1) or 1) + 1
    _persist_node_metadata(db, node, parent_id=parent_id, name=name, version_no=next_version)
    return int(next_version)


def _mutate_move_node(mirror, node, *, parent_id: int, name: str):
    from iruka_vfs.mirror.indexing import move_indexed_node_locked, rebuild_workspace_mirror_indexes_locked
    mirror_node = mirror.nodes.get(int(node.id))
    if mirror_node is None:
        mirror.nodes[int(node.id)] = node
        mirror_node = node
        rebuild_workspace_mirror_indexes_locked(mirror)
    old_path, new_path = move_indexed_node_locked(mirror, mirror_node, int(parent_id), str(name))
    mirror_node.version_no = int(mirror_node.version_no or 1) + 1
    mirror_node.updated_at = utc_now()
    mirror.mark_node_dirty(int(mirror_node.id), structure=True)
    mirror.revision += 1
    record_change(
        mirror,
        "moved",
        new_path,
        node_type=str(mirror_node.node_type or "file"),
        version=int(mirror_node.version_no),
        old_path=old_path,
    )
    _cache_metric_inc("write_ops")
    return int(mirror_node.version_no), True


def delete_node(db: Session, node) -> None:
    from iruka_vfs.mirror.mutation import mutate_workspace_mirror

    tenant_key = getattr(node, "tenant_id", None)
    in_mirror = mutate_workspace_mirror(
        int(node.workspace_id),
        tenant_key=tenant_key,
        mutate=lambda mirror: _mutate_delete_node(mirror, node),
    )
    if in_mirror is None:
        _persist_delete_node(db, node)


def delete_nodes(db: Session, nodes: list) -> None:
    """Delete several nodes in one mirror mutation; give children before their parents."""
    from iruka_vfs.mirror.mutation import mutate_workspace_mirror

    if not nodes:
        return
    if len(nodes) == 1:
        delete_node(db, nodes[0])
        return

    def mutate(mirror):
        changed = False
        affected_parents: set[int] = set()
        for node in nodes:
            changed = _mutate_delete_node(mirror, node, affected_parents=affected_parents)[1] or changed
        # Compact each surviving directory once, after all removals.
        for parent_id in affected_parents:
            if parent_id in mirror.nodes:
                _prune_children(mirror, parent_id)
        return changed, changed

    in_mirror = mutate_workspace_mirror(
        int(nodes[0].workspace_id), tenant_key=getattr(nodes[0], "tenant_id", None), mutate=mutate
    )
    if in_mirror is None:
        for node in nodes:
            _persist_delete_node(db, node)


def _prune_children(mirror, parent_id: int) -> None:
    children = [key for key in mirror.children_by_parent.get(parent_id, ()) if key in mirror.nodes]
    if children:
        mirror.children_by_parent[parent_id] = children
    else:
        mirror.children_by_parent.pop(parent_id, None)


def _mutate_delete_node(mirror, node, *, affected_parents: set[int] | None = None):
    from iruka_vfs.mirror.indexing import mirror_node_path_locked, remove_child_locked

    node_id = int(node.id)
    doomed = mirror.nodes.get(node_id)
    if doomed is None:
        return False, False
    path = mirror_node_path_locked(mirror, doomed)
    total = check_workspace_totals(mirror, previous=doomed.content_text or "")
    if doomed.parent_id is not None:
        if affected_parents is None:
            remove_child_locked(mirror, doomed)
        else:
            affected_parents.add(int(doomed.parent_id))
    record_change(
        mirror,
        "deleted",
        path,
        node_type=str(doomed.node_type or "file"),
        version=None,
    )
    drop_file_history(mirror, node_id)
    del mirror.nodes[node_id]
    mirror.content_bytes = total
    mirror.path_to_id.pop(path, None)
    mirror.children_by_parent.pop(node_id, None)
    # A delta of surviving nodes cannot express a deletion, including a temporary
    # node which never had a repository row. Replace the Redis base snapshot.
    mirror.nodes_snapshot_stale = True
    if mirror.cwd_node_id == node_id:
        from iruka_vfs.constants import VFS_ROOT

        mirror.cwd_node_id = mirror.path_to_id.get(VFS_ROOT, mirror.root_id)
        mirror.dirty_session = True
    for name, state in mirror.agents.items():
        if state.get("cwd") == node_id:
            state.pop("cwd", None)
            mirror.changed_agents.add(name)
    if mirror.background_id:
        mirror.changed_node_ids.add(node_id)
    mirror.dirty_structure_node_ids.discard(node_id)
    mirror.dirty_content_node_ids.discard(node_id)
    if node_id > 0:
        # It has a row in the repository; the checkpoint removes it. A node with a temporary
        # id was never written.
        mirror.deleted_node_ids.append(node_id)
    mirror.revision += 1
    _cache_metric_inc("write_ops")
    return True, True


def _persist_node_metadata(db: Session, node, *, parent_id: int, name: str, version_no: int) -> None:
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories
    from iruka_vfs.mirror.context import effective_tenant_key

    tenant_key = effective_tenant_key(getattr(node, "tenant_id", None))
    resolve_vfs_repositories().node.update_node_content(
        db,
        node_id=int(node.id),
        tenant_key=tenant_key,
        parent_id=int(parent_id),
        name=str(name),
        node_type=str(getattr(node, "node_type", "file") or "file"),
        content_text=str(getattr(node, "content_text", "") or ""),
        version_no=int(version_no),
    )


def _persist_delete_node(db: Session, node) -> None:
    """Delete straight from the repository: only for a workspace that has no mirror."""
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories
    from iruka_vfs.mirror.context import effective_tenant_key

    delete_repository_nodes(
        db,
        resolve_vfs_repositories().node,
        tenant_key=effective_tenant_key(getattr(node, "tenant_id", None)),
        workspace_id=int(node.workspace_id),
        node_ids=[int(node.id)],
    )


def delete_repository_nodes(db, repository, *, tenant_key: str, workspace_id: int, node_ids: list[int]) -> None:
    """Remove node rows, children before their directory, as ``node_ids`` is ordered."""
    delete_nodes = getattr(repository, "delete_nodes", None)
    if delete_nodes is not None:
        delete_nodes(db, tenant_key=tenant_key, workspace_id=workspace_id, node_ids=list(node_ids))
        return
    # A host-supplied repository written before delete_nodes existed: load each row in
    # this session and delete it there.
    for node_id in node_ids:
        row = repository.get_node(db, int(node_id), tenant_key)
        if row is not None:
            db.delete(row)
            db.flush()


def must_get_node(db: Session, node_id: int | None, *, workspace_id: int | None = None):
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories
    from iruka_vfs.mirror.context import active_workspace_mirror, effective_tenant_key
    from iruka_vfs.mirror.serialization import get_workspace_mirror

    if not node_id:
        raise ValueError("missing virtual node id")
    tenant_key = effective_tenant_key()
    # A newly created directory has only a temporary id until the next
    # checkpoint. Redis commands keep the live mirror pinned under the lock.
    mirror = (
        get_workspace_mirror(workspace_id, tenant_key=tenant_key)
        if workspace_id is not None
        else active_workspace_mirror()
    )
    if mirror is not None:
        with mirror.lock:
            node = mirror.nodes.get(int(node_id))
    else:
        node = resolve_vfs_repositories().node.get_node(db, node_id, tenant_key)
    if not node or (workspace_id is not None and int(node.workspace_id) != int(workspace_id)):
        raise ValueError(f"virtual node not found: {node_id}")
    return node
