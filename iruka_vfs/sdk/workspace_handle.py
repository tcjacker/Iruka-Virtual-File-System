from __future__ import annotations

import logging
import warnings
from collections.abc import Callable
from dataclasses import dataclass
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


@dataclass(frozen=True)
class VirtualWorkspace:
    workspace: Any
    workspace_seed: WorkspaceSeed
    tenant_id: str
    persistence_binding: str | None = None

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

    def run(self, db: Session, raw_cmd: str) -> dict[str, Any]:
        """Run one virtual shell command line and leave the workspace in host mode."""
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
            ),
        )

    def write(self, db: Session, path: str, content: str) -> dict[str, Any]:
        """Create ``path`` or replace its whole content."""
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
            ),
        )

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

    def _run_with_mode(
        self,
        db: Session,
        *,
        action_name: str,
        target_mode: str,
        action: Callable[[], Any],
    ) -> Any:
        """Run ``action`` in ``target_mode`` and always restore host mode afterwards.

        A failed action wins over a failed restore (the restore failure is attached as a
        note); a successful action whose restore fails raises the restore error, because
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
        action_result: Any = None
        action_exc: Exception | None = None
        try:
            if original_mode != target_mode:
                self._set_mode(db, target_mode, flush=True)
            action_result = action()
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
        return action_result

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
    # Lower-level entry points. The ones marked deprecated keep their
    # behaviour (explicit access modes) and only add a warning.
    # ------------------------------------------------------------------

    def bash(self, db: Session, raw_cmd: str) -> dict[str, Any]:
        _warn_deprecated("VirtualWorkspace.bash()", "VirtualWorkspace.run()")
        from iruka_vfs import service
        self._assert_bound_db(db)

        return service.run_virtual_bash(
            db,
            self.workspace,
            raw_cmd,
            workspace_seed=self.workspace_seed,
            tenant_id=self.tenant_id,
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

    def flush(self) -> bool:
        from iruka_vfs import service

        return service.flush_workspace(self.workspace_id, tenant_id=self.tenant_id)

    def enter_agent_mode(self, db: Session, *, flush: bool = True) -> str:
        _warn_deprecated("VirtualWorkspace.enter_agent_mode()", "VirtualWorkspace.run()")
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
        _warn_deprecated("VirtualWorkspace.enter_host_mode()", "VirtualWorkspace.write() / VirtualWorkspace.edit()")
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

        current_binding = persistence_binding_for_db(db)
        if self.persistence_binding and self.persistence_binding != current_binding:
            raise ValueError(
                f"workspace handle is bound to persistence target '{self.persistence_binding}', got '{current_binding}'"
            )
        if not self.persistence_binding:
            object.__setattr__(self, "persistence_binding", current_binding)
        return current_binding
