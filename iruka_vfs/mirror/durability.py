"""Write through a private Redis snapshot to SQL, then publish it once.

A foreground commit writes the final file rows or a recoverable background
delta, plus its events and command logs. The receipt and pending generation
identify the SQL state, including after a crash between COMMIT and EXEC.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Callable, TypeVar

from sqlalchemy.orm import Session
from sqlalchemy.pool import SingletonThreadPool, StaticPool

from iruka_vfs.change_events import dispatch_pending_changes
from iruka_vfs.dependencies import get_vfs_dependencies
from iruka_vfs.dependency_resolution import resolve_vfs_repositories
from iruka_vfs.errors import IncompleteWorkspaceSnapshot, WorkspaceDurabilityError, WorkspaceRowsMissing
from iruka_vfs.models import WorkspaceMirror
from iruka_vfs.sqlalchemy_repo.session import checkpoint_payload

T = TypeVar("T")
_staging: ContextVar[WorkspaceMirror | None] = ContextVar("vfs_durable_snapshot", default=None)


def synchronous_writes() -> bool:
    return get_vfs_dependencies().durability == "sync"


def durable_background() -> bool:
    """The built-in persistent profile can stage changes before publishing Redis."""
    from iruka_vfs.dependency_resolution import resolve_repository_backend, resolve_workspace_state_backend
    from iruka_vfs.sqlalchemy_models import VFSFileNode, VFSShellCommand, VFSShellSession, VFSWorkspace
    from iruka_vfs.workspace_state_store import RedisWorkspaceStateStore

    deps = get_vfs_dependencies()
    return (
        deps.durability == "background"
        and deps.repositories is None
        and deps.AgentWorkspace is VFSWorkspace and deps.VirtualFileNode is VFSFileNode
        and deps.VirtualShellSession is VFSShellSession and deps.VirtualShellCommand is VFSShellCommand
        and resolve_repository_backend(deps) in ("pgsql", "sqlalchemy")
        and resolve_workspace_state_backend(deps) == "redis"
        and (deps.workspace_state_store is None or isinstance(deps.workspace_state_store, RedisWorkspaceStateStore))
    )


def staging(mirror: WorkspaceMirror) -> bool:
    return _staging.get() is mirror


def require_clean(dirty: bool) -> None:
    if dirty:
        raise WorkspaceDurabilityError(
            "cannot use a dirty background mirror in synchronous mode. Finish the background "
            "checkpoint with the original configuration before switching writers"
        )


def check_engine(engine) -> None:
    # A second Session on a shared physical connection can commit or roll
    # back the host's transaction, even when our caller has no open writes.
    if engine is None:
        raise WorkspaceDurabilityError("durable writes require a database engine")
    if isinstance(engine.pool, (StaticPool, SingletonThreadPool)):
        raise WorkspaceDurabilityError("durable writes require independent connections")
    if engine.dialect.name == "sqlite" and (
        engine.url.database in (None, "", ":memory:")
        or engine.url.query.get("mode") == "memory"
        or engine.url.database.startswith("file::memory:")
    ):
        raise WorkspaceDurabilityError("use a file-backed SQLite database with independent connections for durable writes")


def _session_repository():
    repo = resolve_vfs_repositories().session
    required = ("checkpoint_id", "lock_checkpoint_session", "save_checkpoint_receipt")
    if not all(callable(getattr(repo, name, None)) for name in required):
        raise WorkspaceDurabilityError("durable writes require a transactional session repository with receipts")
    return repo


def lock_committed_session(own: Session, workspace_id: int, tenant_key: str, *, rebuilding=False):
    """Serialize even a cold rebuild with a writer whose Redis lease was lost."""
    connection = own.connection()
    if (
        connection.get_execution_options().get("isolation_level") == "AUTOCOMMIT"
        or getattr(connection.connection.driver_connection, "autocommit", None) is True
    ):
        raise WorkspaceDurabilityError("durable writes require database transactions, disable AUTOCOMMIT")
    session, _ = _session_repository().lock_checkpoint_session(own, workspace_id, tenant_key)
    from iruka_vfs.mirror.background import generation, require_no_orphan

    pending = session is not None and bool(generation(session))
    if synchronous_writes():
        require_clean(pending)
    if rebuilding and not pending:
        require_no_orphan(own, workspace_id, tenant_key)
    return session


def _matches(mirror, session) -> bool:
    from iruka_vfs.mirror.background import generation

    if session is not None:
        require_clean(bool(generation(session)))
    return (
        session is not None
        and session.id == mirror.session_id
        and mirror.committed_checkpoint_id is not None
        and _session_repository().checkpoint_id(session) == mirror.committed_checkpoint_id
    )


def needs_upgrade(session) -> bool:
    return "history_chars" not in checkpoint_payload(session)


def stamp_rebuilt_tree(own: Session, session, mirror: WorkspaceMirror) -> None:
    """Give bootstrap and explicit refresh a new identity, even without a file edit.

    Refresh can import external SQL changes made without updating the receipt.
    Restoring a Redis backup from before that import must not undo those changes.
    """
    from iruka_vfs.mirror.receipt import CheckpointReceipt
    from iruka_vfs.service_ops.state import get_workspace_state_store
    from iruka_vfs.sqlalchemy_repo.workspace_state import import_live_state, validate_history

    if synchronous_writes() and needs_upgrade(session) and mirror.committed_checkpoint_id is not None:
        # A refresh can be the first access after deploying this version.
        # Only import a clean snapshot of this very SQL commit, under both locks.
        store = get_workspace_state_store()
        ref = store.workspace_ref(mirror=mirror)
        state = store.peek_workspace(ref.workspace_id, tenant_key=ref.tenant_key, scope_key=ref.scope_key)
        if state is not None and _matches(state, session):
            require_clean(state.dirty)
            previous = store.load_upgrade_candidate(ref)
            if previous is not None and _matches(previous, session):
                import_live_state(own, mirror, previous)

    receipt = CheckpointReceipt.for_rebuild(mirror.revision)
    payload = {**receipt.payload(), "history_chars": validate_history(own, mirror)}
    _session_repository().save_checkpoint_receipt(own, session, payload)
    mirror.committed_checkpoint_id = receipt.id


def validate_live_snapshot(db, workspace, state):
    """Check SQL even on a warm handle. A Redis restore can roll back a clean mirror."""
    from iruka_vfs.mirror.indexing import build_workspace_mirror
    from iruka_vfs.mirror.mutation import _drop_stale_copy
    from iruka_vfs.service_ops.bootstrap import _keep_bootstrap_lock, _setup_session, _workspace_bootstrap_lock
    from iruka_vfs.service_ops.state import get_workspace_state_store

    store = get_workspace_state_store()
    ref = state.ref
    require_clean(state.dirty)
    try:
        current = store.load_workspace_mirror(ref)
    except IncompleteWorkspaceSnapshot:
        current = None
    if current is not None:
        with _setup_session(db) as own:
            session = _session_repository().get_active_session(own, ref.workspace_id, ref.tenant_key)
            if _matches(current, session) and not needs_upgrade(session):
                return state

    # Re-read both sides under their respective locks. Another caller may
    # have completed the publication while we were waiting.
    with _workspace_bootstrap_lock(ref.workspace_id, ref.tenant_key, ref.scope_key):
        _drop_stale_copy(store, ref)
        with _setup_session(db) as own:
            session = lock_committed_session(own, ref.workspace_id, ref.tenant_key, rebuilding=True)
            if session is None:
                raise WorkspaceRowsMissing(f"workspace {ref.workspace_id} has no committed shell session")
            latest = store.peek_workspace(ref.workspace_id, tenant_key=ref.tenant_key, scope_key=ref.scope_key)
            legacy = needs_upgrade(session)
            if latest is not None:
                require_clean(latest.dirty)
                if not legacy and _matches(latest, session):
                    try:
                        if store.load_workspace_mirror(ref) is not None:
                            return latest
                    except IncompleteWorkspaceSnapshot:
                        pass
            mirror = build_workspace_mirror(own, workspace, session=session)
            mirror.scope_key = ref.scope_key
            if legacy:
                stamp_rebuilt_tree(own, session, mirror)
                _keep_bootstrap_lock(ref.workspace_id, ref.tenant_key, ref.scope_key)
                own.commit()
        _keep_bootstrap_lock(ref.workspace_id, ref.tenant_key, ref.scope_key)
        store.set_workspace_mirror(mirror)
        return store.peek_workspace(ref.workspace_id, tenant_key=ref.tenant_key, scope_key=ref.scope_key)


class HistoryChanged(WorkspaceDurabilityError):
    """Another commit became visible between reading the tree and its history."""


def committed_versions(db: Session, mirror: WorkspaceMirror, node, *, include_content: bool) -> list[dict]:
    from iruka_vfs.service_ops.bootstrap import _setup_session
    from iruka_vfs.sqlalchemy_repo.workspace_state import read_versions

    with _setup_session(db) as own:
        entries = read_versions(own, mirror, node, include_content=include_content)
        # Check after loading the page. In READ COMMITTED another transaction
        # can finish between two SELECTs on this same connection.
        session = _session_repository().get_active_session(own, mirror.workspace_id, mirror.tenant_key)
        if not _matches(mirror, session):
            raise HistoryChanged("workspace changed during history lookup, retry with a fresh snapshot")
        return entries


def _save_changes(db: Session, mirror: WorkspaceMirror, ref, *, commands_only=False) -> None:
    from iruka_vfs.change_journal import append_changes
    from iruka_vfs.mirror.checkpoint import _snapshot_dirty_batch_locked, _stage_reused_paths, _write_checkpoint_batch
    from iruka_vfs.mirror.mutation import renew_held_lock_before_write
    from iruka_vfs.service_ops.bootstrap import _setup_session
    from iruka_vfs.sqlalchemy_repo.workspace_state import save_agents, save_versions

    committed: bool | None = False
    try:
        with _setup_session(db) as own:
            session = lock_committed_session(own, ref.workspace_id, ref.tenant_key)
            # A second DB writer could have committed since ensure(), for
            # instance if Redis restarted while the previous COMMIT was in flight.
            background = durable_background()
            if background:
                from iruka_vfs.mirror.background import check_base

                check_base(session, mirror)
            elif not _matches(mirror, session):
                raise WorkspaceDurabilityError("the committed workspace changed during the operation, retry it")
            repositories = resolve_vfs_repositories()
            receipt = None
            if not commands_only:
                if background:
                    from iruka_vfs.mirror.background import record_write

                    record_write(own, session, mirror)
                else:
                    _stage_reused_paths(own, repositories.node, mirror)
                    batch = _snapshot_dirty_batch_locked(mirror, include_all=True)
                    receipt = _write_checkpoint_batch(own, repositories, mirror, batch)
                    total = save_versions(own, mirror, receipt.remap, checkpoint_payload(session)["history_chars"])
                    save_agents(own, mirror, receipt.remap)
                    payload = {**receipt.payload(), "history_chars": total}
                    repositories.session.save_checkpoint_receipt(own, session, payload)
            append_changes(own, mirror, session)
            for command in mirror.pending_commands:
                command["command_id"] = repositories.command_log.stage_command_log(own, command)
            own.flush()
            renew_held_lock_before_write(ref)
            committed = None
            own.commit()
            committed = True
        if receipt is not None:
            receipt.confirm_locked(mirror)
            mirror.committed_checkpoint_id = receipt.id
        mirror.changed_node_ids.clear()
        mirror.pending_commands.clear()
        mirror.changed_agents.clear()
        mirror.pending_versions = None
    except WorkspaceDurabilityError:
        raise
    except Exception as exc:
        detail = {
            False: "write rolled back before SQL commit",
            None: "SQL commit outcome unknown, check the file before retrying",
            True: "SQL committed but the mirror could not be updated, reopen the workspace",
        }[committed]
        raise WorkspaceDurabilityError(detail, committed=committed) from exc


def execute_synchronously(db: Session, store, mirror: WorkspaceMirror, ref, execute: Callable) -> T:
    """Collect all nested changes on one private copy, including a shell chain."""
    from iruka_vfs.mirror.checkpoint import mirror_has_dirty_state
    from iruka_vfs.mirror.mutation import renew_held_lock_before_write

    if db is None:
        raise WorkspaceDurabilityError("durable writes require the caller's database binding")
    background = durable_background()
    if background:
        if mirror.pending_checkpoint_id:
            from iruka_vfs.mirror.background import reconcile_before_edit

            reconcile_before_edit(db, mirror, ref)
    else:
        require_clean(mirror_has_dirty_state(mirror))
        mirror.pending_versions = []
    revision = mirror.revision
    token = _staging.set(mirror)
    try:
        result = execute(mirror, ref)
    finally:
        _staging.reset(token)

    # A named cd or verification read may change only agent state. Creating
    # and deleting a temporary file can leave only its two events behind.
    if not (
        (not background and mirror_has_dirty_state(mirror)) or mirror.changed_agents or mirror.pending_events
        or mirror.pending_versions or revision != mirror.revision
    ):
        mirror.pending_versions = None
        if mirror.pending_commands:
            _save_changes(db, mirror, ref, commands_only=True)
        return result
    _save_changes(db, mirror, ref)
    try:
        renew_held_lock_before_write(ref)
        store.set_workspace_mirror(mirror)
    except Exception as exc:
        raise WorkspaceDurabilityError(
            "SQL committed but Redis publication failed, read the workspace before retrying", committed=True
        ) from exc
    dispatch_pending_changes(mirror)
    return result
