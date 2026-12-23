from __future__ import annotations

from sqlalchemy.orm import Session


def render_tree_lines(
    db: Session,
    workspace_id: int,
    parent_id: int,
    prefix: str,
    out: list[str],
    *,
    depth: int = 0,
    max_depth: int | None = None,
    max_entries: int | None = None,
) -> bool:
    """Append tree lines to ``out``. Returns False once ``max_entries`` stopped it early."""
    from iruka_vfs.pathing.resolution import list_children

    if max_depth is not None and depth >= max_depth:
        return True
    children = list_children(db, workspace_id, parent_id)
    for idx, node in enumerate(children):
        if max_entries is not None and len(out) > max_entries:
            return False
        last = idx == len(children) - 1
        branch = "└── " if last else "├── "
        label = f"{node.name}/" if node.node_type == "dir" else node.name
        out.append(f"{prefix}{branch}{label}")
        if node.node_type == "dir":
            complete = render_tree_lines(
                db,
                workspace_id,
                node.id,
                f"{prefix}{'    ' if last else '│   '}",
                out,
                depth=depth + 1,
                max_depth=max_depth,
                max_entries=max_entries,
            )
            if not complete:
                return False
    return True


def render_virtual_tree(
    db: Session,
    workspace_id: int,
    *,
    max_depth: int | None = None,
    max_entries: int | None = None,
) -> str:
    from iruka_vfs.runtime.filesystem import get_or_create_root

    root = get_or_create_root(db, workspace_id)
    lines = ["/"]
    limit = max_entries if max_entries and max_entries > 0 else None
    complete = render_tree_lines(
        db, workspace_id, root.id, prefix="", out=lines, depth=0, max_depth=max_depth, max_entries=limit
    )
    if not complete:
        del lines[limit + 1 :]
        lines.append(f"... (outline limited to {limit} entries; use ls or find to see the rest)")
    return "\n".join(lines)
