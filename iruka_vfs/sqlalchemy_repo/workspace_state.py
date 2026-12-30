"""File history and named agents saved with the file transaction."""
from __future__ import annotations

from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from iruka_vfs import constants
from iruka_vfs.errors import WorkspaceDurabilityError
from iruka_vfs.models import WorkspaceMirror
from iruka_vfs.sqlalchemy_models import VFSFileVersion as Version, VFSNamedAgent as Agent


def _scope(model, mirror):
    return (model.workspace_id == mirror.workspace_id, model.tenant_id == mirror.tenant_key)


def load_agents(db: Session, mirror: WorkspaceMirror) -> None:
    for row in db.scalars(select(Agent).where(*_scope(Agent, mirror))):
        state = {"guidance": row.guidance_json}
        if row.cwd_node_id is not None:
            node = mirror.nodes.get(row.cwd_node_id)
            if node is not None and node.node_type == "dir":
                state["cwd"] = row.cwd_node_id
        mirror.agents[row.name] = state


def save_agents(db: Session, mirror: WorkspaceMirror, remap: dict[int, int]) -> None:
    """The session lock serializes replacements, including concurrent first use of a name."""
    if not mirror.changed_agents:
        return
    rows = []
    for name in sorted(mirror.changed_agents):
        state = mirror.agents[name]
        cwd = state.get("cwd")
        if cwd is not None:
            node = mirror.nodes.get(cwd)
            if node is None or node.node_type != "dir":
                raise ValueError("named agent has an invalid working directory")
            cwd = remap.get(cwd, cwd)
        rows.append(dict(
            tenant_id=mirror.tenant_key, workspace_id=mirror.workspace_id, name=name,
            cwd_node_id=cwd, guidance_json=state.get("guidance", {}),
        ))
    db.execute(delete(Agent).where(*_scope(Agent, mirror), Agent.name.in_(mirror.changed_agents)))
    db.execute(insert(Agent), rows)


def history_size(db: Session, mirror: WorkspaceMirror) -> int:
    return int(db.scalar(select(func.sum(Version.char_count)).where(*_scope(Version, mirror))) or 0)


def validate_history(db: Session, mirror: WorkspaceMirror) -> int:
    """Reject ambiguous restore targets after an external SQL import."""
    from iruka_vfs.dependencies import get_vfs_dependencies

    node = get_vfs_dependencies().VirtualFileNode
    conflict = db.scalar(
        select(Version.node_id)
        .join(node, node.id == Version.node_id)
        .where(*_scope(Version, mirror), Version.version_no >= node.version_no)
        .limit(1)
    )
    if conflict is not None:
        raise WorkspaceDurabilityError(
            f"file {conflict} has a current SQL version overlapping retained history. "
            "Advance version_no beyond the retained versions before refreshing"
        )
    return history_size(db, mirror)


def read_versions(db: Session, mirror: WorkspaceMirror, node, *, include_content: bool) -> list[dict]:
    """A metadata-only history request never fetches the earlier bodies."""
    columns = [Version.version_no, Version.char_count, Version.replaced_at]
    if include_content:
        columns.append(Version.content_text)
    rows = db.execute(
        select(*columns).where(*_scope(Version, mirror), Version.node_id == node.id)
        .order_by(Version.version_no.desc())
    )
    return [
        {
            "version": row.version_no, "current": False, "chars": row.char_count,
            "replaced_at": row.replaced_at,
            **({"content": row.content_text} if include_content else {}),
        }
        for row in rows
    ]


def _batches(ids):
    ids = list(ids)
    for start in range(0, len(ids), 500):
        yield ids[start:start + 500]


def _trim_files(db, scope, node_ids, limit):
    """Only inspect histories of files that could have exceeded the version cap."""
    removed = 0
    for batch in _batches(node_ids):
        rank = func.row_number().over(partition_by=Version.node_id, order_by=Version.id.desc())
        ranked = select(Version.id, rank.label("position")).where(*scope, Version.node_id.in_(batch)).subquery()
        excess = select(ranked.c.id).where(ranked.c.position > limit)
        statement = delete(Version).where(Version.id.in_(excess)).execution_options(synchronize_session=False)
        if db.get_bind().dialect.delete_returning:
            removed += sum(db.scalars(statement.returning(Version.char_count)))
        else:
            # Older SQLite engines lack DELETE RETURNING. The surrounding
            # workspace transaction still holds the writer lock.
            removed += db.scalar(select(func.sum(Version.char_count)).where(Version.id.in_(excess))) or 0
            db.execute(statement)
    return removed


def _trim_workspace(db, scope, total, limit):
    """Evict a prefix of the workspace's insertion order without fetching bodies."""
    if limit <= 0 or total <= limit:
        return total
    last = None
    rows = db.execute(
        select(Version.id, Version.char_count).where(*scope).order_by(Version.id)
        .execution_options(yield_per=256)
    )
    try:
        for last, chars in rows:
            total -= chars
            if total <= limit:
                break
    finally:
        rows.close()
    if last is not None:
        db.execute(delete(Version).where(*scope, Version.id <= last))
    return total


def save_versions(db: Session, mirror: WorkspaceMirror, remap: dict[int, int], total: int) -> int:
    """Append only this command's prior bodies and return the new character count.

    The count lives in the SQL receipt. Normal edits never scan unrelated
    files. Deletion may have cascaded before this point, so recount then.
    """
    scope = _scope(Version, mirror)
    if mirror.deleted_node_ids:
        for batch in _batches(mirror.deleted_node_ids):
            # SQLite hosts can have foreign key enforcement turned off.
            db.execute(delete(Version).where(*scope, Version.node_id.in_(batch)))
        total = history_size(db, mirror)
    if not mirror.pending_versions:
        return total

    limit = constants.VFS_FILE_HISTORY_MAX_VERSIONS
    rows = []
    check_limits = set()
    for entry in mirror.pending_versions:
        temporary = entry["node_id"]
        if temporary not in mirror.nodes:
            continue  # a file removed later in the same command
        node_id = remap.get(temporary, temporary)
        chars = len(entry["content"])
        total += chars
        rows.append(dict(
            tenant_id=mirror.tenant_key, workspace_id=mirror.workspace_id, node_id=node_id,
            version_no=entry["version"], content_text=entry["content"],
            replaced_at=entry["replaced_at"], char_count=chars,
        ))
        if entry["version"] > limit:
            check_limits.add(node_id)
    if rows:
        db.execute(insert(Version), rows)
        total -= _trim_files(db, scope, check_limits, limit)
        total = _trim_workspace(db, scope, total, constants.VFS_FILE_HISTORY_MAX_CHARS)
    return total


def import_live_state(db: Session, mirror: WorkspaceMirror, previous: WorkspaceMirror) -> None:
    """One-time upgrade of a clean pre-journal snapshot matching the locked SQL receipt.

    Never merge over an existing SQL history or a newer named agent. Older
    Redis histories were unversioned, so only import earlier versions of
    files whose current id, version and body agree with the committed tree.
    """
    from iruka_vfs.mirror.context import normalize_agent_name

    if (previous.tenant_key, previous.workspace_id) != (mirror.tenant_key, mirror.workspace_id):
        raise WorkspaceDurabilityError("cannot import state from a different workspace")
    for name, state in previous.agents.items():
        if name in mirror.agents:
            continue
        normalize_agent_name(name)
        cwd = state.get("cwd")
        if cwd is not None and (cwd not in mirror.nodes or mirror.nodes[cwd].node_type != "dir"):
            state = {key: value for key, value in state.items() if key != "cwd"}
        mirror.agents[name] = state
        mirror.changed_agents.add(name)
    save_agents(db, mirror, {})
    mirror.changed_agents.clear()

    if not previous.file_history or constants.VFS_FILE_HISTORY_MAX_VERSIONS <= 0:
        return
    if db.scalar(select(Version.id).where(*_scope(Version, mirror)).limit(1)) is not None:
        return
    pending = []
    max_chars = constants.VFS_FILE_HISTORY_MAX_CHARS
    for node_id, entries in previous.file_history.items():
        node = mirror.nodes.get(node_id)
        old = previous.nodes.get(node_id)
        if node is None or old is None or node.node_type != "file":
            continue
        if old.version_no != node.version_no or old.content_text != node.content_text:
            continue
        for entry in entries:
            if max_chars > 0 and len(entry["content"]) > max_chars:
                continue
            if 0 < entry["version"] < node.version_no:
                pending.append({**entry, "node_id": node_id})
    mirror.pending_versions = sorted(pending, key=lambda item: item["replaced_at"])
    save_versions(db, mirror, {}, 0)
    mirror.pending_versions = None


def load_history(db: Session, mirror: WorkspaceMirror) -> None:
    """Background edits apply live retention limits across all pending files."""
    for row in db.scalars(select(Version).where(*_scope(Version, mirror)).order_by(Version.id)):
        mirror.file_history.setdefault(row.node_id, []).append({
            "version": row.version_no, "content": row.content_text, "replaced_at": row.replaced_at, "stored": True,
        })


def validate_background_payload(db: Session, payload: dict) -> None:
    """Reject values a PostgreSQL JSON record can hold but the final tables cannot."""
    if db.get_bind().dialect.name != "postgresql":
        return
    from iruka_vfs.sqlalchemy_models import VFSFileNode

    max_name = VFSFileNode.name.type.length
    for row in payload["nodes"]:
        if len(row["name"]) > max_name:
            raise WorkspaceDurabilityError(f"PostgreSQL file names cannot exceed {max_name} characters")
        if "\0" in row["name"] or "\0" in row["content_text"]:
            raise WorkspaceDurabilityError("PostgreSQL cannot store NUL in file names or contents")
    # A shell chain may have replaced the invalid body before it ended.
    for entries in payload["history"].values():
        if any(isinstance(entry, dict) and "\0" in entry["content"] for entry in entries):
            raise WorkspaceDurabilityError("PostgreSQL cannot store NUL in historical file contents")


def checkpoint_auxiliary_state(db: Session, mirror: WorkspaceMirror, remap: dict[int, int]) -> int:
    """Reconcile the bounded, already-trimmed background history at the last batch.

    Prior bodies are immutable. Compare keys only so a checkpoint doesn't
    need to reinsert unchanged bodies or load a second copy from SQL.
    """
    wanted = {
        (remap.get(key, key), entry["version"]): entry
        for key, entries in mirror.file_history.items() for entry in entries
    }
    existing = db.execute(select(Version.id, Version.node_id, Version.version_no).where(*_scope(Version, mirror)))
    obsolete = []
    total = sum(len(entry["content"]) for entry in wanted.values())
    for row in existing:
        if wanted.pop((row.node_id, row.version_no), None) is None:
            obsolete.append(row.id)
    for batch in _batches(obsolete):
        db.execute(delete(Version).where(*_scope(Version, mirror), Version.id.in_(batch)))
    if wanted:
        rows = [
            dict(tenant_id=mirror.tenant_key, workspace_id=mirror.workspace_id, node_id=key,
                 version_no=version, content_text=entry["content"], replaced_at=entry["replaced_at"],
                 char_count=len(entry["content"]))
            for (key, version), entry in sorted(wanted.items(), key=lambda pair: pair[1]["replaced_at"])
        ]
        db.execute(insert(Version), rows)

    # Agent names are bounded. Only changed names need replacement.
    if mirror.agents:
        saved = {
            row.name: (row.cwd_node_id, row.guidance_json)
            for row in db.scalars(select(Agent).where(*_scope(Agent, mirror)))
        }
        mirror.changed_agents = {
            name for name, state in mirror.agents.items()
            if saved.get(name) != (remap.get(state.get("cwd"), state.get("cwd")), state.get("guidance", {}))
        }
        save_agents(db, mirror, remap)
        mirror.changed_agents.clear()
    return total
