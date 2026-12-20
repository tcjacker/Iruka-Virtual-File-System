from __future__ import annotations

import logging
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from iruka_vfs.constants import VFS_ACCESS_MODE_AGENT, VFS_ACCESS_MODE_HOST, VFS_ROOT
from iruka_vfs.runtime_seed import WorkspaceSeed

logger = logging.getLogger(__name__)


def _warn_deprecated(name: str, replacement: str) -> None:
    warnings.warn(
        f"{name} is deprecated and will be removed in 0.3; use {replacement} instead",
        DeprecationWarning,
        stacklevel=3,
    )


def _append_recovery_note(
    exc: Exception,
    *,
    workspace_id: int,
    tenant_id: str,
    original_mode: str | None,
    recovery_exc: Exception,
) -> None:
    exc.add_note(
        "workspace mode recovery failed: "
        f"workspace_id={workspace_id} tenant_id={tenant_id} "
        f"original_mode={original_mode!r} recovery_target_mode={VFS_ACCESS_MODE_HOST!r} "
        f"recovery_error={type(recovery_exc).__name__}: {recovery_exc}"
    )


def _log_recovery_failure(
    *,
    workspace_id: int,
    tenant_id: str,
    original_mode: str | None,
    target_mode: str,
    action_name: str,
    action_exc: Exception | None,
    recovery_exc: Exception,
) -> None:
    logger.error(
        "workspace mode recovery failed",
        extra={
            "workspace_id": workspace_id,
            "tenant_id": tenant_id,
            "original_mode": original_mode,
            "target_mode": target_mode,
            "attempted_recovery_mode": VFS_ACCESS_MODE_HOST,
            "action_name": action_name,
            "action_exception_type": None if action_exc is None else type(action_exc).__name__,
            "recovery_exception_type": type(recovery_exc).__name__,
            "action_succeeded": action_exc is None,
        },
    )


@dataclass
class AgentShell:
    """Command runner handed out by ``VirtualWorkspace.agent_session``.

    The workspace stays in agent mode for the life of the session, so commands run
    without a mode switch or flush in between.
    """

    workspace: "VirtualWorkspace"
    db: Session
    guidance: str = "full"
    closed: bool = field(default=False, init=False)

    def run(self, raw_cmd: str, *, db: Session | None = None, guidance: str | None = None) -> dict[str, Any]:
        """Run one command line.

        Pass ``db`` to use a different session for this command, and ``guidance`` to
        override the session's guidance mode for it.
        """
        from iruka_vfs import service

        if self.closed:
            raise RuntimeError("agent session is closed")
        active_db = db if db is not None else self.db
        self.workspace._assert_bound_db(active_db)
        return service.run_virtual_bash(
            active_db,
            self.workspace.workspace,
            raw_cmd,
            workspace_seed=self.workspace.workspace_seed,
            tenant_id=self.workspace.tenant_id,
            guidance=guidance if guidance is not None else self.guidance,
        )


@dataclass(frozen=True)
class VirtualWorkspace:
    workspace: Any
    workspace_seed: WorkspaceSeed
    tenant_id: str
    persistence_binding: str | None = None
    closed: bool = False

    @property
    def workspace_id(self) -> int:
        return int(self.workspace.id)

    def ensure(
        self,
        db: Session,
        *,
        include_tree: bool = True,
    ) -> dict[str, Any]:
        from iruka_vfs import service
        self._assert_bound_db(db)

        return service.ensure_virtual_workspace(
            db,
            self.workspace,
            self.workspace_seed,
            include_tree=include_tree,
            tenant_id=self.tenant_id,
        )

    def bootstrap_snapshot(
        self,
        db: Session,
        *,
        include_tree: bool = True,
        chunk_size: int = 1000,
    ) -> dict[str, Any]:
        """Like ``ensure``, but a brand-new workspace is seeded with batched inserts.

        Use it for seeds with many files. ``chunk_size`` caps the rows per insert batch.
        """
        from iruka_vfs import service
        self._assert_bound_db(db)

        return service.bootstrap_workspace_snapshot(
            db,
            self.workspace,
            self.workspace_seed,
            include_tree=include_tree,
            tenant_id=self.tenant_id,
            chunk_size=chunk_size,
        )

    # ------------------------------------------------------------------
    # Converged host-facing API. These methods own the access-mode
    # transitions; callers never switch modes themselves.
    # ------------------------------------------------------------------

    def run(self, db: Session, raw_cmd: str, *, guidance: str = "full") -> dict[str, Any]:
        """Run one virtual shell command line and leave the workspace in host mode.

        ``guidance="compact"`` leaves the workspace outline and path hints out of the result.
        """
        from iruka_vfs import service

        return self._run_with_mode(
            db,
            action_name="run",
            target_mode=VFS_ACCESS_MODE_AGENT,
            action=lambda: service.run_virtual_bash(
                db,
                self.workspace,
                raw_cmd,
                workspace_seed=self.workspace_seed,
                tenant_id=self.tenant_id,
                guidance=guidance,
            ),
        )

    def write(self, db: Session, path: str, content: str, *, overwrite: bool = True) -> dict[str, Any]:
        """Create ``path`` or replace its whole content.

        With ``overwrite=False`` an existing file is left alone and ``FileExistsError`` is raised.
        """
        from iruka_vfs.service_ops.file_api import tool_write_workspace_file

        return self._run_with_mode(
            db,
            action_name="write",
            target_mode=VFS_ACCESS_MODE_HOST,
            action=lambda: tool_write_workspace_file(
                db,
                self.workspace,
                path,
                content,
                workspace_seed=self.workspace_seed,
                tenant_id=self.tenant_id,
                overwrite=overwrite,
            ),
        )

    def append(self, db: Session, path: str, content: str) -> dict[str, Any]:
        """Append ``content`` to ``path``, creating the file if needed.

        Works in both access modes and never switches mode, so the host can keep feeding
        a file (a live transcript, an event log) while an agent session is open. The
        append is atomic with respect to commands running on the workspace.
        """
        from iruka_vfs import service

        self._assert_bound_db(db)
        return service.append_workspace_file(
            db,
            self.workspace,
            path,
            content,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
        )

    def close(self, db: Session) -> dict[str, Any]:
        """End the workspace's life in this process and free what it holds.

        Durable repositories get a final flush (a failed flush raises and nothing is
        released); in-memory repositories drop the workspace's data. The handle is
        unusable afterwards; build a new one with ``create_workspace`` to reopen a
        durable workspace.
        """
        from iruka_vfs import service

        if self.closed:
            return {"operation": "close", "workspace_id": self.workspace_id, "released": False, "purged": None}
        self._assert_bound_db(db)
        payload = service.close_workspace(db, self.workspace, tenant_id=self.tenant_id)
        object.__setattr__(self, "closed", True)
        return payload

    def edit(
        self,
        db: Session,
        path: str,
        old_text: str,
        new_text: str,
        *,
        replace_all: bool = False,
    ) -> dict[str, Any]:
        """Replace ``old_text`` with ``new_text``; the match must be unique unless ``replace_all``."""
        from iruka_vfs.service_ops.file_api import tool_edit_workspace_file

        return self._run_with_mode(
            db,
            action_name="edit",
            target_mode=VFS_ACCESS_MODE_HOST,
            action=lambda: tool_edit_workspace_file(
                db,
                self.workspace,
                path,
                old_text,
                new_text,
                replace_all=replace_all,
                workspace_seed=self.workspace_seed,
                tenant_id=self.tenant_id,
            ),
        )

    def history(self, db: Session, path: str, *, include_content: bool = False) -> list[dict[str, Any]]:
        """Versions of a file, newest first: ``{version, current, chars, replaced_at}``.

        The first entry is the current content; the rest are what the last few writes
        replaced. History lives with the live workspace only, see ``VFS_FILE_HISTORY_*``.
        """
        from iruka_vfs.service_ops.file_api import get_workspace_file_history

        self._assert_bound_db(db)
        return get_workspace_file_history(
            db,
            self.workspace,
            path,
            include_content=include_content,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
        )

    def restore(self, db: Session, path: str, version: int) -> dict[str, Any]:
        """Write an earlier version back as the newest one. The restore can itself be undone."""
        from iruka_vfs.service_ops.file_api import restore_workspace_file

        return self._run_with_mode(
            db,
            action_name="restore",
            target_mode=VFS_ACCESS_MODE_HOST,
            action=lambda: restore_workspace_file(
                db,
                self.workspace,
                path,
                version,
                workspace_seed=self.workspace_seed,
                tenant_id=self.tenant_id,
            ),
        )

    def on_change(self, callback) -> Any:
        """Call ``callback(event)`` for each change to this workspace made in this process.

        Returns a function that stops the notifications. See ``iruka_vfs.add_change_listener``.
        """
        from iruka_vfs.change_events import add_change_listener

        return add_change_listener(callback, workspace_id=self.workspace_id, tenant_id=self.tenant_id)

    def file_tree(self, db: Session, path: str = VFS_ROOT) -> dict[str, Any]:
        """Return the nested ``{path, name, type, children}`` tree under ``path``."""
        from iruka_vfs.service_ops.file_api import get_workspace_file_tree

        self._assert_bound_db(db)
        return get_workspace_file_tree(
            db,
            self.workspace,
            path,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
        )

    @contextmanager
    def agent_session(self, db: Session, *, guidance: str = "full") -> Iterator[AgentShell]:
        """Hold the workspace in agent mode for a batch of commands.

        ::

            with workspace.agent_session(db) as shell:
                shell.run("cat /workspace/files/a.md")
                shell.run("edit /workspace/files/a.md --find x --replace y")

        The mode is switched once on entry and restored to host once on exit, also when
        the block raises. Do not call ``run``, ``write`` or ``edit`` on the workspace
        inside the block: they put it back in host mode and the next ``shell.run`` fails.
        ``guidance`` sets the default for every command in the session; ``"compact"``
        leaves the workspace outline and path hints out of each result.
        """
        with self._mode_scope(db, action_name="agent_session", target_mode=VFS_ACCESS_MODE_AGENT):
            shell = AgentShell(workspace=self, db=db, guidance=guidance)
            try:
                yield shell
            finally:
                shell.closed = True

    def _run_with_mode(
        self,
        db: Session,
        *,
        action_name: str,
        target_mode: str,
        action: Callable[[], Any],
    ) -> Any:
        with self._mode_scope(db, action_name=action_name, target_mode=target_mode):
            return action()

    @contextmanager
    def _mode_scope(self, db: Session, *, action_name: str, target_mode: str) -> Iterator[None]:
        """Run the body in ``target_mode`` and always restore host mode afterwards.

        A failed body wins over a failed restore (the restore failure is attached as a
        note); a successful body whose restore fails raises the restore error, because
        "workspace is back in host mode" is part of the contract.
        """
        from iruka_vfs import service

        self._assert_bound_db(db)
        original_mode = service.get_workspace_access_mode(
            db,
            self.workspace,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
        )
        action_exc: Exception | None = None
        try:
            if original_mode != target_mode:
                self._set_mode(db, target_mode, flush=True)
            yield
        except Exception as exc:
            action_exc = exc
        try:
            self._set_mode(db, VFS_ACCESS_MODE_HOST, flush=target_mode != VFS_ACCESS_MODE_HOST)
        except Exception as recovery_exc:
            _log_recovery_failure(
                workspace_id=self.workspace_id,
                tenant_id=self.tenant_id,
                original_mode=original_mode,
                target_mode=target_mode,
                action_name=action_name,
                action_exc=action_exc,
                recovery_exc=recovery_exc,
            )
            if action_exc is None:
                recovery_exc.add_note(
                    f"action {action_name!r} succeeded but post-condition failed: "
                    f"workspace {self.workspace_id} original_mode={original_mode!r} was not restored to host mode"
                )
                raise
            _append_recovery_note(
                action_exc,
                workspace_id=self.workspace_id,
                tenant_id=self.tenant_id,
                original_mode=original_mode,
                recovery_exc=recovery_exc,
            )
        if action_exc is not None:
            raise action_exc

    def _set_mode(self, db: Session, mode: str, *, flush: bool) -> str:
        from iruka_vfs import service

        return service.set_workspace_access_mode(
            db,
            self.workspace,
            workspace_seed=self.workspace_seed,
            mode=mode,
            tenant_id=self.tenant_id,
            flush=flush,
        )

    # ------------------------------------------------------------------
    # Explicit access-mode tier: enter_agent_mode / bash / enter_host_mode are
    # for an agent turn that spans several requests or DB sessions, where no
    # single `with agent_session(...)` block can stay open. The caller is then
    # responsible for switching back to host mode.
    # ------------------------------------------------------------------

    def bash(self, db: Session, raw_cmd: str, *, guidance: str = "full") -> dict[str, Any]:
        from iruka_vfs import service
        self._assert_bound_db(db)

        return service.run_virtual_bash(
            db,
            self.workspace,
            raw_cmd,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
            guidance=guidance,
        )

    def refresh(self, db: Session, *, include_tree: bool = True) -> dict[str, Any]:
        from iruka_vfs import service
        self._assert_bound_db(db)

        return service.refresh_virtual_workspace(
            db,
            self.workspace,
            self.workspace_seed,
            include_tree=include_tree,
            tenant_id=self.tenant_id,
        )

    def flush(self, db: Session | None = None) -> bool:
        """Write unsaved changes to the repository. False means they are still unsaved.

        ``db`` is only used to learn which database the workspace lives in, for a process
        that has not called ``ensure`` yet (a worker that only saves what others wrote).
        Nothing is written through it.
        """
        from iruka_vfs import service

        if self.closed:
            return True
        scope_key = None
        if db is not None:
            from iruka_vfs.service_ops.bootstrap import _ensure_checkpoint_worker_for_db
            from iruka_vfs.workspace_mirror import workspace_scope_for_db

            self._assert_bound_db(db)
            _ensure_checkpoint_worker_for_db(db)
            scope_key = workspace_scope_for_db(db)
        return service.flush_workspace(self.workspace_id, tenant_id=self.tenant_id, scope_key=scope_key)

    def enter_agent_mode(self, db: Session, *, flush: bool = True) -> str:
        from iruka_vfs import service
        self._assert_bound_db(db)

        return service.set_workspace_access_mode(
            db,
            self.workspace,
            workspace_seed=self.workspace_seed,
            mode="agent",
            tenant_id=self.tenant_id,
            flush=flush,
        )

    def enter_host_mode(self, db: Session, *, flush: bool = True) -> str:
        from iruka_vfs import service
        self._assert_bound_db(db)

        return service.set_workspace_access_mode(
            db,
            self.workspace,
            workspace_seed=self.workspace_seed,
            mode="host",
            tenant_id=self.tenant_id,
            flush=flush,
        )

    def access_mode(self, db: Session) -> str:
        _warn_deprecated("VirtualWorkspace.access_mode()", "the high-level VirtualWorkspace methods")
        from iruka_vfs import service
        self._assert_bound_db(db)

        return service.get_workspace_access_mode(
            db,
            self.workspace,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
        )

    def write_file(self, db: Session, path: str, content: str, *, overwrite: bool = False) -> dict[str, Any]:
        _warn_deprecated("VirtualWorkspace.write_file()", "VirtualWorkspace.write()")
        from iruka_vfs import service
        self._assert_bound_db(db)

        return service.write_workspace_file(
            db,
            self.workspace,
            path,
            content,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
            overwrite=overwrite,
        )

    def read_file(self, db: Session, path: str) -> str:
        from iruka_vfs import service
        self._assert_bound_db(db)

        return service.read_workspace_file(
            db,
            self.workspace,
            path,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
        )

    def read_directory(self, db: Session, path: str, *, recursive: bool = True) -> dict[str, str]:
        from iruka_vfs import service
        self._assert_bound_db(db)

        return service.read_workspace_directory(
            db,
            self.workspace,
            path,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
            recursive=recursive,
        )

    def tree(self, db: Session) -> str:
        _warn_deprecated("VirtualWorkspace.tree()", "VirtualWorkspace.ensure(include_tree=True) or VirtualWorkspace.file_tree()")
        self._assert_bound_db(db)
        snapshot = self.ensure(db, include_tree=True)
        return str(snapshot.get("tree") or "")

    @property
    def runtime_seed(self) -> WorkspaceSeed:
        return self.workspace_seed

    def _assert_bound_db(self, db: Session) -> str:
        from iruka_vfs.service_ops.bootstrap import persistence_binding_for_db

        if self.closed:
            raise RuntimeError(f"workspace handle for workspace {self.workspace_id} is closed")
        current_binding = persistence_binding_for_db(db)
        if self.persistence_binding and self.persistence_binding != current_binding:
            raise ValueError(
                f"workspace handle is bound to persistence target '{self.persistence_binding}', got '{current_binding}'"
            )
        if not self.persistence_binding:
            object.__setattr__(self, "persistence_binding", current_binding)
        return current_binding
