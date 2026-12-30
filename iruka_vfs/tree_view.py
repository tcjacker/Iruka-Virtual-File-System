from __future__ import annotations

from contextlib import nullcontext

from sqlalchemy.orm import Session


def render_tree_lines(
    db: Session,
    workspace_id: int,
    parent_id: int | None,
    prefix: str,
    out: list[str],
    *,
    depth: int = 0,
    max_depth: int | None = None,
    max_entries: int | None = None,
) -> bool:
    """Append tree lines to ``out``. Returns False once ``max_entries`` stopped it early."""
    from iruka_vfs.mirror.indexing import WorkspaceTreeCorruptError
    from iruka_vfs.mirror.serialization import get_workspace_mirror
    from iruka_vfs.pathing.resolution import list_children
    from iruka_vfs.runtime.filesystem import get_or_create_root

    if max_depth is not None and depth >= max_depth:
        return True
    # Use the same snapshot for every directory. In Redis a separate
    # list_children() call per directory would reload the entire workspace.
    mirror = get_workspace_mirror(workspace_id)

    def entries(parent, indent):
        children = (
            mirror.children_by_parent.get(parent, ()) if mirror is not None
            else list_children(db, workspace_id, parent)
        )
        for index, item in enumerate(children):
            node = mirror.nodes[item] if mirror is not None else item
            yield node, indent, index + 1 == len(children)

    with mirror.lock if mirror is not None else nullcontext():
        if parent_id is None:
            parent_id = mirror.root_id if mirror is not None else get_or_create_root(db, workspace_id).id
        visited = {parent_id}
        # One iterator per open directory lets a bounded outline stop without
        # building an intermediate list of every file in a wide directory.
        stack = [entries(parent_id, prefix)]
        while stack:
            entry = next(stack[-1], None)
            if entry is None:
                stack.pop()
                continue
            if max_entries is not None and len(out) > max_entries:
                return False
            node, indent, last = entry
            branch = "└── " if last else "├── "
            label = f"{node.name}/" if node.node_type == "dir" else node.name
            out.append(f"{indent}{branch}{label}")
            if node.node_type == "dir" and (max_depth is None or depth + len(stack) < max_depth):
                if node.id in visited:
                    raise WorkspaceTreeCorruptError(workspace_id, node.id)
                visited.add(node.id)
                stack.append(entries(node.id, indent + ("    " if last else "│   ")))
    return True


def render_virtual_tree(
    db: Session,
    workspace_id: int,
    *,
    max_depth: int | None = None,
    max_entries: int | None = None,
) -> str:
    lines = ["/"]
    limit = max_entries if max_entries and max_entries > 0 else None
    complete = render_tree_lines(
        db, workspace_id, None, prefix="", out=lines, depth=0, max_depth=max_depth, max_entries=limit
    )
    if not complete:
        del lines[limit + 1 :]
        lines.append(f"... (outline limited to {limit} entries; use ls or find to see the rest)")
    return "\n".join(lines)
