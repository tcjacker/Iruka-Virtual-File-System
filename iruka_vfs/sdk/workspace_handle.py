from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from iruka_vfs.constants import VFS_ROOT
from iruka_vfs.runtime_seed import WorkspaceSeed

logger = logging.getLogger(__name__)


def _append_save_note(exc: Exception, *, workspace_id: int, tenant_id: str, save_exc: Exception) -> None:
    exc.add_note(
        "saving the workspace afterwards failed too: "
        f"workspace_id={workspace_id} tenant_id={tenant_id} "
        f"save_error={type(save_exc).__name__}: {save_exc}"
    )


def _log_save_failure(
    *,
    workspace_id: int,
    tenant_id: str,
    action_name: str,
    action_exc: Exception | None,
    save_exc: Exception,
) -> None:
    logger.error(
        "saving the workspace after %s failed",
        action_name,
        extra={
            "workspace_id": workspace_id,
            "tenant_id": tenant_id,
            "action_name": action_name,
            "action_exception_type": None if action_exc is None else type(action_exc).__name__,
            "save_exception_type": type(save_exc).__name__,
            "action_succeeded": action_exc is None,
        },
    )


@dataclass
class AgentShell:
    """Command runner handed out by ``VirtualWorkspace.agent_session``.

    Commands run without a save in between; the workspace is saved once when the
    session ends. ``agent`` names the caller: each name has its own working directory.
    """

    workspace: "VirtualWorkspace"
    db: Session
    guidance: str = "full"
    agent: str | None = None
    closed: bool = field(default=False, init=False)

    def run(self, raw_cmd: str, *, db: Session | None = None, guidance: str | None = None) -> dict[str, Any]:
        """Run one command line.

        Pass ``db`` to use a different session for this command, and ``guidance`` to
        override the session's guidance mode for it.
        """
        from iruka_vfs.integrations.agent.shell import run_virtual_bash

        if self.closed:
            raise RuntimeError("agent session is closed")
        active_db = db if db is not None else self.db
        self.workspace._assert_bound_db(active_db)
        return run_virtual_bash(
            active_db,
            self.workspace.workspace,
            raw_cmd,
            workspace_seed=self.workspace.workspace_seed,
            tenant_id=self.workspace.tenant_id,
            guidance=guidance if guidance is not None else self.guidance,
            agent=self.agent,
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
        from iruka_vfs.service_ops.bootstrap import ensure_virtual_workspace
        self._assert_bound_db(db)

        return ensure_virtual_workspace(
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
        from iruka_vfs.service_ops.bootstrap import bootstrap_workspace_snapshot
        self._assert_bound_db(db)

        return bootstrap_workspace_snapshot(
            db,
            self.workspace,
            self.workspace_seed,
            include_tree=include_tree,
            tenant_id=self.tenant_id,
            chunk_size=chunk_size,
        )

    # ------------------------------------------------------------------
    # Converged host-facing API. Commands and host writes may be called at any
    # time, from several threads: each runs under the workspace lock.
    # ------------------------------------------------------------------

    def run(self, db: Session, raw_cmd: str, *, guidance: str = "full", agent: str | None = None) -> dict[str, Any]:
        """Run one virtual shell command line and save the workspace.

        ``guidance="compact"`` leaves the workspace outline and path hints out of the result.
        ``agent`` names the caller when several agents share the workspace: each name keeps
        its own working directory and task guidance.
        """
        from iruka_vfs.integrations.agent.shell import run_virtual_bash

        with self._saved_scope(db, action_name="run"):
            return run_virtual_bash(
                db,
                self.workspace,
                raw_cmd,
                workspace_seed=self.workspace_seed,
                tenant_id=self.tenant_id,
                guidance=guidance,
                agent=agent,
            )

    def write(self, db: Session, path: str, content: str, *, overwrite: bool = True) -> dict[str, Any]:
        """Create ``path`` or replace its whole content.

        With ``overwrite=False`` an existing file is left alone and ``FileExistsError`` is raised.
        """
        from iruka_vfs.service_ops.file_api import tool_write_workspace_file

        self._assert_bound_db(db)
        return tool_write_workspace_file(
            db,
            self.workspace,
            path,
            content,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
            overwrite=overwrite,
        )

    def append(self, db: Session, path: str, content: str) -> dict[str, Any]:
        """Append ``content`` to ``path``, creating the file if needed.

        The host can keep feeding a file (a live transcript, an event log) while agents
        work. The append is atomic with respect to commands running on the workspace.
        """
        from iruka_vfs.service_ops.file_api import append_workspace_file

        self._assert_bound_db(db)
        return append_workspace_file(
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
        from iruka_vfs.service_ops.lifecycle import close_workspace

        if self.closed:
            return {"operation": "close", "workspace_id": self.workspace_id, "released": False, "purged": None}
        self._assert_bound_db(db)
        payload = close_workspace(db, self.workspace, tenant_id=self.tenant_id)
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

        self._assert_bound_db(db)
        return tool_edit_workspace_file(
            db,
            self.workspace,
            path,
            old_text,
            new_text,
            replace_all=replace_all,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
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

        self._assert_bound_db(db)
        return restore_workspace_file(
            db,
            self.workspace,
            path,
            version,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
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
    def agent_session(self, db: Session, *, guidance: str = "full", agent: str | None = None) -> Iterator[AgentShell]:
        """A batch of commands, saved once at the end.

        ::

            with workspace.agent_session(db, agent="reviewer") as shell:
                shell.run("cd /workspace/files")
                shell.run("edit a.md --find x --replace y")

        The workspace is saved when the block ends, also when it raises. Other agents and
        the host may use the workspace meanwhile. ``agent`` gives this session its own
        working directory and task guidance; sessions that share a name (or pass none)
        share them. ``guidance`` sets the default for every command in the session;
        ``"compact"`` leaves the workspace outline and path hints out of each result.
        """
        with self._saved_scope(db, action_name="agent_session"):
            shell = AgentShell(workspace=self, db=db, guidance=guidance, agent=agent)
            try:
                yield shell
            finally:
                shell.closed = True

    @contextmanager
    def _saved_scope(self, db: Session, *, action_name: str) -> Iterator[None]:
        """Run the body, then save the workspace, also when the body raised.

        A failed body wins over a failed save (the save failure is attached as a note); a
        successful body whose save raises gets the save error. A save that could not be
        completed yet (``flush`` returned False) is left to the background checkpoint.
        """
        self._assert_bound_db(db)
        action_exc: Exception | None = None
        try:
            yield
        except Exception as exc:
            action_exc = exc
        try:
            self.flush(db)
        except Exception as save_exc:
            _log_save_failure(
                workspace_id=self.workspace_id,
                tenant_id=self.tenant_id,
                action_name=action_name,
                action_exc=action_exc,
                save_exc=save_exc,
            )
            if action_exc is None:
                save_exc.add_note(f"action {action_name!r} succeeded but saving workspace {self.workspace_id} failed")
                raise
            _append_save_note(action_exc, workspace_id=self.workspace_id, tenant_id=self.tenant_id, save_exc=save_exc)
        if action_exc is not None:
            raise action_exc

    # ------------------------------------------------------------------
    # Explicit tier: bash runs a command without saving, for an agent turn that
    # spans several requests or DB sessions, where no single `with
    # agent_session(...)` block can stay open. The caller calls flush() at the end.
    # ------------------------------------------------------------------

    def bash(self, db: Session, raw_cmd: str, *, guidance: str = "full", agent: str | None = None) -> dict[str, Any]:
        from iruka_vfs.integrations.agent.shell import run_virtual_bash
        self._assert_bound_db(db)

        return run_virtual_bash(
            db,
            self.workspace,
            raw_cmd,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
            guidance=guidance,
            agent=agent,
        )

    def refresh(self, db: Session, *, include_tree: bool = True) -> dict[str, Any]:
        from iruka_vfs.service_ops.bootstrap import refresh_virtual_workspace
        self._assert_bound_db(db)

        return refresh_virtual_workspace(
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
        from iruka_vfs.service_ops.file_api import flush_workspace

        if self.closed:
            return True
        scope_key = None
        if db is not None:
            from iruka_vfs.service_ops.bootstrap import _ensure_checkpoint_worker_for_db
            from iruka_vfs.workspace_mirror import workspace_scope_for_db

            self._assert_bound_db(db)
            _ensure_checkpoint_worker_for_db(db)
            scope_key = workspace_scope_for_db(db)
        return flush_workspace(self.workspace_id, tenant_id=self.tenant_id, scope_key=scope_key)

    def enter_agent_mode(self, db: Session, *, flush: bool = True) -> str:
        """Deprecated: there are no access modes. Saves if ``flush``; ``bash`` needs no call first."""
        return self._deprecated_mode_switch(db, "agent", flush)

    def enter_host_mode(self, db: Session, *, flush: bool = True) -> str:
        """Deprecated: there are no access modes. Saves if ``flush``; call ``flush()`` instead."""
        return self._deprecated_mode_switch(db, "host", flush)

    def _deprecated_mode_switch(self, db: Session, mode: str, flush: bool) -> str:
        from iruka_vfs.integrations.agent.access_mode import set_workspace_access_mode

        self._assert_bound_db(db)
        return set_workspace_access_mode(
            db,
            self.workspace,
            workspace_seed=self.workspace_seed,
            mode=mode,
            tenant_id=self.tenant_id,
            flush=flush,
            _stacklevel=5,
        )

    def read_file(self, db: Session, path: str) -> str:
        from iruka_vfs.service_ops.file_api import read_workspace_file
        self._assert_bound_db(db)

        return read_workspace_file(
            db,
            self.workspace,
            path,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
        )

    def read_directory(self, db: Session, path: str, *, recursive: bool = True) -> dict[str, str]:
        from iruka_vfs.service_ops.file_api import read_workspace_directory
        self._assert_bound_db(db)

        return read_workspace_directory(
            db,
            self.workspace,
            path,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
            recursive=recursive,
        )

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
