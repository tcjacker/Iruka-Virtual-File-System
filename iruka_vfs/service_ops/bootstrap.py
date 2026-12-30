from __future__ import annotations

import json
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, inspect
from sqlalchemy.orm import Session
from sqlalchemy.pool import SingletonThreadPool, StaticPool

from iruka_vfs.constants import (
    VFS_ACCESS_MODE_HOST,
    VFS_ROOT,
)
from iruka_vfs.errors import WorkspaceNotCommittedError
from iruka_vfs.memory_cache import get_node_content, get_node_version
from iruka_vfs.pathing import path_is_under, resolve_path
from iruka_vfs.runtime.filesystem import (
    get_or_create_child_dir,
    get_or_create_child_file,
    get_or_create_repository_session,
    get_or_create_root,
    get_or_create_session,
    write_file,
)
from iruka_vfs.runtime_seed import WorkspaceSeed
from iruka_vfs.mirror.durability import (
    check_engine, durable_background, lock_committed_session, needs_upgrade, require_clean, stamp_rebuilt_tree,
    synchronous_writes, validate_live_snapshot,
)
from iruka_vfs.service_ops.state import (
    get_cached_workspace_state,
    register_runtime_seed,
    set_cached_workspace_state,
)
from iruka_vfs.tree_view import render_virtual_tree
from iruka_vfs.workspace_mirror import (
    assert_workspace_tenant,
    build_workspace_mirror,
    peek_workspace,
    set_active_workspace_scope,
    set_active_workspace_tenant,
    set_workspace_mirror,
    workspace_scope_for_db,
)
from iruka_vfs.workspace_state_serialization import serialize_workspace_mirror


VIRTUAL_PERSISTENCE_BINDING_KEY = "virtual_persistence_binding"


def _repositories():
    from iruka_vfs.dependency_resolution import resolve_vfs_repositories

    return resolve_vfs_repositories()


def persistence_binding_for_db(db: Session | None) -> str:
    if db is None:
        return ""
    bind = db.get_bind()
    engine = getattr(bind, "engine", bind)
    url = getattr(engine, "url", None)
    if url is None:
        return f"{type(engine).__name__}:{id(engine)}"
    return str(url.render_as_string(hide_password=True))


def _assert_workspace_persistence_binding(db: Session | None, workspace: Any) -> str:
    if synchronous_writes() or durable_background():
        check_engine(_engine_of(db))
    current_binding = persistence_binding_for_db(db)
    if not current_binding:
        return ""
    metadata = dict(getattr(workspace, "metadata_json", {}) or {})
    existing_binding = str(metadata.get(VIRTUAL_PERSISTENCE_BINDING_KEY) or "").strip()
    if existing_binding and existing_binding != current_binding:
        raise ValueError(
            f"workspace is bound to persistence target '{existing_binding}', got '{current_binding}'"
        )
    return current_binding


def _engine_of(db: Session | None):
    """The engine behind the caller's session, or None when there is no database to talk to."""
    if db is None or not hasattr(db, "get_bind"):
        return None
    bind = db.get_bind()
    # A session bound to one connection: go to its engine, for a connection of our own.
    return getattr(bind, "engine", bind)


def _ensure_checkpoint_worker_for_db(db: Session | None) -> None:
    from iruka_vfs.mirror.checkpoint import ensure_workspace_checkpoint_worker

    engine = _engine_of(db)
    if engine is not None:
        ensure_workspace_checkpoint_worker(engine, workspace_scope_for_db(db))


def _shares_open_sqlite_transaction(db: Session | None) -> bool:
    """A second session on this connection could commit the caller's writes."""
    engine = _engine_of(db)
    if engine is None or engine.dialect.name != "sqlite" or not isinstance(engine.pool, (StaticPool, SingletonThreadPool)):
        return False
    bind = db.get_bind()
    if isinstance(bind, Connection):
        connection = bind
    elif db.in_transaction():
        connection = db.connection()
    else:
        return False
    return bool(getattr(connection.connection.driver_connection, "in_transaction", False))


@contextmanager
def _setup_session(db: Session | None):
    """A database session of the library's own for setting a workspace up.

    The rows a mirror is built from are written and committed here, never through the
    caller's session: a mirror must not exist before its rows are in the database for
    everyone. Otherwise the background save, which has its own connection, would be writing
    to rows it cannot see, and could not tell "not committed yet" from "rolled back" or
    "the process is gone".

    Yields the caller's session unchanged when there is no engine to connect to (the
    repositories in use then keep nothing in a database). Rolls back if the block raises;
    the block commits through ``_commit_setup``.
    """
    from iruka_vfs.mirror.checkpoint import _apply_db_lock_timeout, _blocked_by_open_transaction

    engine = _engine_of(db)
    if engine is None:
        yield db
        return
    if _shares_open_sqlite_transaction(db):
        raise WorkspaceNotCommittedError(
            "SQLite shares the caller's connection. Commit or roll back its open transaction "
            "before setting up or refreshing the workspace"
        )
    own = Session(bind=engine, expire_on_commit=False)
    try:
        # Bounded waits: a row the caller holds locked gives an error, not a hang with the
        # workspace lock held.
        _apply_db_lock_timeout(own)
        yield own
    except BaseException as exc:
        own.rollback()
        if _blocked_by_open_transaction(exc):
            exc.add_note(
                "a row of this workspace is locked by another transaction, most likely the request's own "
                "(the workspace row was changed or selected FOR UPDATE and not committed). Commit before "
                "ensure() / bootstrap_snapshot(); the wait is bounded by VFS_CHECKPOINT_DB_LOCK_TIMEOUT_MS"
            )
        raise
    finally:
        own.close()


def _commit_setup(own, db) -> None:
    if own is not db:
        own.commit()


def _require_committed_workspace(own, db, workspace: Any, tenant_key: str) -> None:
    """Raise WorkspaceNotCommittedError when our own connection cannot see the workspace row."""
    if own is db:
        return
    repository = _repositories().workspace
    if getattr(repository, "creates_missing_workspace", False):
        return  # these repositories keep the row themselves and add it on first use
    # Setup replaces the caller's metadata with the committed version below.
    # Never mark an unrelated host edit as clean or commit it on the host's behalf.
    state = inspect(workspace, raiseerr=False)
    metadata = state.attrs.get("metadata_json") if state is not None and state.persistent else None
    if metadata is not None and metadata.history.has_changes():
        raise WorkspaceNotCommittedError(
            f"workspace {int(workspace.id)} has pending metadata changes: commit or roll back "
            "the transaction before ensure(), bootstrap_snapshot() or refresh()"
        )
    if repository.get_workspace(own, int(workspace.id), tenant_key) is not None:
        return
    raise WorkspaceNotCommittedError(
        f"workspace {int(workspace.id)} (tenant {tenant_key}) is not in the database yet: commit the "
        "transaction that created the workspace row before ensure() / bootstrap_snapshot(). The "
        "workspace is set up on a separate connection, which only sees committed rows"
    )


def _set_loaded_value(row: Any, name: str, value: Any) -> None:
    """Give the caller's row object a value that is already in the database.

    Through set_committed_value for an ORM object, so the caller's session does not write
    the row again (and take a lock on it) at its next flush.
    """
    try:
        from sqlalchemy.orm.attributes import set_committed_value

        set_committed_value(row, name, value)
    except Exception:
        setattr(row, name, value)


def ensure_virtual_workspace(
    db: Session,
    workspace: Any,
    workspace_seed: WorkspaceSeed,
    *,
    include_tree: bool = True,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    persistence_binding = _assert_workspace_persistence_binding(db, workspace)
    _ensure_checkpoint_worker_for_db(db)
    register_runtime_seed(int(workspace.id), tenant_key, workspace_seed, scope_key=scope_key)
    set_active_workspace_tenant(tenant_key)
    set_active_workspace_scope(scope_key)
    try:
        live = _use_live_mirror(db, workspace, tenant_key=tenant_key, scope_key=scope_key, include_tree=include_tree)
        if live is not None:
            return live
        with _workspace_bootstrap_lock(int(workspace.id), tenant_key, scope_key):
            # Another process may have built the mirror while this one waited for the lock.
            live = _use_live_mirror(
                db, workspace, tenant_key=tenant_key, scope_key=scope_key, include_tree=include_tree
            )
            if live is not None:
                return live

            with _setup_session(db) as own:
                locked = None
                if synchronous_writes() or durable_background():
                    locked = lock_committed_session(own, int(workspace.id), tenant_key, rebuilding=True)
                _require_committed_workspace(own, db, workspace, tenant_key)
                if durable_background():
                    from iruka_vfs.mirror.background import generation, publish_recovered

                    if locked is not None and generation(locked):
                        # Replay before applying any seed additions. A pending
                        # deletion or move can refer to one of the seed paths.
                        _, ref, _ = _bootstrap_ref_key(workspace.id, tenant_key, scope_key)
                        state = publish_recovered(own, locked, ref)
                        return _live_state(db, workspace, tenant_key, scope_key, include_tree, state)
                repositories = _repositories()
                root = repositories.node.get_root(own, int(workspace.id), tenant_key)
                seeded = set()
                files = _normalized_seed_files(workspace_seed)
                if root is None:
                    # Validate the complete tree before creating even the root. An
                    # in-memory repository cannot roll back a partial seed.
                    _plan_seed_additions(files)
                    root = get_or_create_root(own, workspace.id)
                else:
                    # Reopening a durable tree must not undo an rm or mv. Consult
                    # the committed seed manifest, even if the host row is stale.
                    stored = repositories.workspace.get_workspace(own, int(workspace.id), tenant_key)
                    metadata = getattr(stored, "metadata_json", None) or {}
                    if metadata.get("virtual_workspace_ready"):
                        seeded.update(metadata.get("virtual_workspace_files") or ())
                    files = {path: content for path, content in files.items() if path not in seeded}
                    if files:
                        existing = repositories.node.list_workspace_nodes(own, int(workspace.id), tenant_key)
                        _plan_seed_additions(files, existing=existing)
                get_or_create_child_dir(own, workspace.id, root.id, "workspace")

                for path, content in files.items():
                    seed_workspace_file(
                        own,
                        workspace.id,
                        path,
                        content,
                        op="sync_from_workspace_files",
                        overwrite_existing=False,
                    )
                    _keep_bootstrap_lock(int(workspace.id), tenant_key, scope_key)

                return _finalize_workspace_bootstrap(
                    own,
                    db,
                    workspace,
                    workspace_seed,
                    tenant_key=tenant_key,
                    scope_key=scope_key,
                    persistence_binding=persistence_binding,
                    include_tree=include_tree,
                    previously_seeded=seeded,
                )
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def _use_live_mirror(
    db: Session, workspace: Any, *, tenant_key: str, scope_key: str, include_tree: bool
) -> dict[str, Any] | None:
    """The workspace's state if its mirror is live in the state store, else None."""
    # Durable profiles verify the commit identity even on a cache hit.
    mirror = peek_workspace(workspace.id, tenant_key=tenant_key, scope_key=scope_key)
    if mirror is not None and synchronous_writes():
        mirror = validate_live_snapshot(db, workspace, mirror)
    elif mirror is not None and durable_background():
        from iruka_vfs.mirror.background import validate_background

        mirror = validate_background(db, mirror.ref, mirror)
    return _live_state(db, workspace, tenant_key, scope_key, include_tree, mirror)


def _live_state(db, workspace, tenant_key, scope_key, include_tree, mirror):
    cached = get_cached_workspace_state(scope_key, workspace.id, tenant_key=tenant_key)
    if mirror and getattr(mirror, "session_id", None) is not None and (
        not cached or cached.get("session_id") != mirror.session_id
    ):
        # The mirror is live in the state store but this process has not seen it: another
        # process created it, or this one restarted. The store is the source of truth and
        # may hold changes the repository does not have yet, so use it as it is. Building
        # a new mirror from the repository here would overwrite those changes.
        cached = {"workspace_id": workspace.id, "session_id": int(mirror.session_id)}
        set_cached_workspace_state(scope_key, workspace.id, cached, tenant_key=tenant_key)
    if not (cached and mirror):
        return None
    if include_tree:
        cached["tree"] = render_virtual_tree(db, workspace.id)
    return cached


def _bootstrap_ref_key(workspace_id: int, tenant_key: str, scope_key: str):
    from iruka_vfs.service_ops.state import get_workspace_state_store

    store = get_workspace_state_store()
    ref = store.workspace_ref(workspace_id=int(workspace_id), tenant_key=tenant_key, scope_key=scope_key)
    return store, ref, (ref.tenant_key, int(ref.workspace_id), ref.scope_key)


@contextmanager
def _workspace_bootstrap_lock(workspace_id: int, tenant_key: str, scope_key: str):
    """Hold the workspace lock while the mirror is built.

    Without it, processes that start on one new workspace at the same moment each see no
    mirror, each create the tree and a shell session in the database, and the mirror
    published last replaces the others together with whatever was written to them.
    """
    from iruka_vfs import constants
    from iruka_vfs.mirror.mutation import _LOCKED_WORKSPACE_REFS, mark_workspace_lock_held, release_workspace_lock

    store, ref, ref_key = _bootstrap_ref_key(workspace_id, tenant_key, scope_key)
    if ref_key in _LOCKED_WORKSPACE_REFS.get():
        yield
        return
    lock = store.workspace_lock(workspace_ref=ref)
    deadline = time.monotonic() + max(float(constants.VFS_BOOTSTRAP_LOCK_WAIT_SECONDS), 0.0)
    # One attempt waits VFS_REDIS_LOCK_WAIT_SECONDS; a large workspace takes longer to build.
    while not lock.acquire(blocking=True):
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"workspace {workspace_id} is still being set up by another caller after "
                f"{constants.VFS_BOOTSTRAP_LOCK_WAIT_SECONDS:g}s (VFS_BOOTSTRAP_LOCK_WAIT_SECONDS)"
            )
    try:
        with mark_workspace_lock_held(ref, lock):
            yield
    finally:
        release_workspace_lock(lock, workspace_id)


def _keep_bootstrap_lock(workspace_id: int, tenant_key: str, scope_key: str) -> None:
    """Push the lock's expiry out during a long build; raise if it has already run out.

    Called between steps and before the mirror is published. Once the lock has expired
    another process may be building the same workspace, and publishing would replace its
    mirror.
    """
    from iruka_vfs.mirror.mutation import _HELD_WORKSPACE_LOCKS, WorkspaceLockLostError, renew_workspace_lock

    _, _, ref_key = _bootstrap_ref_key(workspace_id, tenant_key, scope_key)
    lock = _HELD_WORKSPACE_LOCKS.get().get(ref_key)
    if lock is not None and not renew_workspace_lock(lock):
        raise WorkspaceLockLostError(
            f"workspace lock expired while workspace {workspace_id} was being set up; the mirror was not "
            "published. Roll the request back and call ensure() again"
        )


def _finalize_workspace_bootstrap(
    own: Session,
    db: Session | None,
    workspace: Any,
    workspace_seed: WorkspaceSeed,
    *,
    tenant_key: str,
    scope_key: str,
    persistence_binding: str,
    include_tree: bool,
    previously_seeded: set[str] | None = None,
) -> dict[str, Any]:
    """Write the metadata and the shell session, commit, and only then publish the mirror.

    ``own`` is the session of ``_setup_session``; ``db`` is the caller's and is not written
    to. A crash between the commit and the publish leaves rows without a mirror, which the
    next ensure() builds from them. The other order would leave a mirror without rows.
    """
    stored = _repositories().workspace.get_workspace(own, int(workspace.id), tenant_key)
    metadata = dict((stored or workspace).metadata_json or {})
    metadata.update(workspace_seed.metadata)
    metadata["tenant_id"] = tenant_key
    metadata["virtual_writable_roots"] = [VFS_ROOT]
    metadata["virtual_readonly_roots"] = []
    metadata.pop("virtual_access_mode", None)  # modes are gone; drop what an older version stored
    seed_paths = {normalize_workspace_path(path, require_file=True) for path in workspace_seed.workspace_files}
    metadata["virtual_workspace_files"] = sorted(seed_paths.union(previously_seeded or ()))
    if persistence_binding:
        metadata[VIRTUAL_PERSISTENCE_BINDING_KEY] = persistence_binding
    metadata["virtual_workspace_ready"] = True
    if stored is None or stored.metadata_json != metadata or str(getattr(stored, "tenant_id", "") or "") != tenant_key:
        _repositories().workspace.update_workspace_metadata(
            own,
            workspace_id=int(workspace.id),
            tenant_key=tenant_key,
            metadata_json=metadata,
        )

    session = get_or_create_session(own, workspace.id)
    mirror = build_workspace_mirror(own, workspace, session=session)
    mirror.scope_key = scope_key
    if synchronous_writes() or durable_background():
        stamp_rebuilt_tree(own, session, mirror)
        _keep_bootstrap_lock(int(workspace.id), tenant_key, scope_key)
    session_id = int(session.id)
    _commit_setup(own, db)
    _set_loaded_value(workspace, "metadata_json", dict(metadata))
    if hasattr(workspace, "tenant_id"):
        _set_loaded_value(workspace, "tenant_id", tenant_key)
    _keep_bootstrap_lock(int(workspace.id), tenant_key, scope_key)
    set_workspace_mirror(mirror)
    snapshot = {
        "workspace_id": workspace.id,
        "session_id": session_id,
    }
    set_cached_workspace_state(scope_key, workspace.id, snapshot, tenant_key=tenant_key)
    if include_tree:
        snapshot["tree"] = render_virtual_tree(own, workspace.id)
    return snapshot


@dataclass(frozen=True)
class PlannedBootstrapNode:
    parent_path: str | None
    path: str
    name: str
    node_type: str
    content_text: str


def plan_workspace_snapshot(workspace_seed: WorkspaceSeed) -> list[PlannedBootstrapNode]:
    """Return every node the seed implies, parents before children."""
    nodes = _plan_seed_additions(_normalized_seed_files(workspace_seed))
    return sorted(nodes, key=lambda item: (_planned_path_depth(item.path), item.path))


def _normalized_seed_files(workspace_seed: WorkspaceSeed) -> dict[str, str]:
    files = {}
    for path, content in workspace_seed.workspace_files.items():
        normalized = normalize_workspace_path(path, require_file=True)
        if normalized in files:
            raise ValueError(f"duplicate workspace seed path: {normalized}")
        files[normalized] = str(content)
    return files


def _plan_seed_additions(files: dict[str, str], *, existing=()) -> list[PlannedBootstrapNode]:
    """Check the proposed additions against the tree that will actually be retained."""
    from iruka_vfs.limits import check_file_size, check_initial_workspace_size

    nodes: dict[str, PlannedBootstrapNode] = {
        "/": PlannedBootstrapNode(parent_path=None, path="/", name="", node_type="dir", content_text=""),
    }
    _plan_dir_node(nodes, VFS_ROOT)
    for normalized, content in files.items():
        if normalized in nodes:
            raise ValueError(f"workspace path exists as directory: {normalized}")
        parent_path, _, name = normalized.rpartition("/")
        _plan_dir_node(nodes, parent_path or "/")
        nodes[normalized] = PlannedBootstrapNode(
            parent_path=parent_path or "/",
            path=normalized,
            name=name,
            node_type="file",
            content_text=content,
        )
    # Parents were inserted first. Follow only seed paths through the committed
    # tree, counting shared directories once and keeping files the host changed.
    by_parent = {(node.parent_id, node.name): node for node in existing}
    retained_ids: dict[str | None, int | None] = {None: None}
    additions = []
    for node in nodes.values():
        if node.parent_path in retained_ids:
            retained = by_parent.get((retained_ids[node.parent_path], node.name))
            if retained is not None:
                if retained.node_type != node.node_type:
                    kind = "directory" if retained.node_type == "dir" else "file"
                    raise ValueError(f"workspace path exists as {kind}: {node.path}")
                retained_ids[node.path] = retained.id
                continue
        if node.node_type == "file":
            check_file_size(node.path, node.content_text)
        additions.append(node)
    check_initial_workspace_size(additions, existing=existing)
    return additions


def _plan_dir_node(nodes: dict[str, PlannedBootstrapNode], path: str) -> None:
    existing = nodes.get(path)
    if existing is not None:
        if existing.node_type != "dir":
            raise ValueError(f"workspace path exists as file: {path}")
        return
    parent_path, _, name = path.rpartition("/")
    resolved_parent = parent_path or "/"
    _plan_dir_node(nodes, resolved_parent)
    nodes[path] = PlannedBootstrapNode(
        parent_path=resolved_parent,
        path=path,
        name=name,
        node_type="dir",
        content_text="",
    )


def _planned_path_depth(path: str) -> int:
    return len([part for part in path.split("/") if part])


def _bulk_insert_bootstrap_nodes(
    db: Session,
    *,
    workspace_id: int,
    tenant_key: str,
    plan: list[PlannedBootstrapNode],
    chunk_size: int,
    after_batch=None,
) -> int:
    """Insert the plan one tree level at a time so each batch knows its parents' ids."""
    batch_size = max(int(chunk_size), 1)
    created_by_path: dict[str, Any] = {}
    levels: dict[int, list[PlannedBootstrapNode]] = {}
    for item in plan:
        levels.setdefault(_planned_path_depth(item.path), []).append(item)

    for depth in sorted(levels):
        pending = levels[depth]
        for offset in range(0, len(pending), batch_size):
            batch = pending[offset : offset + batch_size]
            payloads = [
                {
                    "parent_id": None if item.parent_path is None else int(created_by_path[item.parent_path].id),
                    "name": item.name,
                    "node_type": item.node_type,
                    "content_text": item.content_text,
                    "version_no": 1,
                }
                for item in batch
            ]
            rows = _create_bootstrap_batch(db, tenant_key=tenant_key, workspace_id=workspace_id, payloads=payloads)
            if len(rows) != len(batch):
                raise ValueError(f"bulk bootstrap created {len(rows)} nodes, expected {len(batch)}")
            for item, row in zip(batch, rows):
                created_by_path[item.path] = row
            if after_batch is not None:
                after_batch()
    return len(created_by_path)


def _create_bootstrap_batch(
    db: Session,
    *,
    tenant_key: str,
    workspace_id: int,
    payloads: list[dict[str, Any]],
) -> list[Any]:
    node_repository = _repositories().node
    bulk_create = getattr(node_repository, "bulk_create_nodes", None)
    if bulk_create is not None:
        return list(bulk_create(db, tenant_key=tenant_key, workspace_id=workspace_id, payloads=payloads))
    # Host-supplied repositories written before bulk_create_nodes existed.
    return [
        node_repository.create_node(db, tenant_key=tenant_key, workspace_id=workspace_id, **payload)
        for payload in payloads
    ]


def bootstrap_workspace_snapshot(
    db: Session,
    workspace: Any,
    workspace_seed: WorkspaceSeed,
    *,
    include_tree: bool = True,
    tenant_id: str | None = None,
    chunk_size: int = 1000,
) -> dict[str, Any]:
    """Materialize a brand-new workspace with batched inserts.

    Same result as ``ensure_virtual_workspace``, which creates nodes one at a time. A
    workspace that already has nodes is handed to ``ensure_virtual_workspace`` unchanged.
    """
    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    persistence_binding = _assert_workspace_persistence_binding(db, workspace)
    _ensure_checkpoint_worker_for_db(db)
    register_runtime_seed(int(workspace.id), tenant_key, workspace_seed, scope_key=scope_key)
    set_active_workspace_tenant(tenant_key)
    set_active_workspace_scope(scope_key)
    try:
        def has_nodes(session) -> bool:
            if peek_workspace(workspace.id, tenant_key=tenant_key, scope_key=scope_key) is not None:
                return True
            return _repositories().node.get_root(session, int(workspace.id), tenant_key) is not None

        # The caller's session may autoflush pending host edits on a query.
        # Inspect repository rows only on the setup connection.
        if peek_workspace(workspace.id, tenant_key=tenant_key, scope_key=scope_key) is None:
            with _workspace_bootstrap_lock(int(workspace.id), tenant_key, scope_key), _setup_session(db) as own:
                if synchronous_writes() or durable_background():
                    lock_committed_session(own, int(workspace.id), tenant_key, rebuilding=True)
                _require_committed_workspace(own, db, workspace, tenant_key)
                if not has_nodes(own):  # nobody built it while this caller waited for the lock
                    _bulk_insert_bootstrap_nodes(
                        own,
                        workspace_id=int(workspace.id),
                        tenant_key=tenant_key,
                        plan=plan_workspace_snapshot(workspace_seed),
                        chunk_size=chunk_size,
                        after_batch=lambda: _keep_bootstrap_lock(int(workspace.id), tenant_key, scope_key),
                    )
                    return _finalize_workspace_bootstrap(
                        own,
                        db,
                        workspace,
                        workspace_seed,
                        tenant_key=tenant_key,
                        scope_key=scope_key,
                        persistence_binding=persistence_binding,
                        include_tree=include_tree,
                    )
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)
    return ensure_virtual_workspace(
        db,
        workspace,
        workspace_seed,
        include_tree=include_tree,
        tenant_id=tenant_key,
    )


def refresh_virtual_workspace(
    db: Session,
    workspace: Any,
    workspace_seed: WorkspaceSeed,
    *,
    include_tree: bool = True,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Replace live state with a committed snapshot, keeping the old copy if rebuilding fails."""
    from iruka_vfs.errors import IncompleteWorkspaceSnapshot
    from iruka_vfs.mirror.checkpoint import _clear_checkpoint_failure_state
    from iruka_vfs.mirror.mutation import _drop_stale_copy

    tenant_key = assert_workspace_tenant(workspace, tenant_id)
    scope_key = workspace_scope_for_db(db)
    workspace_id = int(workspace.id)
    persistence_binding = _assert_workspace_persistence_binding(db, workspace)
    _ensure_checkpoint_worker_for_db(db)
    set_active_workspace_tenant(tenant_key)
    set_active_workspace_scope(scope_key)
    try:
        with _workspace_bootstrap_lock(workspace_id, tenant_key, scope_key):
            store, ref, _ = _bootstrap_ref_key(workspace_id, tenant_key, scope_key)
            _drop_stale_copy(store, ref)
            if synchronous_writes():
                state = store.peek_workspace(workspace_id, tenant_key=tenant_key, scope_key=scope_key)
                if state is not None:
                    require_clean(state.dirty)
            try:
                current = store.load_workspace_mirror(ref)
            except IncompleteWorkspaceSnapshot:
                if not (synchronous_writes() or durable_background()):
                    raise
                current = None
            # A request may have cached old rows or made changes it will roll
            # back. Only the setup session supplies the replacement, including
            # a new shell session when the previous one no longer exists.
            with _setup_session(db) as own:
                if synchronous_writes() or durable_background():
                    lock_committed_session(own, workspace_id, tenant_key, rebuilding=True)
                elif current is not None and current.pending_checkpoint_id:
                    # Losing the Redis lease does not stop a SQL COMMIT. Wait
                    # for its outcome before reading *any* replacement rows,
                    # or refresh could publish a clean pre-commit snapshot.
                    lock_session = getattr(_repositories().session, "lock_checkpoint_session", None)
                    if lock_session is None:
                        raise RuntimeError("cannot refresh a pending checkpoint without its session repository")
                    lock_session(own, workspace_id, tenant_key)
                    _keep_bootstrap_lock(workspace_id, tenant_key, scope_key)
                _require_committed_workspace(own, db, workspace, tenant_key)
                session = get_or_create_repository_session(own, workspace_id, tenant_key)
                mirror = build_workspace_mirror(own, workspace, session=session)
                mirror.scope_key = scope_key
                if persistence_binding:
                    mirror.workspace_metadata[VIRTUAL_PERSISTENCE_BINDING_KEY] = persistence_binding
                replace = current is None or _refresh_signature(current) != _refresh_signature(mirror)
                if synchronous_writes() and (replace or needs_upgrade(session)):
                    stamp_rebuilt_tree(own, session, mirror)
                    replace = True
                elif durable_background():
                    replace = replace or current.history_in_sql or current.file_history != mirror.file_history
                    if replace and not mirror.background_id:
                        stamp_rebuilt_tree(own, session, mirror)
                _keep_bootstrap_lock(workspace_id, tenant_key, scope_key)
                _commit_setup(own, db)

            if replace:
                # A replacement also replaces Redis history, which is kept
                # separately from the file tree. Never delete the live copy
                # first: a failed rebuild or lost lease must leave it readable.
                mirror.history_dirty = True
                _keep_bootstrap_lock(workspace_id, tenant_key, scope_key)
                set_workspace_mirror(mirror)
                store.clear_error_payload(ref)
                if not mirror.background_id:
                    store.clear_checkpoint_schedule(ref)
                _clear_checkpoint_failure_state(ref)
            register_runtime_seed(workspace_id, tenant_key, workspace_seed, scope_key=scope_key)
            snapshot = {"workspace_id": workspace_id, "session_id": int(mirror.session_id)}
            set_cached_workspace_state(scope_key, workspace_id, snapshot, tenant_key=tenant_key)
            if include_tree:
                snapshot["tree"] = render_virtual_tree(db, workspace_id)
            return snapshot
    finally:
        set_active_workspace_tenant(None)
        set_active_workspace_scope(None)


def _refresh_signature(mirror) -> dict[str, Any]:
    payload = json.loads(serialize_workspace_mirror(mirror))
    payload.pop("tenant_key", None)
    payload.pop("scope_key", None)
    payload.pop("workspace_id", None)
    payload.pop("revision", None)
    payload.pop("checkpoint_revision", None)
    payload.pop("next_temp_id", None)
    payload.pop("content_bytes", None)
    payload.pop("requires_node_delta", None)
    return payload

def normalize_workspace_path(raw_path: str, *, require_file: bool = False) -> str:
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        raise ValueError("workspace path is required")
    if not cleaned.startswith("/"):
        cleaned = f"{VFS_ROOT.rstrip('/')}/{cleaned.lstrip('/')}"
    parts: list[str] = []
    for part in cleaned.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            raise ValueError(f"workspace path cannot contain '..': {raw_path}")
        parts.append(part)
    normalized = "/" + "/".join(parts)
    if not path_is_under(normalized, VFS_ROOT):
        raise ValueError(f"workspace path must stay under {VFS_ROOT}: {raw_path}")
    if require_file and normalized == VFS_ROOT:
        raise ValueError(f"workspace file path must not be the workspace root: {raw_path}")
    return normalized


def ensure_virtual_dir_path(db: Session, workspace_id: int, dir_path: str):
    normalized = normalize_workspace_path(dir_path)
    root = get_or_create_root(db, workspace_id)
    if normalized == "/":
        return root

    current = root
    for part in [item for item in normalized.split("/") if item]:
        child = resolve_path(db, workspace_id, int(current.id), part)
        if child:
            if child.node_type != "dir":
                raise ValueError(f"workspace path exists as file: {normalized}")
            current = child
            continue
        current = get_or_create_child_dir(db, workspace_id, int(current.id), part)
    return current


def seed_workspace_file(
    db: Session,
    workspace_id: int,
    path: str,
    content: str,
    *,
    op: str,
    overwrite_existing: bool = True,
    conflict_if_exists: bool = False,
) -> dict[str, Any]:
    from iruka_vfs.write_conflicts import build_overwrite_conflict

    normalized = normalize_workspace_path(path, require_file=True)
    parent_path, _, name = normalized.rpartition("/")
    parent = ensure_virtual_dir_path(db, workspace_id, parent_path or "/")
    node = resolve_path(db, workspace_id, int(parent.id), name)
    created = False
    if node:
        if node.node_type != "file":
            raise ValueError(f"workspace path exists as directory: {normalized}")
    else:
        node = get_or_create_child_file(db, workspace_id, int(parent.id), name, content)
        created = True

    version_no = get_node_version(db, node)
    if not overwrite_existing and not created:
        if conflict_if_exists:
            conflict = build_overwrite_conflict(normalized, source="host_write")
            conflict["version"] = int(version_no)
            conflict["created"] = False
            return conflict
        return {
            "path": normalized,
            "version": int(version_no),
            "created": False,
        }
    if overwrite_existing and not created and get_node_content(db, node) != content:
        version_no = write_file(db, node, content, op=op)
    return {
        "ok": True,
        "path": normalized,
        "version": int(version_no),
        "created": created,
    }


def workspace_access_mode_from_metadata(metadata: dict[str, Any] | None) -> str:
    raw_mode = str(dict(metadata or {}).get("virtual_access_mode") or VFS_ACCESS_MODE_HOST).strip().lower()
    if raw_mode not in {"host", "agent"}:
        return VFS_ACCESS_MODE_HOST
    return raw_mode
