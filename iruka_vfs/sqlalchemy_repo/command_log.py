from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from iruka_vfs import constants
from iruka_vfs.sqlalchemy_models import VFSShellCommand, VFSShellSession


def _trim_logs(db, tenant_id, session_id, *, newest=None):
    """Keep a single window across session rotations, including closed sessions.

    Durable commands hold the active SQL session lock until commit. Restrict
    both the cutoff and the deletion to this tenant and workspace.
    """
    keep = constants.VFS_COMMAND_LOG_MAX_ENTRIES
    if keep < 0:
        raise ValueError("VFS_COMMAND_LOG_MAX_ENTRIES must be non-negative")
    if not keep or (newest is not None and newest <= keep):
        return
    workspace = select(VFSShellSession.workspace_id).where(
        VFSShellSession.tenant_id == tenant_id, VFSShellSession.id == session_id,
    ).correlate(None).scalar_subquery()
    sessions = select(VFSShellSession.id).where(
        VFSShellSession.tenant_id == tenant_id, VFSShellSession.workspace_id == workspace,
    )
    scope = (VFSShellCommand.tenant_id == tenant_id, VFSShellCommand.session_id.in_(sessions))
    cutoff = db.scalar(select(VFSShellCommand.id).where(*scope)
                       .order_by(VFSShellCommand.id.desc()).offset(keep).limit(1))
    if cutoff is not None:
        db.execute(delete(VFSShellCommand).where(*scope, VFSShellCommand.id <= cutoff)
                   .execution_options(synchronize_session=False))


@dataclass(frozen=True)
class SQLAlchemyCommandLogRepository:
    VirtualShellCommand: type[Any]

    def stage_command_log(self, db: Session, payload: dict[str, Any]) -> int:
        """Allocate the log id inside the caller's transaction without committing it."""
        row = self.VirtualShellCommand(**payload)
        db.add(row)
        db.flush([row])
        if self.VirtualShellCommand is VFSShellCommand:
            _trim_logs(db, row.tenant_id, row.session_id, newest=row.id)
        return int(row.id)

    def create_command_log(self, db: Session, payload: dict[str, Any]) -> int:
        command_id = self.stage_command_log(db, payload)
        db.commit()
        return command_id

    def bulk_insert_command_logs(self, db: Session, payloads: list[dict[str, Any]]) -> None:
        if not payloads:
            return
        db.execute(insert(self.VirtualShellCommand), payloads)
        if self.VirtualShellCommand is VFSShellCommand:
            for tenant, session in {(row["tenant_id"], row["session_id"]) for row in payloads}:
                _trim_logs(db, tenant, session)
        db.commit()

