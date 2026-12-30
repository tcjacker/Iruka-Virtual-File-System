from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from iruka_vfs.dependency_resolution import resolve_repository_backend, resolve_vfs_repositories


def _node_model():
    from iruka_vfs.dependencies import get_vfs_dependencies

    return get_vfs_dependencies().VirtualFileNode


def ends_in_dot_or_dotdot(path: str) -> bool:
    """Check the last component before resolution erases '.' and '..'."""
    return path.rstrip("/").rsplit("/", 1)[-1] in {".", ".."}


def resolve_parent_for_create(
    db: Session,
    workspace_id: int,
    cwd_node_id: int,
    raw_path: str,
) -> tuple[Any | None, str]:

    # A trailing slash requires a directory. Only callers creating directories
    # may strip it: otherwise a failed lookup of "file/" can overwrite "file".
    parent_path, _, leaf = raw_path.rpartition("/")
    if leaf in {"", ".", ".."}:
        return None, ""
    if not parent_path:
        base = "/" if raw_path.startswith("/") else "."
        parent = resolve_path(db, workspace_id, cwd_node_id, base)
        return parent, leaf
    parent = resolve_path(db, workspace_id, cwd_node_id, parent_path)
    if not parent or parent.node_type != "dir":
        return None, leaf
    return parent, leaf


def resolve_path(db: Session, workspace_id: int, cwd_node_id: int, path: str) -> Any | None:
    from iruka_vfs.mirror.context import effective_tenant_key
    from iruka_vfs.mirror.indexing import mirror_node_path_locked
    from iruka_vfs.mirror.serialization import get_workspace_mirror
    from iruka_vfs.runtime.filesystem import get_or_create_root, must_get_node

    if not path:
        return None
    parts = [item for item in path.split("/") if item]
    # "a/" walks through a directory just like "a/.". Neither may resolve
    # to a regular file, even when the next step would go back up via "..".
    if path.endswith("/"):
        parts.append(".")
    tenant_key = effective_tenant_key()
    mirror = get_workspace_mirror(workspace_id, tenant_key=tenant_key)
    if mirror:
        with mirror.lock:
            current = mirror.nodes.get(mirror.root_id if path.startswith("/") else cwd_node_id)
            if not current:
                return None
            # Check components in order (including "file/.." and missing/..)
            # but use the existing absolute path index instead of scanning
            # every sibling of each directory on the way.
            prefix = None
            for part in parts:
                if current.node_type != "dir":
                    return None
                if part == ".":
                    continue
                if part == "..":
                    if current.parent_id is None:
                        continue
                    parent = mirror.nodes.get(current.parent_id)
                    if not parent:
                        return None
                    current = parent
                    prefix = None
                    continue
                if prefix is None:
                    prefix = mirror_node_path_locked(mirror, current).rstrip("/")
                prefix = f"{prefix}/{part}"
                child_id = mirror.path_to_id.get(prefix)
                child = mirror.nodes.get(child_id) if child_id is not None else None
                if child is None or child.parent_id != current.id or child.name != part:
                    return None
                current = child
            return current
    if path.startswith("/"):
        current = get_or_create_root(db, workspace_id)
    else:
        current = must_get_node(db, cwd_node_id)

    repositories = resolve_vfs_repositories()
    # In-memory profiles may receive a host Session. Its SQL tables do not
    # hold the files, even while seeding before the mirror exists.
    use_repository = db is None or resolve_repository_backend() == "memory"

    for part in parts:
        if current.node_type != "dir":
            return None
        if part == ".":
            continue
        if part == "..":
            if current.parent_id is None:
                continue
            if use_repository:
                parent = repositories.node.get_node(db, int(current.parent_id), tenant_key)
            else:
                node_model = _node_model()
                parent = db.scalars(
                    select(node_model).where(
                        node_model.tenant_id == tenant_key,
                        node_model.id == current.parent_id,
                    )
                ).first()
            if not parent:
                return None
            current = parent
            continue

        if use_repository:
            child = repositories.node.get_child(
                db,
                tenant_key=tenant_key,
                workspace_id=workspace_id,
                parent_id=int(current.id),
                name=part,
                node_type="dir",
            ) or repositories.node.get_child(
                db,
                tenant_key=tenant_key,
                workspace_id=workspace_id,
                parent_id=int(current.id),
                name=part,
                node_type="file",
            )
        else:
            node_model = _node_model()
            child = db.scalars(
                select(node_model).where(
                    node_model.tenant_id == tenant_key,
                    node_model.workspace_id == workspace_id,
                    node_model.parent_id == current.id,
                    node_model.name == part,
                )
            ).first()
        if not child:
            return None
        current = child

    return current


def list_children(db: Session, workspace_id: int, parent_id: int) -> list[Any]:
    from iruka_vfs.mirror.context import effective_tenant_key
    from iruka_vfs.mirror.serialization import get_workspace_mirror
    from iruka_vfs.service_ops.state import workspace_state_uses_redis

    tenant_key = effective_tenant_key()
    mirror = None if workspace_state_uses_redis() else get_workspace_mirror(workspace_id, tenant_key=tenant_key)
    if mirror is None:
        mirror = get_workspace_mirror(workspace_id, tenant_key=tenant_key)
    if mirror:
        with mirror.lock:
            return [mirror.nodes[child_id] for child_id in mirror.children_by_parent.get(parent_id, [])]
    if db is None:
        return [
            node
            for node in resolve_vfs_repositories().node.list_workspace_nodes(db, workspace_id, tenant_key)
            if int(getattr(node, "parent_id", -1) or -1) == int(parent_id)
        ]
    node_model = _node_model()
    return db.scalars(
        select(node_model)
        .where(
            node_model.tenant_id == tenant_key,
            node_model.workspace_id == workspace_id,
            node_model.parent_id == parent_id,
        )
        .order_by(node_model.node_type.asc(), node_model.name.asc())
    ).all()


def node_path(db: Session, node: Any) -> str:
    from iruka_vfs.mirror.context import effective_tenant_key
    from iruka_vfs.mirror.indexing import mirror_node_path_locked
    from iruka_vfs.mirror.serialization import get_workspace_mirror
    from iruka_vfs.service_ops.state import workspace_state_uses_redis

    tenant_key = effective_tenant_key(getattr(node, "tenant_id", None))
    mirror = None if workspace_state_uses_redis() else get_workspace_mirror(int(node.workspace_id), tenant_key=tenant_key)
    if mirror is None:
        mirror = get_workspace_mirror(int(node.workspace_id), tenant_key=tenant_key)
    if mirror:
        with mirror.lock:
            mirror_node = mirror.nodes.get(int(node.id), node)
            return mirror_node_path_locked(mirror, mirror_node)
    if node.parent_id is None:
        return "/"
    names = [node.name]
    parent_id = node.parent_id
    repositories = resolve_vfs_repositories()
    seen = {int(node.id)}
    while parent_id is not None:
        if int(parent_id) in seen:
            from iruka_vfs.mirror.indexing import WorkspaceTreeCorruptError

            raise WorkspaceTreeCorruptError(int(node.workspace_id), int(parent_id))
        seen.add(int(parent_id))
        if db is None:
            parent = repositories.node.get_node(db, int(parent_id), tenant_key)
        else:
            node_model = _node_model()
            parent = db.scalars(
                select(node_model).where(
                    node_model.tenant_id == tenant_key,
                    node_model.id == parent_id,
                )
            ).first()
        if not parent:
            break
        if parent.parent_id is None:
            break
        names.append(parent.name)
        parent_id = parent.parent_id
    return "/" + "/".join(reversed(names))
